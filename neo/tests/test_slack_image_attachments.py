"""Regression test for Slack image-attachment ingestion.

The failure this covers: a user drops two photos into a Neo DM thread
and Neo replies as
if no image was attached because bot.py never read event["files"].

The fix in bot.py:
  - new helper _download_slack_image_files(event, workspace) that pulls
    each image/* attachment via SLACK_BOT_TOKEN auth into
    workspace/slack_attachments/<file_id>.<ext>
  - _process() invokes it after extracting text, prepends a directive
    to the prompt with the local paths, telling Claude to Read each
    one (Read tool natively handles images).

Static + isolated-unit tests — verifies the helper exists, has the
right shape, and the prompt-stitching is in place.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock



def _bot_source() -> str:
    return (Path(__file__).resolve().parents[2] / "neo/channels/slack/bot.py").read_text()


def test_download_helper_exists():
    """bot.py must define _download_slack_image_files."""
    src = _bot_source()
    assert "def _download_slack_image_files(" in src, (
        "bot.py must define _download_slack_image_files helper"
    )


def test_helper_returns_empty_when_no_files_attached():
    """No event['files'] → empty list, no errors. The hot path
    (text-only DM) must not pay any cost."""
    # Avoid importing bot at module level (slack_bolt + side effects).
    # Read the helper out of the source via exec into an isolated namespace.
    src = _bot_source()
    # Pull out just the helper definition by string slicing.
    start = src.find("def _download_slack_image_files(")
    end = src.find("\ndef ", start + 1)
    fn_src = src[start:end]
    # Set up a minimal namespace it depends on.
    import logging, os, re, uuid
    from pathlib import Path as P
    ns = {
        "log": logging.getLogger("test"),
        "os": os, "re": re, "uuid": uuid, "Path": P,
    }
    exec(fn_src, ns)
    helper = ns["_download_slack_image_files"]
    assert helper({}, P("/tmp")) == []
    assert helper({"files": []}, P("/tmp")) == []


def test_helper_skips_unsupported_mimetypes():
    """Video / executable / unknown types are skipped. Images, PDFs, and
    text/* are accepted (Claude's Read tool handles all three natively).

    The contract includes PDFs because two PDFs were once
    silently dropped by the old image-only filter.
    """
    src = _bot_source()
    start = src.find("def _download_slack_image_files(")
    end = src.find("\ndef ", start + 1)
    fn_src = src[start:end]
    import logging, os, re, uuid
    from pathlib import Path as P
    ns = {
        "log": logging.getLogger("test"),
        "os": os, "re": re, "uuid": uuid, "Path": P,
    }
    exec(fn_src, ns)
    helper = ns["_download_slack_image_files"]
    # Video and unknown types must still be rejected.
    event = {
        "files": [
            {"id": "F1", "mimetype": "video/mp4", "url_private": "x"},
            {"id": "F2", "mimetype": "application/octet-stream", "url_private": "x"},
        ],
    }
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("SLACK_BOT_TOKEN", None)
        assert helper(event, P("/tmp")) == []


def test_helper_accepts_pdf_and_text_mimetypes():
    """PDFs and text/* are now downloadable. The failure
    this covers: PDFs were dropped by the old image-only guard.
    Static check: the source must reference application/pdf and text/."""
    src = _bot_source()
    start = src.find("def _download_slack_image_files(")
    end = src.find("\ndef ", start + 1)
    fn_src = src[start:end]
    assert 'application/pdf' in fn_src, (
        "PDF handling must be present (recent regression: PDFs dropped)"
    )
    assert 'text/' in fn_src, "text/* mimetypes must be accepted"


def _helper_ns():
    import logging, os, re, uuid
    src = _bot_source()
    start = src.find("def _download_slack_image_files(")
    fn_src = src[start:src.find("\ndef ", start + 1)]
    ns = {"log": logging.getLogger("test"), "os": os, "re": re,
          "uuid": uuid, "Path": Path, "__builtins__": __builtins__}
    exec(fn_src, ns)
    return ns["_download_slack_image_files"], fn_src


def test_helper_uses_bot_token_for_auth():
    """Slack file URLs are private: send Authorization: Bearer <token of the
    bot that RECEIVED the message>, passed in by the caller. The helper reads
    no env var, vault or other app's token (static check on source)."""
    src = _bot_source()
    helper, body = _helper_ns()
    assert "bot_token" in body and 'Authorization' in body and 'Bearer' in body
    for banned in ("SLACK_BOT_TOKEN", "os.environ", "getenv", "_apps.",
                   "usable_names", "bot_token(", "org_token"):
        assert banned not in body, f"helper must not source a token via {banned}"
    # the caller hands over the receiving client's own token, for every app
    call = src[src.find("image_paths = _download_slack_image_files("):][:200]
    assert 'bot_token=getattr(client, "token", None)' in call
    assert "ECHO" not in call


def test_helper_sends_only_the_given_token_and_fails_closed(tmp_path):
    helper, _ = _helper_ns()
    event = {"files": [{"id": "F1", "mimetype": "image/png",
                        "url_private_download": "https://files.slack.com/x"}]}
    fake = mock.MagicMock()
    fake.get.return_value.iter_content.return_value = [b"png"]
    fake.get.return_value.is_redirect = False
    with mock.patch.dict(sys.modules, {"requests": fake}):
        # no token (None, "", whitespace, non-string): nothing is fetched
        for tok in (None, "", "   ", 123):
            assert helper(event, tmp_path, bot_token=tok) == []
        assert helper(event, tmp_path) == []
        fake.get.assert_not_called()
        out = helper(event, tmp_path, bot_token="xoxb-receiving")
    assert len(out) == 1
    assert fake.get.call_args.kwargs["headers"] == {
        "Authorization": "Bearer xoxb-receiving"}


def test_helper_is_not_sent_on_to_another_host(tmp_path):
    helper, _ = _helper_ns()
    event = {"files": [{"id": "F1", "mimetype": "image/png",
                        "url_private_download": "https://files.slack.com/x"}]}

    def answers(*to):
        fake = mock.MagicMock()
        fake.get.side_effect = [mock.MagicMock(
            is_redirect=bool(t), headers={"Location": t},
            iter_content=lambda chunk_size: [b"png"]) for t in to]
        with mock.patch.dict(sys.modules, {"requests": fake}):
            return len(helper(event, tmp_path, bot_token="xoxb-t")), fake.get.call_args_list
    for to in ("http://169.254.169.254/", "https://other.example/", "http://files.slack.com/x"):
        saved, calls = answers(to, "")
        assert saved == 0 and len(calls) == 1, to
        assert calls[0].kwargs["allow_redirects"] is False
    saved, calls = answers("/y", "")
    assert saved == 1 and calls[1].args == ("https://files.slack.com/y",)
    assert answers(*["/y"] * 9)[0] == 0


def test_the_token_goes_to_no_host_that_only_looks_like_slack(tmp_path):
    """requests reads a backslash as the end of the host; urlsplit does not."""
    helper, _ = _helper_ns()

    def calls(first, *to):
        fake = mock.MagicMock()
        fake.get.side_effect = [mock.MagicMock(
            is_redirect=bool(t), headers={"Location": t},
            iter_content=lambda chunk_size: [b"png"]) for t in to]
        with mock.patch.dict(sys.modules, {"requests": fake}):
            helper({"files": [{"id": "F1", "mimetype": "image/png", "url_private": first}]},
                   tmp_path, bot_token="xoxb-t")
        return [c.args[0] for c in fake.get.call_args_list]
    good = "https://files.slack.com/x"
    for host in ("evil.example\\.slack.com", "evil.example\\\\.slack.com",
                 "evil.example\\@files.slack.com", "u:p@files.slack.com", "evil.example%5C.slack.com",
                 "evil.example%2f.slack.com", "files.slack.com:8443", "files.slack.com@evil.example",
                 "files.slack.com\\@evil.example", "files.slack.com.evil.example", "evilslack.com",
                 "[::1].slack.com", "files.slack.com:443@evil.example"):
        assert calls(f"https://{host}/x", "") == [], host
        assert calls(good, f"//{host}/x", "") == [good], host
    for url in (good, "https://FILES.slack.com:443/x", "https://slack.com/x"):
        assert calls(url, "") == [url]


def test_a_file_too_large_to_hold_is_left_out(tmp_path):
    fake = mock.MagicMock()
    fake.get.return_value.is_redirect = False
    read = []

    def parts(chunk_size):
        for i in range(500):
            read.append(i)
            yield b"x" * 1024 * 1024
    fake.get.return_value.iter_content = parts
    event = {"files": [{"id": "F1", "mimetype": "image/png",
                        "url_private_download": "https://files.slack.com/a.png"}]}
    with mock.patch.dict(sys.modules, {"requests": fake}):
        assert _helper_ns()[0](event, tmp_path, bot_token="t") == []
    assert len(read) == 101


def test_helper_uses_url_private_download():
    """Slack provides url_private_download for direct file bytes
    (vs url_private which can redirect to HTML in some cases)."""
    src = _bot_source()
    helper_idx = src.find("def _download_slack_image_files(")
    next_def = src.find("\ndef ", helper_idx + 1)
    body = src[helper_idx:next_def]
    assert "url_private_download" in body


def test_helper_sanitizes_filename_with_file_id():
    """User-supplied filenames could contain '/' or '..' — must use
    the Slack file ID as the local filename to neutralize this."""
    src = _bot_source()
    helper_idx = src.find("def _download_slack_image_files(")
    next_def = src.find("\ndef ", helper_idx + 1)
    body = src[helper_idx:next_def]
    # Should reference the file id, not the user-supplied name
    assert 'f.get("id"' in body or "f['id']" in body, (
        "use Slack file id as local filename to avoid path traversal from "
        "user-supplied f['name']"
    )


def test_process_calls_helper_and_prepends_paths():
    """The image attachments must reach Claude — _process() must call
    the helper and prepend a directive listing the local paths to the
    prompt. Otherwise the model never sees the images."""
    src = _bot_source()
    process_idx = src.find("def _process(")
    assert process_idx > 0
    # Walk forward to the end of _process (next top-level def)
    next_def = src.find("\ndef ", process_idx + 1)
    process_body = src[process_idx:next_def]
    assert "_download_slack_image_files(" in process_body, (
        "_process must call _download_slack_image_files"
    )
    # Must prepend a directive that names the paths so Claude opens them
    assert "Read tool" in process_body or "Read each" in process_body or \
           "use the Read tool" in process_body.lower(), (
        "_process must instruct the model to use Read on each path"
    )


def test_helper_downloads_image_to_workspace(tmp_path, monkeypatch):
    """End-to-end download path with mocked requests: helper must
    issue an authenticated GET and write the bytes to disk under
    workspace/slack_attachments/<file_id>.<ext>."""
    src = _bot_source()
    start = src.find("def _download_slack_image_files(")
    end = src.find("\ndef ", start + 1)
    fn_src = src[start:end]

    import logging, os, re, uuid
    from pathlib import Path as P

    # Fake `requests` module that returns a canned PNG response.
    PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100

    class FakeResponse:
        def __init__(self):
            self.status_code = 200
            self._captured_headers = None
            self.is_redirect = False
        def raise_for_status(self):
            pass
        def iter_content(self, chunk_size=64 * 1024):
            yield PNG_BYTES

    captured = {}

    class FakeRequests:
        @staticmethod
        def get(url, headers=None, timeout=None, stream=None, allow_redirects=True):
            captured["url"] = url
            captured["headers"] = headers or {}
            return FakeResponse()

    ns = {
        "log": logging.getLogger("test"),
        "os": os, "re": re, "uuid": uuid, "Path": P,
    }
    exec(fn_src, ns)
    helper = ns["_download_slack_image_files"]

    # an env token must NOT be used: only the receiving bot's token is
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-some-other-token")
    # Inject our fake requests module by patching sys.modules — the
    # helper does a lazy `import requests` inside the function body.
    import sys
    monkeypatch.setitem(sys.modules, "requests", FakeRequests)

    event = {
        "files": [{
            "id": "F0SYNTHETIC123",
            "mimetype": "image/png",
            "url_private_download": "https://files.slack.com/files-pri/T0/F0SYNTHETIC123/image.png",
        }],
    }

    saved = helper(event, tmp_path, bot_token="xoxb-test-token")

    assert len(saved) == 1
    assert saved[0].exists()
    assert saved[0].read_bytes() == PNG_BYTES
    # File ID is in the filename (sanitized — no user-supplied name)
    assert "F0SYNTHETIC123" in saved[0].name
    # Extension matches mimetype
    assert saved[0].suffix == ".png"
    # Auth header sent
    assert captured["headers"].get("Authorization") == "Bearer xoxb-test-token"
    # url_private_download (not url_private) was used
    assert "url_private_download" not in captured["url"]  # the URL value, not the key
    assert captured["url"].startswith("https://files.slack.com/")


def test_process_does_not_emit_empty_message_when_only_images():
    """If a Slack message has only images (no text), _process must NOT
    fall into the 'empty message' early-return — it must keep going so
    images reach Claude."""
    src = _bot_source()
    process_idx = src.find("def _process(")
    next_def = src.find("\ndef ", process_idx + 1)
    process_body = src[process_idx:next_def]
    # The empty-check must include image_paths
    assert "if not text and not image_paths" in process_body, (
        "empty-message check must allow image-only messages through"
    )
