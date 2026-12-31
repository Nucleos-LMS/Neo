"""The recorder stamps each frame with the page it showed, minus secrets, so
the browser card can offer "Open in your browser"."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.domain import browser_recorder as br  # noqa: E402
from neo.domain.browser_recorder import BrowserRecorder, shareable_url  # noqa: E402


def test_plain_url_kept_whole():
    assert shareable_url("https://a.com/x?q=1#top") == "https://a.com/x?q=1#top"


def test_credential_query_and_fragment_dropped():
    assert shareable_url("https://login.example.com/cb?code=abc&state=x") == "https://login.example.com/cb"
    assert shareable_url("https://x.com/p#access_token=1") == "https://x.com/p"
    assert shareable_url("https://x.com/p?accessToken=1") == "https://x.com/p"
    assert shareable_url("https://s3/x?X-Amz-Signature=1") == "https://s3/x"


def test_lookalike_keys_not_stripped():
    assert shareable_url("https://x.com/?postcode=1&author=me") == "https://x.com/?postcode=1&author=me"


def test_non_web_and_userinfo_refused():
    for u in ("about:blank", "data:text/html,hi", "chrome://settings", "file:///etc/x",
              "https://u:p@x.com/", "", None):
        assert shareable_url(u) is None


class _Page:
    url = "https://app.example.com/dash?sessionid=s3cret"


def test_frames_and_manifest_carry_the_safe_url(tmp_path, monkeypatch):
    monkeypatch.setattr(br.BrowserRecorder, "_announce", lambda self: None)
    r = BrowserRecorder(tmp_path, "t1")
    r._page = _Page()
    r._add_frame(b"\xff\xd8jpeg")
    m = json.loads((tmp_path / "bw_t1.json").read_text())
    assert m["frames"][0]["u"] == "https://app.example.com/dash"
    assert m["url"] == "https://app.example.com/dash"
    assert "s3cret" not in json.dumps(m)


def test_frame_without_a_page_has_no_url(tmp_path, monkeypatch):
    monkeypatch.setattr(br.BrowserRecorder, "_announce", lambda self: None)
    r = BrowserRecorder(tmp_path, "t2")
    r._add_frame(b"\xff\xd8jpeg")
    m = json.loads((tmp_path / "bw_t2.json").read_text())
    assert "u" not in m["frames"][0] and m["url"] is None
