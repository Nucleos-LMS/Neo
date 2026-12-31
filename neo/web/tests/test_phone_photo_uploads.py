"""Several iPhone photos in one composer send must ALL reach Neo, and any that
cannot be saved must be named, never dropped silently.

The failure: several iPhone photos are attached from Safari in one message; the
one multipart POST returns 200, only some files (image.jpg, image_1.jpg) land
in attachments/, and nothing anywhere (no log line, no note, no error) says the
rest were dropped. _save_task_attachments swallowed every per-file failure (an empty part, which
is what Safari sends for a picked photo whose temp copy is gone, included).
"""
from __future__ import annotations

import io
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.web.routes import api  # noqa: E402


class _Up:
    def __init__(self, name, data):
        self.filename = name
        self.file = io.BytesIO(data)


def _jpeg(tag: bytes) -> bytes:
    return b"\xff\xd8\xff\xe0" + tag * 64 + b"\xff\xd9"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    w = tmp_path / "thread-web-photos"
    monkeypatch.setattr(api, "_resolve_workspace", lambda task: w)
    monkeypatch.setattr(api, "_chown_paths_to_echo", lambda paths: None)
    return w


def test_four_iphone_photos_all_named_image_jpg_all_save(ws):
    ups = [_Up("image.jpg", _jpeg(bytes([i]))) for i in range(4)]
    skipped: list = []
    out = api._save_task_attachments({"task_number": 4051}, ups, skipped)
    assert [Path(p).name for p in out] == [
        "image.jpg", "image_1.jpg", "image_2.jpg", "image_3.jpg"]
    assert skipped == []
    for i, p in enumerate(out):
        assert Path(p).read_bytes() == _jpeg(bytes([i]))


def test_skipped_files_are_reported_and_logged(ws, caplog):
    ups = [_Up("image.jpg", _jpeg(b"a")), _Up("image.jpg", b""),
           _Up("image.jpg", _jpeg(b"b")), _Up("IMG_6533.jpeg", b"")]
    skipped: list = []
    with caplog.at_level(logging.WARNING, logger="neo.web.api"):
        out = api._save_task_attachments({"task_number": 4051}, ups, skipped)
    assert [Path(p).name for p in out] == ["image.jpg", "image_1.jpg"]
    assert [(s["name"], s["reason"]) for s in skipped] == [
        ("image.jpg", "empty (0 bytes)"), ("IMG_6533.jpeg", "empty (0 bytes)")]
    msgs = [r.getMessage() for r in caplog.records]
    assert sum("attachment skipped" in m for m in msgs) == 2, msgs
    assert not list((ws / "attachments").glob("*.part"))


def test_over_cap_and_write_error_are_named(ws, monkeypatch):
    monkeypatch.setattr(api, "_MAX_UPLOAD_BYTES", 10)

    class _Broken:
        filename = "broken.jpg"

        class file:  # noqa: N801
            @staticmethod
            def seek(_):
                pass

            @staticmethod
            def read(_):
                raise OSError("stream reset")
    skipped: list = []
    out = api._save_task_attachments(
        {"task_number": 1}, [_Up("huge.mov", b"x" * 11), _Broken(),
                             _Up("ok.jpg", b"y")], skipped)
    assert [Path(p).name for p in out] == ["ok.jpg"]
    assert [s["name"] for s in skipped] == ["huge.mov", "broken.jpg"]
    assert "limit" in skipped[0]["reason"]
    assert "OSError" in skipped[1]["reason"]


def test_old_two_arg_call_still_works(ws):
    out = api._save_task_attachments({"task_number": 1}, [_Up("a.jpg", b""),
                                                          _Up("b.jpg", b"1")])
    assert [Path(p).name for p in out] == ["b.jpg"]


# --------------------------------------------------------------------------
# Route level: the real POST /api/tasks/<n>/messages multipart path.
# --------------------------------------------------------------------------

@pytest.fixture
def client_store(tmp_path, monkeypatch, ws):
    pytest.importorskip("authlib")
    from fastapi.testclient import TestClient
    from neo.web.tests.test_api_chat import _FakeOAuth, _seed_task

    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "api-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as app_mod
    import neo.web.routes.tasks as tasks_mod

    class _FakeRunner:
        @staticmethod
        def run(**kwargs):
            return SimpleNamespace(final_text="ok", error=None)
    monkeypatch.setattr(tasks_mod, "_runner_module", lambda: _FakeRunner())
    monkeypatch.setattr(tasks_mod, "_COMPOSER_RUN_SYNC", True)

    app = app_mod.create_app()
    client = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": "alex@example.com", "name": "Alex"})
    assert client.get("/auth/google/callback?code=x",
                      follow_redirects=False).status_code == 302
    store = app.state.store
    return client, store, _seed_task(store)


