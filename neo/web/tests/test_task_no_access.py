"""Opening a thread you are not on (Avery opened one).

It used to 404 into the full thread chrome ("Couldn't load this task"), and the
SPA then cached that failure as an EMPTY thread with a live composer. Now:

  * an org MEMBER without access gets 403 ``task_no_access`` carrying the
    thread's TITLE ONLY (no messages, summary, owner email, participants) and
    their own pending/declined request, so the page can say "You don't have
    access" with a Request-access button;
  * a guest / outsider keeps the plain 404 (existence never disclosed);
  * a truly missing task is still a 404; owner and shared viewers still 200;
  * the button files a ``thread`` access request with NO requesting task: it
    posts nothing into anyone's thread, the owner's card says no "Task #0",
    and the answer rings the requester's bell instead of waking a turn.
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import importlib
import json
import sys
from neo.web.tests._modswap import modswap as _modswap  # noqa: E402
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

OWNER = "owner@example.com"
MEMBER = "member@example.com"
GUEST = "guest@example.com"
SHARED = "shared@example.com"
SECRET_BODY = "the secret plan is in the second paragraph"
SUMMARY = "Summary that must not leak"
TITLE = "Q4 pricing rollout"


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.delenv("ECHO_TURN_TOKEN", raising=False)
    from neo.core import storage
    importlib.reload(storage)
    store = storage.Store(tmp_path / "state.db")
    tn, _ = store.get_or_create_task(
        thread_ts="thr-1", session_uuid="s1", conversation_id="c1",
        local_task_id="1", user_message=TITLE, now=1000, task_kind="dm_claude",
        owner_email=OWNER)
    store.append_vulcan_message(task_number=tn, author=LEGACY_PRIMARY_AUTHOR, source="vulcan",
                                body=SECRET_BODY, now=1001)
    store.share_task(tn, SHARED, shared_by=OWNER)
    try:
        store.update_task_summary(tn, SUMMARY)  # best effort: not every build has it
    except Exception:  # noqa: BLE001
        pass

    # Import by the canonical name, not the `org_apps` shim: earlier tests in
    # the full suite can drop neo.domain.org_apps from sys.modules, and then
    # reloading the stale shim object raises "module ... not in sys.modules"
    # (CI). Pin the shim name to the same object for this test.
    import sys
    # import_module re-imports when the entry was dropped; `from neo.domain
    # import org_apps` would hand back the stale package attribute instead.
    oa = importlib.import_module("neo.domain.org_apps")
    importlib.reload(oa)
    _modswap(monkeypatch, "org_apps", oa)
    roles = {OWNER: "member", MEMBER: "member", SHARED: "member", GUEST: "guest"}
    monkeypatch.setattr(oa, "_role_of", lambda e: roles.get((e or "").lower()))
    from neo.domain import access_requests as ar
    from neo.web.routes import api, access_requests as ar_route
    import neo.core.notify_user as nu
    rang: list = []
    monkeypatch.setattr(nu, "notify_request", lambda *a, **k: rang.append(k) or [])
    bell: list = []
    monkeypatch.setattr(nu, "persist_inapp", lambda s, **k: bell.append(k) or True)

    who = {"email": MEMBER}
    monkeypatch.setattr(api, "_user_from_session", lambda _r: {"email": who["email"], "provider": "google"})
    monkeypatch.setattr(ar_route, "_user_from_session", lambda _r: {"email": who["email"], "provider": "google"})
    monkeypatch.setattr(api, "_scope", lambda _r: who["email"])

    app = FastAPI()
    app.state.store = store
    app.include_router(api.router)
    ar_route.register_router(app)
    return {"c": TestClient(app), "store": store, "tn": tn, "who": who,
            "ar": ar, "route": ar_route, "rang": rang, "bell": bell}


def _as(env, email):
    env["who"]["email"] = email


def test_member_without_access_gets_403_with_title_only(env):
    r = env["c"].get(f"/api/tasks/{env['tn']}?tail=60")
    assert r.status_code == 403, r.text
    j = r.json()
    assert j == {"error": "task_no_access", "task_number": env["tn"],
                 "title": TITLE, "request": None}
    raw = r.text
    for leak in (SECRET_BODY, SUMMARY, OWNER, SHARED, "messages", "participants"):
        assert leak not in raw, f"no-access payload leaked {leak!r}"


def test_guest_and_outsider_get_plain_404(env):
    for who in (GUEST, "mailbox1072@mail.example"):
        _as(env, who)
        r = env["c"].get(f"/api/tasks/{env['tn']}")
        assert r.status_code == 404 and r.json() == {"error": "not_found"}, who
        assert TITLE not in r.text


def test_missing_task_is_still_404(env):
    r = env["c"].get("/api/tasks/987654")
    assert r.status_code == 404 and r.json() == {"error": "not_found"}


@pytest.mark.parametrize("who", [OWNER, SHARED])
def test_owner_and_shared_still_open_it(env, who):
    _as(env, who)
    r = env["c"].get(f"/api/tasks/{env['tn']}")
    assert r.status_code == 200, r.text
    assert any(SECRET_BODY in (m.get("body") or "") for m in r.json()["messages"])


def test_side_endpoints_never_leak_messages(env):
    """The page's poll and per-task GETs stay plain 404 for a non-viewer."""
    tn = env["tn"]
    for path in (f"/api/tasks/{tn}/messages?since=0", f"/api/tasks/{tn}/participants",
                 f"/api/tasks/{tn}/threadcard", f"/api/tasks/{tn}/card"):
        r = env["c"].get(path)
        assert r.status_code == 404, (path, r.status_code)
        assert SECRET_BODY not in r.text and TITLE not in r.text, path


