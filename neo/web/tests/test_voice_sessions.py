"""Hands-free SESSION RECORDER upload route + storage.

What matters, in the order getting it wrong would hurt:
 1. A user WITHOUT voice_debug_recording cannot upload anything — the check is
    server-side, not the client's flag.
 2. Nobody can opt themselves in through PATCH /api/settings; only a super
    admin via /optin (or the tools command) can.
 3. Files land outside the repo under <root>/<email>/<sid>/, 0600, with
    server-built names (no client path reaches the disk), and retention purges
    sessions older than 14 days.
"""
from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.core import voice_sessions as vs  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def rec_root(monkeypatch, tmp_path):
    root = tmp_path / "voice-sessions"
    monkeypatch.setenv("NEO_VOICE_SESSIONS_DIR", str(root))
    return root


@pytest.fixture
def app(monkeypatch, tmp_path, rec_root):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "vs.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS",
                       "alex@example.com,mallory@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


def _login(app, email):
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return c


def _base(app):
    s = app.state.store
    return getattr(s, "_base", s)


SID = "sess_abcdef123456"


def test_upload_refused_without_setting(app, rec_root):
    c = _login(app, "alex@example.com")
    r = c.post(f"/api/voice-sessions/{SID}/batch",
               json={"events": [{"t": 1, "type": "x"}]})
    assert r.status_code == 403
    assert r.json()["error"] == "recording_not_enabled"
    r = c.post(f"/api/voice-sessions/{SID}/blob?kind=mic&t=1&seq=0",
               content=b"abc", headers={"content-type": "audio/webm"})
    assert r.status_code == 403
    assert not rec_root.exists() or not any(rec_root.rglob("*.jsonl"))


def test_patch_settings_cannot_self_opt_in(app):
    c = _login(app, "alex@example.com")
    r = c.patch("/api/settings", json={"voice_debug_recording": True})
    assert r.status_code == 200
    assert r.json()["settings"]["voice_debug_recording"] is False
    assert c.get("/api/voice-sessions/status").json()["enabled"] is False


def test_optin_requires_super_admin(app):
    c = _login(app, "mallory@example.com")
    r = c.post("/api/voice-sessions/optin",
               json={"email": "mallory@example.com", "on": True})
    assert r.status_code == 403
    assert vs.enabled_for(_base(app), "mallory@example.com") is False


def test_super_admin_opts_in_then_upload_lands_private(app, rec_root):
    c = _login(app, "alex@example.com")
    _base(app).set_user_role("alex@example.com", "super_admin")
    r = c.post("/api/voice-sessions/optin",
               json={"email": "Alex@Example.com", "on": True})
    assert r.status_code == 200, r.text
    assert c.get("/api/voice-sessions/status").json()["enabled"] is True
    # GET /api/settings exposes it so the SPA knows to record.
    assert c.get("/api/settings").json()["settings"]["voice_debug_recording"] is True

    r = c.post(f"/api/voice-sessions/{SID}/batch", json={
        "meta": {"user_agent": "UA", "started_at": 5},
        "events": [{"t": 10, "type": "barge", "url": "/x?sig=SECRET123"}],
        "snapshots": [{"t": 11, "reason": "tick", "html": "<div>hi</div>"}],
    })
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "events": 1, "snapshots": 1, "tts": 0}
    r = c.post(f"/api/voice-sessions/{SID}/blob?kind=tts&t=12&clip=../../evil",
               content=b"ID3data", headers={"content-type": "audio/mpeg"})
    assert r.status_code == 200, r.text
    assert "/" not in r.json()["name"] and r.json()["name"].startswith("clip-12")
    r = c.post(f"/api/voice-sessions/{SID}/blob?kind=mic&t=13&seq=2",
               content=b"webm", headers={"content-type": "audio/webm;codecs=opus"})
    assert r.json()["name"] == "000002-13.webm"

    sd = rec_root / "alex@example.com" / SID
    ev = (sd / "events.jsonl").read_text()
    assert "SECRET123" not in ev and "[redacted]" in ev
    assert (sd / "tts" / "clip-12.mp3").read_bytes() == b"ID3data"
    for p in [sd / "events.jsonl", sd / "meta.json", sd / "mic" / "000002-13.webm"]:
        assert stat.S_IMODE(os.stat(p).st_mode) == 0o600, p
    assert stat.S_IMODE(os.stat(sd).st_mode) == 0o700
    meta = json.loads((sd / "meta.json").read_text())
    assert meta["counts"] == {"events": 1, "snapshots": 1, "tts": 1, "mic": 1}

    # Turning it off refuses further uploads immediately.
    c.post("/api/voice-sessions/optin", json={"email": "alex@example.com", "on": False})
    r = c.post(f"/api/voice-sessions/{SID}/batch", json={"events": []})
    assert r.status_code == 403


