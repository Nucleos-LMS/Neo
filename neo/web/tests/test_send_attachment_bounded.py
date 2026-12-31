"""Sending a message with attachments must cost O(files in the message),
never O(files in the task workspace) .

The incident: ``_save_task_attachments`` recursively os.walk'ed + chown'ed the
WHOLE task workspace before and after writing each upload. One task's
workspace held 1.5M files, so a screenshot reached disk ~18 min after the POST
and its message row was inserted ~30 min after that (every file's mtime ->
row created_at gap was a steady ~30.5 min). The composer gave up at 120 s and
told the owner "Your message was NOT sent".
"""
from __future__ import annotations

import io
import os
import sys
import threading
import time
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


def _big_workspace(ws: Path, n: int) -> set[str]:
    """A workspace already full of unrelated files (swarm lanes, node_modules)."""
    existing = set()
    for i in range(n):
        d = ws / "swarm" / f"lane{i % 7}" / "node_modules" / f"pkg{i % 31}"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"f{i}.js"
        f.write_text("x")
        existing.add(str(f))
    return existing


@pytest.fixture
def chown_spy(monkeypatch):
    """Pretend we're root handing files to a different service user, and
    record every chown instead of performing it."""
    calls: list[str] = []
    fake_pw = SimpleNamespace(pw_uid=os.getuid() + 4242, pw_gid=os.getgid() + 4242)
    import neo.core.paths as paths
    monkeypatch.setattr(paths, "service_pw", lambda: fake_pw)

    def _chown(path, uid, gid, *a, **k):
        calls.append(str(path))
    monkeypatch.setattr(os, "chown", _chown)
    return calls


def test_save_chowns_only_what_it_wrote_not_the_workspace(tmp_path, monkeypatch, chown_spy):
    ws = tmp_path / "thread-x"
    existing = _big_workspace(ws, 1500)
    monkeypatch.setattr(api, "_resolve_workspace", lambda task: ws)

    saved = api._save_task_attachments(
        {"task_number": 2984},
        [_Up("shot1.png", b"\x89PNG one"), _Up("shot2.png", b"\x89PNG two")],
    )

    assert [Path(p).name for p in saved] == ["shot1.png", "shot2.png"]
    touched = set(chown_spy)
    # The handful of things this save created — and nothing else.
    allowed = {str(ws), str(ws / "attachments"), *saved,
               str(ws / "attachments" / api.LARGE_UPLOAD_LEDGER)}
    assert touched <= allowed, sorted(touched - allowed)[:5]
    assert not (touched & existing)
    assert set(saved) <= touched  # the worker still gets its files
    assert len(chown_spy) <= 6


def test_post_with_attachment_persists_in_seconds_despite_huge_workspace(
    tmp_path, monkeypatch, chown_spy,
):
    """Route level: each chown costs a little (it's a journaled metadata write
    on a loaded box); a workspace walk multiplies that by every file in it.
    The row must land within seconds whatever the workspace holds."""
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

    ws = tmp_path / "thread-big"
    _big_workspace(ws, 800)
    monkeypatch.setattr(api, "_resolve_workspace", lambda task: ws)

    def _slow_chown(path, uid, gid, *a, **k):
        chown_spy.append(str(path))
        time.sleep(0.01)  # 800 files x 2 walks x 10 ms = 16 s on the old code
    monkeypatch.setattr(os, "chown", _slow_chown)

    save_threads: list[str] = []
    real_save = api._save_task_attachments

    def _spy_save(task, uploads, *rest):
        save_threads.append(threading.current_thread().name)
        return real_save(task, uploads, *rest)
    monkeypatch.setattr(api, "_save_task_attachments", _spy_save)

    app = app_mod.create_app()
    client = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": "alex@example.com", "name": "Alex"})
    assert client.get("/auth/google/callback?code=x",
                      follow_redirects=False).status_code == 302
    store = app.state.store
    n = _seed_task(store)

    t0 = time.monotonic()
    r = client.post(
        f"/api/tasks/{n}/messages",
        data={"body": "look at this", "force_new": "true"},
        files={"files": ("Screenshot.png", b"\x89PNG data", "image/png")},
        headers={"accept": "application/json"},
    )
    elapsed = time.monotonic() - t0
    assert r.status_code == 200, r.text
    # Bounded work, not a wall-clock race: a few chowns, never one per file
    # already in the workspace (the old walk made 1600+ here, ~16 s).
    assert len(chown_spy) <= 6, f"{len(chown_spy)} chowns on the send path"
    assert elapsed < 8.0, f"send took {elapsed:.1f}s with {len(chown_spy)} chowns"
    rows = store.list_vulcan_messages(n, since_id=0)
    assert any("Screenshot.png" in (m["body"] or "") for m in rows)
    # The save ran on the send path's own executor, not the shared pool.
    assert save_threads and save_threads[0].startswith("neo-send-path"), save_threads