def test_request_access_from_the_screen(env):
    c, store, tn, ar = env["c"], env["store"], env["tn"], env["ar"]
    before = len(store.list_vulcan_messages(tn, since_id=0))
    r = c.post("/api/access-requests", json={"resource": "thread", "id": str(tn)})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "pending" and j["owner"] == OWNER and j["owner_name"]
    row = ar.get(j["request_id"])
    assert row["task_number"] == 0 and row["requester"] == MEMBER
    assert len(store.list_vulcan_messages(tn, since_id=0)) == before, \
        "nothing is posted into the owner's thread"
    assert store.list_vulcan_messages(0, since_id=0) == [], \
        "and no orphan 'Asked ...' row is written for a task that isn't there"
    assert env["rang"] and env["rang"][0]["to_email"] == OWNER
    meta = json.loads(store.get_vulcan_draft(row["inbox_task"], row["draft_id"])["draft_meta_json"])
    assert meta["task_number"] is None, "the owner's card must not say Task #0"

    # Reopening shows the pending state; a second tap doesn't file again.
    r = c.get(f"/api/tasks/{tn}")
    assert r.status_code == 403
    req = r.json()["request"]
    assert req["status"] == "pending" and req["id"] == row["id"] and req["owner_name"]
    assert OWNER not in r.text
    again = c.post("/api/access-requests", json={"resource": "thread", "id": str(tn)})
    assert again.json()["request_id"] == row["id"] and again.json()["duplicate"]

    # Owner approves: thread shared, NO turn woken, requester's bell rings.
    woke: list = []
    ar.decide(row["id"], clicker=OWNER, decision="approve", store=store)
    out = ar.sweep(store, wake=lambda x: env["route"]._wake(None, store, x) and not woke.append(x))
    assert out["woken"] == 1
    assert env["bell"] and env["bell"][-1]["to_email"] == MEMBER
    assert env["bell"][-1]["url"].endswith(f"/app/tasks/{tn}")
    assert c.get(f"/api/tasks/{tn}").status_code == 200


def test_declined_request_shows_on_reopen_and_can_be_asked_again(env):
    c, store, tn, ar = env["c"], env["store"], env["tn"], env["ar"]
    rid = c.post("/api/access-requests", json={"resource": "thread", "id": str(tn)}).json()["request_id"]
    ar.decide(rid, clicker=OWNER, decision="deny", store=store)
    ar.sweep(store, wake=lambda x: env["route"]._wake(None, store, x))
    assert "declined" in env["bell"][-1]["title"]
    assert c.get(f"/api/tasks/{tn}").json()["request"]["status"] == "denied"
    r = c.post("/api/access-requests", json={"resource": "thread", "id": str(tn)})
    assert r.status_code == 200 and not r.json()["duplicate"]


def test_guest_cannot_file_from_the_screen(env):
    _as(env, GUEST)
    r = env["c"].post("/api/access-requests", json={"resource": "thread", "id": str(env["tn"])})
    assert r.status_code == 404
