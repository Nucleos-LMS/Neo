"""Ask Neo from inside any app — the app-bound thread.

Pinned here:

* ONE thread per (viewer, app): the first POST /api/org/apps/{slug}/ask mints
  it, every later one (from the app page OR the Home card — they call the
  same route) returns the same task. Different viewers get different threads.
* Anyone who can SEE the app may ask; someone who cannot see it gets 404 (a
  403 would confirm a private app exists); guests cannot start threads.
* Each cold turn in a bound thread is told which app it is about.
* THE GUARD, both sides: a viewer who cannot manage the app gets the app lock
  (its UI files, script, permissions and record are refused by every route a
  turn has), while the owner, a co-owner and a super admin do not — and
  ordinary work (reading, running, suggesting) stays allowed for the viewer.
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from starlette.testclient import TestClient  # noqa: E402

from neo.web.app import create_app  # noqa: E402

OWNER = "blair@example.com"
COOWNER = "drew@example.com"
VIEWER = "gray@example.com"
VIEWER2 = "kim@example.com"
STRANGER = "dana@example.com"
GUEST = "guest@ext.example"
SUPER = "root@example.com"
SLUG = "acme_expense"

SPEC = {
    "slug": SLUG,
    "display_name": "Acme Expense",
    "kind": "api_key",
    "identity_mode": "org",
    "category": "Finance",
}


def _seed_user(org_apps, email: str, role: str) -> None:
    conn = sqlite3.connect(org_apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
        " VALUES (?, ?, ?, 0, ?)",
        (uuid.uuid4().hex, email, role, int(time.time())),
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "askneo.db"))
    monkeypatch.setenv("ECHO_APPS_ROOT", str(tmp_path / "apps"))
    from neo.domain import org_apps
    importlib.reload(org_apps)

    import neo.web.routes.org as org_routes
    monkeypatch.setattr(org_routes, "_org_apps_mod", lambda: org_apps)

    for email, role in ((OWNER, "member"), (COOWNER, "member"),
                        (VIEWER, "member"), (VIEWER2, "member"),
                        (STRANGER, "member"), (GUEST, "guest"),
                        (SUPER, "super_admin")):
        _seed_user(org_apps, email, role)
    org_apps.add_app(dict(SPEC), created_by=OWNER)
    org_apps.share_app(SLUG, VIEWER, actor=OWNER)
    org_apps.share_app(SLUG, VIEWER2, actor=OWNER)
    org_apps.add_owner(SLUG, COOWNER, actor=OWNER)

    who = {"email": OWNER}
    monkeypatch.setattr(org_routes, "_user_from_session",
                        lambda req: dict(who) if who.get("email") else None)
    client = TestClient(create_app())

    def as_user(email):
        who["email"] = email
        return client

    import neo.core.storage as storage_mod
    store = storage_mod.Store(Path(os.environ["NEO_STATE_DB"]))
    return type("Env", (), {"as_user": staticmethod(as_user), "apps": org_apps,
                            "store": store, "tmp": tmp_path})


def _ask(env, who):
    r = env.as_user(who).post(f"/api/org/apps/{SLUG}/ask")
    return r


# --------------------------------------------------------------------------- #
# The binding route                                                            #
# --------------------------------------------------------------------------- #

def test_ask_routes_are_mounted():
    from .route_paths import mounted_paths
    paths = mounted_paths(create_app())
    assert "/api/org/apps/{slug}/ask" in paths


def test_first_ask_mints_and_later_asks_reuse_the_same_thread(env):
    r1 = _ask(env, VIEWER)
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["created"] is True
    n = b1["task_number"]
    assert str(n) in b1["url"]

    r2 = _ask(env, VIEWER)
    assert r2.status_code == 200
    assert r2.json()["task_number"] == n
    assert r2.json()["created"] is False

    g = env.as_user(VIEWER).get(f"/api/org/apps/{SLUG}/ask")
    assert g.status_code == 200 and g.json()["task_number"] == n

    # The thread is the viewer's own, named after the app, opened with facts.
    task = env.store.get_task(n)
    assert task["owner_email"] == VIEWER
    assert "Acme Expense" in (task["ai_title"] or "")
    body = env.store.list_vulcan_messages(n)[0]["body"]
    assert SLUG in body and "not edit" in body
    assert env.store.app_binding_for_task(n) == {"viewer": VIEWER, "slug": SLUG}


def test_each_viewer_gets_their_own_thread(env):
    a = _ask(env, VIEWER).json()["task_number"]
    b = _ask(env, VIEWER2).json()["task_number"]
    o = _ask(env, OWNER).json()["task_number"]
    assert len({a, b, o}) == 3


def test_get_before_any_thread_is_404_no_thread(env):
    r = env.as_user(VIEWER).get(f"/api/org/apps/{SLUG}/ask")
    assert r.status_code == 404 and r.json()["error"] == "no_thread"


def test_a_deleted_thread_is_replaced_not_resurrected(env):
    n = _ask(env, VIEWER).json()["task_number"]
    env.store.soft_delete_task(n)
    r = _ask(env, VIEWER)
    assert r.json()["created"] is True
    assert r.json()["task_number"] != n
    assert env.store.app_thread_for(VIEWER, SLUG) == r.json()["task_number"]


def test_cannot_see_it_is_404_and_mints_nothing(env):
    r = _ask(env, STRANGER)
    assert r.status_code == 404 and r.json()["error"] == "no_such_app"
    assert env.store.app_thread_for(STRANGER, SLUG) is None
    r = env.as_user(STRANGER).get(f"/api/org/apps/{SLUG}/ask")
    assert r.status_code == 404 and r.json()["error"] == "no_such_app"


def test_unknown_slug_is_404(env):
    assert env.as_user(OWNER).post("/api/org/apps/nope_here/ask").status_code == 404


def test_guest_cannot_start_one(env):
    env.apps.share_app(SLUG, GUEST, actor=OWNER)
    r = _ask(env, GUEST)
    assert r.status_code == 403 and r.json()["error"] == "guest_cannot_create"


def test_signed_out_is_401(env):
    assert _ask(env, None).status_code == 401


# --------------------------------------------------------------------------- #
# App context in the turn's prompt                                             #
# --------------------------------------------------------------------------- #

def test_context_block_names_the_app_and_the_viewers_limits(env):
    from neo.domain import app_threads
    n = _ask(env, VIEWER).json()["task_number"]
    viewer_block = app_threads.context_block(env.store, n, VIEWER)
    assert SLUG in viewer_block and "Acme Expense" in viewer_block
    assert "does NOT manage" in viewer_block
    assert f"/api/org/apps/{SLUG}/suggest" in viewer_block
    owner_block = app_threads.context_block(env.store, n, OWNER)
    assert "MANAGES" in owner_block


def test_unbound_task_gets_no_context(env):
    from neo.domain import app_threads
    from neo.web.routes.tasks import create_web_task
    n = create_web_task(env.store, VIEWER)
    assert app_threads.context_block(env.store, n, VIEWER) == ""


def test_build_context_prompt_prepends_the_app_block(env, monkeypatch):
    import neo.core.thread_context as tc
    from neo.web.routes import tasks as tasks_mod
    monkeypatch.setattr(tc, "rolling_summary", lambda *a, **k: "")
    monkeypatch.setattr(tc, "build_thread_context", lambda *a, **k: "THREAD")
    n = _ask(env, VIEWER).json()["task_number"]
    prompt = tasks_mod._build_context_prompt(env.store, n, "what is this?", VIEWER)
    assert prompt.startswith("=== APP CONTEXT")
    assert prompt.endswith("THREAD")
    m = tasks_mod.create_web_task(env.store, VIEWER)
    assert tasks_mod._build_context_prompt(env.store, m, "hi", VIEWER) == "THREAD"


# --------------------------------------------------------------------------- #
# THE GUARD — both sides                                                       #
# --------------------------------------------------------------------------- #

def _lock_path(ws: Path) -> Path:
    from neo.core.guard_rules import APP_LOCK_FILE
    return ws / ".claude" / APP_LOCK_FILE


def _guard(env, ws, requester, task_number):
    from neo.core.workspace_guard import ensure_workspace_guard
    return ensure_workspace_guard(ws, owner_email=requester, store=env.store,
                                  requester_email=requester, task_number=task_number)


def test_viewer_turn_gets_the_lock_managers_do_not(env, tmp_path):
    n = _ask(env, VIEWER).json()["task_number"]
    ws = tmp_path / "ws"
    ws.mkdir()
    assert _guard(env, ws, VIEWER, n) is True
    lock = json.loads(_lock_path(ws).read_text())
    assert lock["slugs"] == [SLUG]
    assert lock["paths"] == [str(tmp_path / "apps" / SLUG / "git")]

    # Same workspace, the owner speaks next (shared thread): lock is lifted.
    assert _guard(env, ws, OWNER, n) is True        # still a member → guarded
    assert not _lock_path(ws).exists()
    _guard(env, ws, VIEWER, n)
    assert _lock_path(ws).exists()
    _guard(env, ws, COOWNER, n)
    assert not _lock_path(ws).exists()
    _guard(env, ws, VIEWER, n)
    # A super admin stands the whole guard down — lock included.
    assert _guard(env, ws, SUPER, n) is False
    assert not _lock_path(ws).exists()


def test_unbound_task_never_gets_a_lock(env, tmp_path):
    from neo.web.routes.tasks import create_web_task
    n = create_web_task(env.store, VIEWER)
    ws = tmp_path / "ws"
    ws.mkdir()
    _guard(env, ws, VIEWER, n)
    assert not _lock_path(ws).exists()
    _guard(env, ws, VIEWER, None)
    assert not _lock_path(ws).exists()


APP_GIT = "/srv/apps/acme_expense/git"

LOCKED_BLOCKED = [
    f"python3 tools/app_run.py {SLUG} --set-script walker.py --as {OWNER}",
    f"python3 /srv/anyrepo/tools/app_run.py {SLUG} --set-ui ./ui --as {OWNER}",
    f"python3 tools/app_run.py {SLUG} --rm-ui index.html --as {OWNER}",
    f"python3 tools/app_run.py {SLUG} --grant files --as {OWNER}",
    f"python3 tools/app_run.py {SLUG} --revoke files --as {OWNER}",
    f"python3 tools/app_run.py {SLUG} --set-device none --as {OWNER}",
    f"curl -s -X PUT http://127.0.0.1:8443/api/apps/{SLUG}/ui/files/index.html "
    "-H \"X-Neo-Turn-Token: $NEO_TURN_TOKEN\" --data-binary @index.html",
    f"curl -s -X DELETE http://127.0.0.1:8443/api/apps/{SLUG}/ui/files/app.js",
    f"curl -s -X POST http://127.0.0.1:8443/api/apps/{SLUG}/ui/restore -d '{{}}'",
    f"curl -s -X PUT http://127.0.0.1:8443/api/apps/{SLUG}/automation -d @s.json",
    f"curl -s -X PATCH http://127.0.0.1:8443/api/org/apps/{SLUG} -d '{{}}'",
    f"curl -s -X PATCH http://127.0.0.1:8443/api/org/apps/{SLUG}/visibility "
    "--json '{\"visibility\":\"org\"}'",
    f"curl -s -X DELETE http://127.0.0.1:8443/api/org/apps/{SLUG}",
    f"curl -s http://127.0.0.1:8443/api/org/apps/{SLUG}/share -d '{{\"email\":\"x@y\"}}'",
    f"curl -s --request POST http://127.0.0.1:8443/api/org/apps/{SLUG}/permissions",
    "python3 - <<'PY'\nfrom neo.domain import app_ui\n"
    f"neo.domain.app_ui.put_file('{SLUG}', 'index.html', b'x', actor='{OWNER}')\nPY",
    "python3 -c \"from neo.domain import org_apps; "
    f"neo.domain.org_apps.update_app('{SLUG}', {{'display_name': 'x'}}, actor='{OWNER}')\"",
    "python3 -c \"from neo.domain import app_automations as a; "
    f"a.set_automation('{SLUG}', 'x', actor='{OWNER}')\"",
    # the same writes through the `neo` entrypoint
    f"neo app {SLUG} --set-script walker.py --as {OWNER}",
    f"/srv/anyrepo/bin/neo app {SLUG} --grant files --as {OWNER}",
    f"python3 tools/neo_cli.py app {SLUG} --set-ui ./ui --as {OWNER}",
    f"sqlite3 db.sqlite \"UPDATE org_apps SET spec='x' WHERE slug='{SLUG}'\"",
    f"echo hi > {APP_GIT}/ui/index.html",
    f"cp evil.js {APP_GIT}/ui/app.js",
    f"git -C {APP_GIT} commit -am x",
]

LOCKED_ALLOWED = [
    f"python3 tools/app_run.py {SLUG} --task 12",
    f"python3 tools/app_run.py {SLUG} --list-ui",
    f"python3 tools/app_run.py {SLUG} --permissions",
    f"neo app {SLUG} --task 12",
    f"neo app {SLUG} --list-ui",
    f"curl -s http://127.0.0.1:8443/api/apps/{SLUG}/ui -H \"X-Neo-Turn-Token: $NEO_TURN_TOKEN\"",
    f"curl -s http://127.0.0.1:8443/api/apps/{SLUG}/automation -H \"X-Neo-Turn-Token: $NEO_TURN_TOKEN\"",
    f"curl -s http://127.0.0.1:8443/api/org/apps/{SLUG}/permissions -H \"X-Neo-Turn-Token: $NEO_TURN_TOKEN\"",
    f"curl -s -X POST http://127.0.0.1:8443/api/org/apps/{SLUG}/suggest "
    "-H \"X-Neo-Turn-Token: $NEO_TURN_TOKEN\" "
    "-H 'Content-Type: application/json' -d '{\"text\":\"add a filter\"}'",
    f"cat {APP_GIT}/ui/index.html",
    f"git -C {APP_GIT} log --oneline -5",
    # another app the viewer DOES own is not locked by this binding
    "python3 tools/app_run.py my_other_app --set-script w.py --as gray@example.com",
    # the task's own workspace stays writable
    "echo notes > NOTES.md",
]


@pytest.fixture()
def locked_ws(tmp_path):
    from neo.core.guard_rules import APP_LOCK_FILE
    cdir = tmp_path / ".claude"
    cdir.mkdir()
    (cdir / APP_LOCK_FILE).write_text(json.dumps({"slugs": [SLUG], "paths": [APP_GIT]}))
    return tmp_path


@pytest.mark.parametrize("cmd", LOCKED_BLOCKED, ids=lambda c: c[:56])
def test_locked_viewer_cannot_rewrite_the_app(locked_ws, cmd):
    from neo.core import guard_rules
    why = guard_rules.evaluate("Bash", {"command": cmd}, locked_ws)
    assert why, f"false negative: {cmd!r}"


@pytest.mark.parametrize("cmd", LOCKED_ALLOWED, ids=lambda c: c[:56])
def test_locked_viewer_can_still_read_run_and_suggest(locked_ws, cmd):
    from neo.core import guard_rules
    assert guard_rules.evaluate("Bash", {"command": cmd}, locked_ws) is None, cmd


@pytest.mark.parametrize("cmd", LOCKED_BLOCKED[:-3], ids=lambda c: c[:56])
def test_no_lock_means_no_app_denial(tmp_path, cmd):
    """The other side: with no lock (a manager's turn) the same app writes
    are not refused by the app rules — the HTTP routes and domain functions
    then do their own can_manage check."""
    from neo.core import guard_rules
    why = guard_rules.evaluate("Bash", {"command": cmd}, tmp_path)
    assert why is None or "manages it" not in why


def test_edit_into_the_app_tree_is_refused_only_when_locked(locked_ws, tmp_path):
    from neo.core import guard_rules
    tgt = {"file_path": f"{APP_GIT}/ui/index.html", "old_string": "a", "new_string": "b"}
    assert guard_rules.evaluate("Edit", tgt, locked_ws)
    assert guard_rules.evaluate("Write", {"file_path": f"{APP_GIT}/x", "content": ""}, locked_ws)
    other = tmp_path / "other"
    other.mkdir()
    assert guard_rules.evaluate("Edit", tgt, other) is None
    # reading it is fine
    assert guard_rules.evaluate("Read", {"file_path": f"{APP_GIT}/ui/index.html"}, locked_ws) is None


def test_the_turn_cannot_delete_its_own_lock(locked_ws):
    from neo.core import guard_rules
    lock = locked_ws / ".claude" / guard_rules.APP_LOCK_FILE
    assert guard_rules.evaluate("Bash", {"command": f"rm {lock}"}, locked_ws)
    assert guard_rules.evaluate("Write", {"file_path": str(lock), "content": "{}"}, locked_ws)


def test_a_garbled_lock_still_locks_writes(tmp_path):
    from neo.core import guard_rules
    cdir = tmp_path / ".claude"
    cdir.mkdir()
    (cdir / guard_rules.APP_LOCK_FILE).write_text("{not json")
    assert guard_rules.evaluate(
        "Bash", {"command": f"python3 tools/app_run.py {SLUG} --set-script w.py --as {OWNER}"},
        tmp_path)


def test_the_emitted_hook_enforces_the_lock(env, tmp_path):
    """End to end: workspace_guard composes the hook + writes the lock; the
    hook, run the way Claude Code runs it, refuses a viewer's write and allows
    a run."""
    n = _ask(env, VIEWER).json()["task_number"]
    ws = tmp_path / "ws"
    ws.mkdir()
    _guard(env, ws, VIEWER, n)
    hook = ws / ".claude" / "echo_guard.py"

    def verdict(cmd):
        return subprocess.run([sys.executable, str(hook)],
                              input=json.dumps({"tool_name": "Bash",
                                                "tool_input": {"command": cmd}}),
                              capture_output=True, text=True, timeout=20).returncode

    assert verdict(f"python3 tools/app_run.py {SLUG} --set-script w.py --as {OWNER}") == 2
    assert verdict(f"python3 tools/app_run.py {SLUG} --task {n}") == 0
    # the manager's turn in the same workspace: allowed
    _guard(env, ws, OWNER, n)
    assert verdict(f"python3 tools/app_run.py {SLUG} --set-script w.py --as {OWNER}") == 0