def test_bad_session_id_refused(app):
    c = _login(app, "alex@example.com")
    _base(app).set_voice_debug_recording("alex@example.com", True, now=1)
    r = c.post("/api/voice-sessions/..%2F..%2Fetc/batch", json={"events": []})
    assert r.status_code in (400, 404)
    r = c.post("/api/voice-sessions/short/batch", json={"events": []})
    assert r.status_code == 400


def test_session_quota(rec_root, monkeypatch):
    monkeypatch.setattr(vs, "MAX_SESSION_BYTES", 100)
    st = vs.SessionStore("a@b.com", root=rec_root)
    st.save_blob(SID, "mic", b"x" * 50, mime="audio/webm", t=1, seq=0)
    with pytest.raises(vs.QuotaExceeded):
        st.save_blob(SID, "mic", b"x" * 80, mime="audio/webm", t=2, seq=1)


def test_retention_purges_old_sessions_only(rec_root):
    st = vs.SessionStore("a@b.com", root=rec_root)
    st.append_batch("old_session_1", {"events": [{"t": 1}]})
    st.append_batch("new_session_1", {"events": [{"t": 1}]})
    old = rec_root / "a@b.com" / "old_session_1"
    past = time.time() - 15 * 86400
    for p in [old, *old.rglob("*")]:
        os.utime(p, (past, past))
    removed = vs.purge_expired(rec_root)
    assert removed == ["a@b.com/old_session_1"]
    assert (rec_root / "a@b.com" / "new_session_1").exists()


def test_looking_at_a_recording_does_not_keep_it_longer(rec_root):
    vs.SessionStore("a@b.com", root=rec_root).append_batch("old_session_1", {"events": [{"t": 1}]})
    old = rec_root / "a@b.com" / "old_session_1"
    past = time.time() - 15 * 86400
    for p in [old, *old.rglob("*")]:
        os.utime(p, (past, past))
    (old / "render").mkdir()
    (old / "render" / "session.mp4").write_bytes(b"x")
    assert vs.purge_expired(rec_root) == ["a@b.com/old_session_1"] and not old.exists()