def _user_rows(store, n):
    return [m for m in store.list_vulcan_messages(n, since_id=0)
            if (m.get("author") or "") != "echo"]


def test_post_four_photos_all_reach_the_stored_message(client_store, ws):
    client, store, n = client_store
    files = [("files", ("image.jpg", _jpeg(bytes([i])), "image/jpeg"))
             for i in range(4)]
    r = client.post(f"/api/tasks/{n}/messages",
                    data={"body": "", "force_new": "true"}, files=files,
                    headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["attachments_saved"] == 4 and j["attachments_skipped"] == []
    body = _user_rows(store, n)[-1]["body"]
    assert "attached 4 files" in body
    for name in ("image.jpg", "image_1.jpg", "image_2.jpg", "image_3.jpg"):
        assert f"/attachments/{name}" in body
    assert "Upload note" not in body


def test_post_with_empty_photo_parts_names_the_missing_ones(client_store, ws):
    client, store, n = client_store
    files = [("files", ("image.jpg", _jpeg(b"a"), "image/jpeg")),
             ("files", ("image.jpg", b"", "image/jpeg")),
             ("files", ("image.jpg", _jpeg(b"b"), "image/jpeg")),
             ("files", ("board.jpg", b"", "image/jpeg"))]
    r = client.post(f"/api/tasks/{n}/messages",
                    data={"body": "see the boards", "force_new": "true"},
                    files=files, headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["attachments_saved"] == 2
    assert [s["name"] for s in j["attachments_skipped"]] == ["image.jpg", "board.jpg"]
    body = _user_rows(store, n)[-1]["body"]
    assert "attached 2 files" in body
    assert "see the boards" in body
    assert "[Upload note: 2 of 4 attached files did not arrive" in body
    assert "board.jpg (empty (0 bytes))" in body


def test_post_where_every_photo_is_empty_is_a_named_400(client_store, ws):
    client, store, n = client_store
    before = len(_user_rows(store, n))
    files = [("files", ("image.jpg", b"", "image/jpeg")),
             ("files", ("image.jpg", b"", "image/jpeg"))]
    r = client.post(f"/api/tasks/{n}/messages",
                    data={"body": "", "force_new": "true"}, files=files,
                    headers={"accept": "application/json"})
    assert r.status_code == 400
    j = r.json()
    assert j["error"] == "upload_empty"
    assert "2 attached files did not arrive" in j["detail"]
    assert "image.jpg" in j["detail"]
    assert len(_user_rows(store, n)) == before


def test_name_already_claimed_by_an_inflight_part_is_not_reused(ws):
    """Two overlapping sends both carrying image.jpg: the second must not
    write into the first one's .part (it is claimed with O_EXCL)."""
    att = ws / "attachments"
    att.mkdir(parents=True)
    (att / "image.jpg.part").write_bytes(b"other send, still streaming")
    out = api._save_task_attachments({"task_number": 1}, [_Up("image.jpg", b"mine")])
    assert [Path(p).name for p in out] == ["image_1.jpg"]
    assert (att / "image.jpg.part").read_bytes() == b"other send, still streaming"
    assert (att / "image_1.jpg").read_bytes() == b"mine"


def test_first_message_with_photos_is_never_routed_away(client_store, ws, monkeypatch):
    """The opening message of a fresh thread with photos must be stored HERE:
    the 'where does this belong?' picker re-sends only the text, so routing
    it away dropped every photo (they sat unreferenced in this workspace)."""
    client, store, n = client_store
    import neo.core.topic_router as tr
    calls = []
    monkeypatch.setattr(tr, "build_web_candidates",
                        lambda *a, **k: calls.append(1) or [])
    files = [("files", ("image.jpg", _jpeg(bytes([i])), "image/jpeg"))
             for i in range(3)]
    # Fresh thread: no prior rows, no force_new.
    assert store.list_vulcan_messages(n, since_id=0) == []
    r = client.post(f"/api/tasks/{n}/messages", data={"body": "board photos"},
                    files=files, headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert not j.get("needs_disambiguation")
    assert j["attachments_saved"] == 3
    assert calls == []
    assert "attached 3 files" in _user_rows(store, n)[-1]["body"]
