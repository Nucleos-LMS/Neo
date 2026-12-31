"""A signed HTML attachment must arrive as a WORKING page, not bare bytes.

The gap: a signed link authorizes exactly one
file, but an HTML page fetches its own css/js/data as relative URLs that carry
no sig — so a viewer without a Neo session got a 200 on the HTML and a 401
on everything the page is made of (so the page
rendered unstyled and dead). Serving a validly signed .html now sets a
short-lived, task-scoped cookie the route accepts for that task's other
files. These tests pin the grant's exact shape — minted only off a valid
signature on an HTML file, honored only for the same task, absent otherwise.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "subres.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    return tmp_path


@pytest.fixture
def app(env):
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


@pytest.fixture
def task(app, env, monkeypatch):
    """A task whose workspace holds an HTML page + the files it embeds."""
    import neo.web.routes.api as api_mod

    monkeypatch.setattr(
        api_mod, "_resolve_workspace",
        lambda t: env / f"task-{t['task_number']}",
    )
    store = app.state.store
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}", session_uuid="sess-abc", conversation_id="c1",
        local_task_id="1", user_message="deck", now=now, task_kind="dm_claude",
    )
    d = env / f"task-{n}" / "attachments"
    d.mkdir(parents=True)
    (d / "records.html").write_text("<html><script src=app.js></script></html>")
    (d / "app.js").write_text("console.log('hi')")
    (d / "photo.png").write_bytes(b"\x89PNG fake")
    return n


_APP = {}


@pytest.fixture(autouse=True)
def _remember_app(app):
    _APP["app"] = app
    yield
    _APP.clear()


def _sig(n: int, filename: str) -> str:
    """A sig is only valid for a file shared "anyone with the link",
    so share it first — exactly what the owner's toggle does."""
    import neo.web.routes.api as api_mod
    row = _APP["app"].state.store.share_attachment_public(n, filename)
    return api_mod._sign_attach(n, filename, row["created_at"])


def test_signed_html_sets_the_page_cookie_and_subresources_load(client, task):
    r = client.get(
        f"/api/tasks/{task}/attachments/records.html?sig={_sig(task, 'records.html')}",
    )
    assert r.status_code == 200
    cookie = r.cookies.get(f"echo_att_{task}")
    assert cookie, "signed HTML must set the task-scoped page cookie"

    # The browser now fetches the page's relative js — no session, no sig,
    # just the cookie the page's own response set.
    r2 = client.get(f"/api/tasks/{task}/attachments/app.js")
    assert r2.status_code == 200, r2.text
    assert b"console" in r2.content
    r3 = client.get(f"/api/tasks/{task}/attachments/photo.png")
    assert r3.status_code == 200


def test_without_the_cookie_subresources_still_401(app, env, monkeypatch, task):
    fresh = TestClient(app, base_url="https://testserver")
    r = fresh.get(
        f"/api/tasks/{task}/attachments/app.js",
        headers={"accept": "application/json"},
    )
    assert r.status_code == 401


def test_signed_non_html_does_not_mint_the_grant(app, task):
    fresh = TestClient(app, base_url="https://testserver")
    r = fresh.get(
        f"/api/tasks/{task}/attachments/photo.png?sig={_sig(task, 'photo.png')}",
    )
    assert r.status_code == 200
    assert not r.cookies.get(f"echo_att_{task}"), \
        "only an HTML page needs (and gets) the directory grant"


def test_the_cookie_is_bound_to_its_task(client, app, env, task):
    # Mint the cookie for `task`, then point it at another task's files.
    client.get(
        f"/api/tasks/{task}/attachments/records.html?sig={_sig(task, 'records.html')}",
    )
    store = app.state.store
    now = int(time.time())
    other, _ = store.get_or_create_task(
        thread_ts=f"thr2-{now}", session_uuid="sess-x", conversation_id="c2",
        local_task_id="2", user_message="other", now=now, task_kind="dm_claude",
    )
    d = env / f"task-{other}" / "attachments"
    d.mkdir(parents=True)
    (d / "secret.txt").write_text("not yours")

    # Replay task's cookie against the other task's path.
    cookie = client.cookies.get(f"echo_att_{task}")
    fresh = TestClient(app, base_url="https://testserver")
    r = fresh.get(
        f"/api/tasks/{other}/attachments/secret.txt",
        headers={"accept": "application/json"},
        cookies={f"echo_att_{other}": cookie},
    )
    assert r.status_code == 401

    # A tampered cookie fails closed on its own task too.
    r = fresh.get(
        f"/api/tasks/{task}/attachments/app.js",
        headers={"accept": "application/json"},
        cookies={f"echo_att_{task}": cookie[:-3] + "xxx"},
    )
    assert r.status_code == 401