def test_copies_made_for_debugging_expire_too(rec_root, tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_SERVICE_HOME", str(tmp_path / "svc"))
    copies = tmp_path / "svc" / "voice-sessions"
    vs.SessionStore("a@b.com", root=copies).append_batch("old_session_1", {"events": [{"t": 1}]})
    past = time.time() - 15 * 86400
    for p in copies.rglob("*"):
        os.utime(p, (past, past))
    monkeypatch.setattr(vs, "root_dir", lambda: rec_root)
    monkeypatch.setattr(vs, "_last_purge", [0.0])
    assert vs.maybe_purge() == 1 and not list(copies.glob("*/*"))


def test_one_that_cannot_go_does_not_keep_the_others(rec_root, monkeypatch, caplog):
    past = time.time() - 15 * 86400
    for name in ("stuck_session", "other_session"):
        vs.SessionStore("a@b.com", root=rec_root).append_batch(name, {"events": [{"t": 1}]})
        d = rec_root / "a@b.com" / name
        for p in [d, *d.rglob("*")]:
            os.utime(p, (past, past))
    real = vs.shutil.rmtree

    def rmtree(p, *a, **k):
        if p.name == "stuck_session":
            raise PermissionError("no")
        real(p, *a, **k)
    monkeypatch.setattr(vs.shutil, "rmtree", rmtree)
    assert vs.purge_expired(rec_root) == ["a@b.com/other_session"]
    assert (rec_root / "a@b.com" / "stuck_session").exists()
    assert "could not be removed" in caplog.text and "a@b.com" not in caplog.text


def test_the_sweep_removes_expired_ones_once_an_hour_without_an_upload(rec_root, monkeypatch):
    import inspect
    from neo.web import app as webapp
    assert "_voice_sessions.maybe_purge" in inspect.getsource(webapp)
    monkeypatch.setattr(vs, "_last_purge", [0.0])
    calls = []
    monkeypatch.setattr(vs, "purge_expired", lambda root, now: calls.append(now) or ["a/b"])
    assert vs.maybe_purge(rec_root) == 1 and vs.maybe_purge(rec_root) == 0
    assert len(calls) == 1


def test_tts_clip_copied_from_stash_once(app, rec_root):
    from neo.web import tts
    c = _login(app, "alex@example.com")
    _base(app).set_voice_debug_recording("alex@example.com", True, now=1)
    key = tts.stash_audio(b"ID3-neo-voice")
    ev = {"t": 20, "type": "tts_play", "tts_key": key, "para": 0}
    r = c.post(f"/api/voice-sessions/{SID}/batch", json={"events": [ev, dict(ev, t=21)]})
    assert r.status_code == 200 and r.json()["tts"] == 1
    r = c.post(f"/api/voice-sessions/{SID}/batch", json={"events": [dict(ev, t=30)]})
    assert r.json()["tts"] == 0
    files = list((rec_root / "alex@example.com" / SID / "tts").iterdir())
    assert len(files) == 1 and files[0].read_bytes() == b"ID3-neo-voice"
    assert key not in files[0].name
    # An unknown / malformed key copies nothing and never fails the batch.
    r = c.post(f"/api/voice-sessions/{SID}/batch",
               json={"events": [{"t": 1, "type": "tts_play", "tts_key": "../x"}]})
    assert r.status_code == 200 and r.json()["tts"] == 0


def test_list_and_export_own_sessions_and_super_admin_gate(app, rec_root):
    """The recorder writes as the service user (root on prod, 0700), so the
    reader downloads through the API: own sessions with sign-in, anyone
    else's only as super admin."""
    import io
    import tarfile
    vs.SessionStore("mallory@example.com", root=rec_root).append_batch(
        SID, {"events": [{"t": 1, "type": "x"}]})
    vs.SessionStore("alex@example.com", root=rec_root).append_batch(
        "alex_session_1", {"events": [{"t": 2, "type": "y"}]})

    m = _login(app, "mallory@example.com")
    r = m.get("/api/voice-sessions/list")
    assert r.status_code == 200
    assert [s["id"] for s in r.json()["sessions"]] == [SID]
    r = m.get(f"/api/voice-sessions/{SID}/export")
    assert r.status_code == 200
    names = tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz").getnames()
    assert "events.jsonl" in names and all(not n.startswith("/") and ".." not in n for n in names)
    # Someone else's: refused for a member.
    assert m.get("/api/voice-sessions/list?email=alex@example.com").status_code == 403
    assert m.get("/api/voice-sessions/alex_session_1/export?email=alex@example.com").status_code == 403
    assert m.get("/api/voice-sessions/short/export").status_code == 400
    assert m.get("/api/voice-sessions/missing_session_9/export").status_code == 404

    a = _login(app, "alex@example.com")
    _base(app).set_user_role("alex@example.com", "super_admin")
    r = a.get("/api/voice-sessions/list?email=mallory@example.com")
    assert r.status_code == 200 and [s["id"] for s in r.json()["sessions"]] == [SID]
    assert a.get(f"/api/voice-sessions/{SID}/export?email=mallory@example.com").status_code == 200
