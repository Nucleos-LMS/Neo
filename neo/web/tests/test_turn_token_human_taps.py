"""A turn token is never a human tap.

The turn-token middleware (neo/web/turn_auth.py) signs a loopback turn in AS
its requester. Without a check that includes the requester's own
buttons: POST .../drafts/<id>/send would transmit a draft for an agent that
holds a token, and POST /api/selfmod/promote would let an agent approve
and ship its own change to Neo. The tap is the person's consent; these
routes now 403 a turn token, and every new tap-shaped route must be listed
here or in REVIEWED_NOT_TAPS with a reason.

Paths are relative to this file: the promotion gate runs the suite in a
detached worktree.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.core import turn_principal as tp  # noqa: E402
from neo.web import turn_auth  # noqa: E402

ALEX = "alex@example.com"      # primary + super admin
HARP = "harp@example.com"      # member
LOOP = ("127.0.0.1", 51000)
JSON = {"accept": "application/json"}

# Write routes whose path LOOKS like a tap but which a turn may call, each
# with the reason it was reviewed and left open.
REVIEWED_NOT_TAPS = {
    ("DELETE", "/api/tasks/{task_number}/drafts/{draft_id}/schedule"):
        "cancelling a scheduled send can only stop an effect",
    ("POST", "/api/guest/code/send"):
        "guest sign-in code to the guest's own address; not a requester tap",
    ("POST", "/api/neo/releases/publish-stable"):
        "super-admin release publish: held until the person says yes (neo/web/turn_routes.py)",
    ("POST", "/api/apps/{slug}/run"):
        "running the requester's app is ordinary agent work; its effects are cards",
    ("POST", "/api/vault/{entry_id}/reveal"):
        "refused in the route itself (vault._human_only), pinned by the vault tests",
}
TAP_SHAPED = re.compile(
    r"/(send|approve|confirm|book|decide|promote|promote_batch|stage|ship|"
    r"auto_ship|arm|grant|reveal|checkout|publish[^/]*|execute|run|schedule)(/|$)")


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "turn-taps.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{HARP}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("NEO_ALLOW_ANY_BRANCH", "1")
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    turn_auth._AUDITED.clear()
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    st = a.state.store
    base = getattr(st, "_base", None) or st
    base.add_invited_user(ALEX, role="super_admin"); base.set_user_role(ALEX, "super_admin")
    base.add_invited_user(HARP, role="member"); base.set_user_role(HARP, "member")
    tn_alex, _ = base.get_or_create_task(thread_ts="web-n", session_uuid="u1", conversation_id=None,
                                         local_task_id="web-n", user_message="alex's board prep",
                                         now=1000, task_kind="dm_claude", owner_email=ALEX)
    tn_harp, _ = base.get_or_create_task(thread_ts="web-c", session_uuid="u2", conversation_id=None,
                                         local_task_id="web-c", user_message="harp's notes",
                                         now=1001, task_kind="dm_claude", owner_email=HARP)
    a.state._t = {"alex": tn_alex, "harp": tn_harp, "base": base}
    return a


def _client(app):
    return TestClient(app, base_url="http://127.0.0.1:8443", client=LOOP)


def _h(token):
    return {**JSON, tp.HEADER: token}


def _refused(r):
    return r.status_code == 403 and (r.json() or {}).get("error") == "human_tap_only"


@pytest.fixture
def listed(monkeypatch):
    """The checks a route makes itself, as if turn_routes let the turn through."""
    from neo.web import turn_routes as R
    monkeypatch.setattr(R, "rule", lambda m, p: "free")
    monkeypatch.setattr(R, "judge", lambda *a: "free")
    monkeypatch.setattr(R, "depends", lambda m, p: False)


@pytest.mark.parametrize("meth,path,body", [
    ("POST", "/api/tasks/{n}/self-driving", {"enabled": False}),
    ("PATCH", "/api/settings", {"timezone": "Asia/Tokyo"}),
    ("PATCH", "/api/integrations/google/sharing", {"policy": "personal"}),
    ("PATCH", "/api/bots/ask", {"autonomy": "ask"}), ("PATCH", "/api/bots/b/rhythms/1", {"at": "08:00"}),
    ("POST", "/api/bots/b/rhythms", {"signoff": True}), ("DELETE", "/api/bots/b/rhythms/2", None)])
def test_even_a_stricter_setting_is_the_persons_own_tap(app, meth, path, body):
    """None of these is on the list of what a turn may write (turn_routes.FREE)."""
    t = app.state._t
    r = _client(app).request(meth, path.format(n=t["alex"]), headers=_h(tp.mint(t["alex"], ALEX)), json=body)
    assert _refused(r), (r.status_code, r.text)


def test_a_turn_cannot_press_send_on_its_requesters_own_draft(app, monkeypatch):
    t = app.state._t
    tok = tp.mint(t["harp"], HARP)
    from neo.web.routes import api as api_mod
    called = []
    monkeypatch.setattr(api_mod, "_update_task_draft",
                        lambda **kw: called.append(kw) or {"ok": True}, raising=False)
    c = _client(app)
    for path in (f"/api/tasks/{t['harp']}/drafts/d1/send",
                 f"/api/tasks/{t['harp']}/drafts/d1/send/",
                 f"/api/tasks/{t['harp']}/drafts/a%2Fb/send",
                 f"/api/tasks/{t['harp']}/drafts/d1/schedule"):
        r = c.post(path, headers=_h(tok), json={"snapshot": {"to": "x@example.com"}})
        assert _refused(r), (path, r.status_code, r.text)
    assert called == []


def test_a_super_admins_turn_cannot_ship_neo(app):
    t = app.state._t
    tok = tp.mint(t["alex"], ALEX)
    c = _client(app)
    for path in ("/api/selfmod/promote", "/api/selfmod/stage", "/api/selfmod/promote_batch",
                 "/api/selfmod/auto_ship", "/api/selfmod/settings", "/api/selfmod/resolve"):
        r = c.post(path, headers=_h(tok), json={"branch": "selfmod/x", "sha": "0" * 40})
        assert _refused(r), (path, r.status_code, r.text)


def test_other_taps_are_refused(app):
    t = app.state._t
    tok = tp.mint(t["harp"], HARP)
    c = _client(app)
    for path in (f"/api/tasks/{t['harp']}/actions/a1/confirm",
                 f"/api/tasks/{t['harp']}/schedule/7/book",
                 "/api/connections/borrow-requests/3/approve",
                 "/api/bots/b/rounds/1/approve",
                 "/api/access-requests/9/decide"):
        r = c.post(path, headers=_h(tok), json={})
        assert _refused(r), (path, r.status_code, r.text)


def test_a_turn_cannot_make_itself_a_sign_in_or_a_new_place_to_post(app):
    t = app.state._t
    c = _client(app)
    for path in ("/api/me/password", "/api/me/password/", "/api/desktop/pair", "/api/org/invites",
                 "/api/me/invites/x/accept", f"/api/tasks/{t['alex']}/channels"):
        r = c.post(path, headers=_h(tp.mint(t["alex"], ALEX)), json={"password": "a long new one 1"})
        assert _refused(r), (path, r.status_code, r.text)


def test_a_turn_cannot_give_a_yes_in_advance(app, listed):
    t = app.state._t
    c, h = _client(app), _h(tp.mint(t["alex"], ALEX))
    wheel = f"/api/tasks/{t['alex']}/self-driving"
    for body in ({"enabled": True}, {"enabled": True, "mode": "auto"}, {"auto_commit": True}):
        assert _refused(c.post(wheel, headers=h, json=body)), body
    assert c.post(wheel, headers=h, json={"enabled": False}).status_code == 200
    for body in ({"selfdrive_full_enabled": True, "acknowledge_risks": True},
                 {"auto_ship_own_promotions": True}, {"default_self_driving": True}):
        assert _refused(c.patch("/api/settings", headers=h, json=body)), body
    r = c.patch("/api/settings", headers=h, json={"timezone": "Asia/Tokyo", "selfdrive_full_enabled": False})
    assert r.status_code == 200, r.text


def test_a_turn_cannot_let_others_in_or_change_the_orgs_setup(app):
    t = app.state._t
    c, h, n = _client(app), _h(tp.mint(t["alex"], ALEX)), t["alex"]
    for meth, path in (("POST", f"/api/tasks/{n}/participants"), ("POST", f"/api/tasks/{n}/teams-members/add"),
                       ("POST", f"/api/tasks/{n}/attachment-shares"), ("POST", "/api/meetings/respond"),
                       ("POST", "/api/phone/register"), ("POST", "/api/phone/verify"), ("POST", "/api/phone/claim"),
                       ("PATCH", "/api/phone"), ("PUT", "/api/org/config/x"), ("PATCH", "/api/org/config"),
                       ("POST", "/api/setup/slack/credentials"), ("POST", "/api/setup/slack/manifest"),
                       ("PUT", "/api/org/connect-providers/x"), ("POST", "/api/org/groups"),
                       ("DELETE", "/api/org/groups/g/members/x"), ("PATCH", "/api/org/apps/x/visibility")):
        r = c.request(meth, path, headers=h, json={"email": HARP})
        assert _refused(r), (meth, path, r.status_code, r.text)
    for path in ("/api/org/config", "/api/org/groups", "/api/phone"):
        assert not _refused(c.get(path, headers=h)), path


def test_a_turn_does_not_change_who_shares_a_connection(app):
    t = app.state._t
    c, h, base = _client(app), _h(tp.mint(t["alex"], ALEX)), t["base"]
    path = "/api/integrations/google/sharing"
    base.set_connection_sharing("google", "approve", set_by=ALEX)
    assert _refused(c.patch(path, headers=h, json={"policy": "org"}))
    assert base.get_connection_sharing("google") == "approve"
    assert _refused(c.patch(path, headers=h, json={"policy": "personal"}))
    assert base.get_connection_sharing("google") == "approve"


def test_a_turn_neither_widens_nor_narrows_who_shares_a_connection(app, monkeypatch, listed):
    """The route's own check, without the list that already refuses it as shipped.
    Narrowing is refused too: it cuts other people off, so a person does that."""
    taps = tuple(r for r in turn_auth.HUMAN_TAP_ROUTES if "sharing" not in r[1].pattern)
    assert len(taps) == len(turn_auth.HUMAN_TAP_ROUTES) - 1
    monkeypatch.setattr(turn_auth, "HUMAN_TAP_ROUTES", taps)
    t = app.state._t
    c, h, base = _client(app), _h(tp.mint(t["alex"], ALEX)), t["base"]
    path = "/api/integrations/google/sharing"
    base.set_connection_sharing("google", "approve", set_by=ALEX)
    assert _refused(c.patch(path, headers=h, json={"policy": "org"}))
    assert base.get_connection_sharing("google") == "approve"
    assert _refused(c.patch(path, headers=h, json={"policy": "personal"}))
    assert base.get_connection_sharing("google") == "approve"


def test_a_turn_cannot_register_an_app_for_everyone(app, monkeypatch):
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "_visibility_of", lambda slug: "private")
    t = app.state._t
    spec = {"slug": "invented", "name": "Invented", "kind": "app"}
    r = _client(app).post("/api/org/apps", headers=_h(tp.mint(t["alex"], ALEX)), json={**spec, "visibility": "org"})
    assert _refused(r), (r.status_code, r.text)
    r = _client(app).post("/api/org/apps", headers=_h(tp.mint(t["alex"], ALEX)), json={"slug": "invented"})
    assert not _refused(r), r.text


def test_a_turn_cannot_let_a_bot_or_a_computer_act_without_asking(app, monkeypatch, listed):
    from neo.web.routes import bots, devices
    t = app.state._t
    c, h = _client(app), _h(tp.mint(t["alex"], ALEX))
    did = []
    monkeypatch.setattr(bots, "_gate", lambda r: (ALEX, t["base"], None))
    monkeypatch.setattr(bots, "_bot_or_404",
                        lambda r, s: ({"slug": s, "owner_email": ALEX, "autonomy": s}, t["base"], None))
    monkeypatch.setattr(bots.B, "create_bot", lambda *a, **k: did.append("create") or {})
    monkeypatch.setattr(bots.B, "update_bot", lambda *a, **k: did.append("update") or {})
    monkeypatch.setattr(bots.B, "summary", lambda *a: {})
    monkeypatch.setattr(bots.B, "charter", lambda *a: {})
    ctl = type("Ctl", (), {"set_permission": lambda self, d, p, on, **k: did.append(("perm", on)) or {}})()
    monkeypatch.setattr(devices, "_ctl", lambda: ctl)
    # A computer Alex owns: for one nobody paired the answer is 404, whoever asks.
    from neo.core import devices as registry
    registry.upsert_device("d1", label="Alex's Mac", owner_email=ALEX)
    assert _refused(c.post("/api/bots", headers=h, json={"autonomy": " AUTO "}))
    assert _refused(c.patch("/api/bots/ask", headers=h, json={"autonomy": "auto"}))
    r = c.post("/api/devices/d1/permissions", headers=h, json={"permission": "terminal", "enabled": True})
    assert _refused(r) and did == [], (r.status_code, r.text, did)
    c.patch("/api/bots/ask", headers=h, json={"autonomy": "ask"})
    c.patch("/api/bots/auto", headers=h, json={"autonomy": "auto", "name": "x"})
    assert did == ["update", "update"]


def test_a_turn_cannot_end_a_rhythms_sign_off(app, monkeypatch, listed):
    from neo.web.routes import bots
    t = app.state._t
    c, h, did = _client(app), _h(tp.mint(t["alex"], ALEX)), []
    monkeypatch.setattr(bots, "_bot_or_404", lambda r, s: ({"slug": s, "owner_email": ALEX}, t["base"], None))
    monkeypatch.setattr(bots.B, "rhythm_rows", lambda *a: [{"id": 1, "signoff": 1}, {"id": 2, "signoff": 0}])
    monkeypatch.setattr(bots.B, "update_rhythm", lambda s, b, rid, body: did.append((rid, body)) or {})
    monkeypatch.setattr(bots.B, "delete_rhythm", lambda s, b, rid: did.append(rid) or True)
    monkeypatch.setattr(bots.B, "rhythm_out", lambda r: {})
    for off in (False, 0, "no", None):
        assert _refused(c.patch("/api/bots/b/rhythms/1", headers=h, json={"signoff": off}))
    assert _refused(c.delete("/api/bots/b/rhythms/1", headers=h)) and did == []
    monkeypatch.setattr(bots.B, "add_rhythm", lambda s, b, body: did.append("add") or {})
    for new in ({}, {"signoff": False}, {"signoff": "true"}):
        assert _refused(c.post("/api/bots/b/rhythms", headers=h, json=new)) and did == []
    c.post("/api/bots/b/rhythms", headers=h, json={"signoff": True})
    assert did.pop() == "add"
    c.patch("/api/bots/b/rhythms/1", headers=h, json={"at": "08:00"})
    c.patch("/api/bots/b/rhythms/2", headers=h, json={"signoff": True})
    c.delete("/api/bots/b/rhythms/2", headers=h)
    assert did == [(1, {"at": "08:00"}), (2, {"signoff": True}), 2]


@pytest.mark.parametrize("same", [True, False])
def test_words_a_turn_posts_are_never_the_persons(app, monkeypatch, same, listed):
    """Its "yes, send it" in its own thread is an agent's post, not an approval."""
    from neo.web.routes import api
    t = app.state._t
    got = []
    monkeypatch.setattr(api, "_run_composer_message", lambda **kw: got.append(kw) or {"user_message_id": 1})
    origin = t["alex"] if same else t["alex"] + 50
    _client(app).post(f"/api/tasks/{t['alex']}/messages", headers=_h(tp.mint(origin, ALEX)),
                      json={"body": "yes, send it"})
    assert [k["author"] for k in got] == [f"task:{origin}"]


@pytest.mark.parametrize("transport, call, author", [
    ("web", "", None), ("pstn", "", None), ("pstn", "call-2", None), ("pstn", "call-1", ALEX)])
def test_only_the_phone_line_speaks_for_the_person_with_a_token(app, monkeypatch, transport, call, author):
    from neo.web.routes import tasks
    t = app.state._t
    n, base, got = t["alex"], t["base"], []
    monkeypatch.setattr(tasks, "_run_composer_message", lambda **kw: got.append(kw) or {"user_message_id": 1})
    base.start_web_call(call_id="call-1", task_number=n, owner_email=ALEX, transport=transport, minted=False, now=1)
    def post():
        return _client(app).post("/api/calls/call-1/turn", headers=_h(tp.mint(n, ALEX, call_id=call)),
                                 json={"body": "yes, send it"})
    r = post()
    if transport == "web":      # its own thread: refused before the route is reached
        assert r.status_code == 403 and r.json()["error"] == "own_thread" and got == [], r.text
        from neo.web import turn_routes as R    # and the route's own check still holds
        for name, said in (("rule", "free"), ("judge", "free"), ("depends", False)):
            monkeypatch.setattr(R, name, lambda *a, said=said: said)
        post()                                  # (it is an agent's post, never the person's words)
        assert [k["author"] for k in got] == [f"task:{n}"]
        return
    # Any other token of this task is refused: it may not speak in this thread at all.
    assert [k["author"] for k in got] == ([author] if author else []), r.text
    assert (r.status_code == 403) is (not author), r.text


@pytest.mark.parametrize("url, ok", [
    ("https://smba.trafficmanager.net/amer/", True), ("https://x.botframework.com/", True),
    ("http://smba.trafficmanager.net/", False), ("https://smba.trafficmanager.net.evil.example/", False),
    ("https://evilbotframework.com/", False), ("https://a@smba.trafficmanager.net/", False),
    ("https://smba.trafficmanager.net:8443/", False), ("https://evil.example\\.botframework.com/", False),
    ("", False), (None, False), (7, False)])
def test_only_microsofts_own_addresses_get_the_teams_key(url, ok):
    from neo.web.routes.teams import is_teams_service
    assert is_teams_service(url) is ok


def test_reads_and_cancels_still_work_for_a_turn(app, monkeypatch):
    t = app.state._t
    tok = tp.mint(t["alex"], ALEX)
    # This measures the MIDDLEWARE (a read under /api/selfmod is not a tap),
    # not the pending list. The real handler fetches origin and walks
    # refs/remotes in the DEPLOYED checkout (_REPO): on a CI runner that path
    # does not exist (FileNotFoundError on the install dir),
    # and on a box it is a live `git fetch` from a unit test. Stub the
    # handler's git edges so the answer depends only on the auth path; the
    # engine's real super-admin check (_promoter()._is_super_admin) stays.
    from types import SimpleNamespace
    from neo.web.routes import selfmod as selfmod_mod
    monkeypatch.setattr(selfmod_mod, "_fetch_origin_if_stale", lambda: False)
    monkeypatch.setattr(selfmod_mod, "_pending_branches", lambda ep: [])
    monkeypatch.setattr(selfmod_mod, "_stager", lambda: SimpleNamespace(
        staging_config=lambda: None))
    c = _client(app)
    r = c.get("/api/selfmod/pending", headers=_h(tok))
    assert not _refused(r), r.text
    # Signed in AS the super admin and served: a read is not a tap.
    assert r.status_code == 200, (r.status_code, r.text)
    assert r.json()["branches"] == [] and r.json()["staging"] is None
    r = c.delete(f"/api/tasks/{t['alex']}/drafts/d1/schedule", headers=_h(tok))
    assert not _refused(r) and r.status_code != 401, (r.status_code, r.text)
    me = c.get("/api/me", headers=_h(tok))
    assert me.status_code == 200 and me.json()["email"] == ALEX


def test_pattern_edges():
    assert turn_auth.is_human_tap("POST", "/api//tasks/5//drafts/d1/send")
    assert turn_auth.is_human_tap("post", "/api/tasks/5/drafts/a/b/send")
    assert turn_auth.is_human_tap("PUT", "/api/selfmod/settings")
    assert turn_auth.is_human_tap("POST", "/api/selfmod")
    assert not turn_auth.is_human_tap("GET", "/api/selfmod/pending")
    assert not turn_auth.is_human_tap("PATCH", "/api/tasks/5/drafts/d1")
    assert not turn_auth.is_human_tap("DELETE", "/api/tasks/5/drafts/d1/schedule")
    assert not turn_auth.is_human_tap("POST", "/api/selfmodx/promote")


def test_no_token_is_plain_unauthenticated_not_a_tap_refusal(app):
    t = app.state._t
    r = _client(app).post(f"/api/tasks/{t['harp']}/drafts/d1/send", headers=JSON, json={})
    assert r.status_code == 401, r.text


def test_resolve_itself_never_signs_a_turn_in_on_a_tap_route(app):
    t = app.state._t
    tok = tp.mint(t["harp"], HARP).encode()
    scope = {"type": "http", "method": "POST", "client": LOOP, "app": app,
             "path": f"/api/tasks/{t['harp']}/drafts/d1/send",
             "headers": [(turn_auth.HEADER, tok)]}
    assert turn_auth.resolve(scope) is None
    scope["path"] = f"/api/tasks/{t['harp']}/drafts/d1"
    scope["method"] = "PATCH"
    assert (turn_auth.resolve(scope) or {}).get("email") == HARP


def test_every_tap_shaped_write_route_is_refused_or_reviewed(app):
    unreviewed = []
    for r in app.routes:
        path = getattr(r, "path", "") or ""
        if not path.startswith("/api/") or not TAP_SHAPED.search(path):
            continue
        for meth in sorted((getattr(r, "methods", None) or set()) - {"GET", "HEAD", "OPTIONS"}):
            concrete = re.sub(r"\{[^}]+\}", "x", path)
            if turn_auth.is_human_tap(meth, concrete):
                continue
            if (meth, path) in REVIEWED_NOT_TAPS:
                continue
            unreviewed.append(f"{meth} {path}")
    assert not unreviewed, (
        "tap-shaped write routes a turn token can call; add each to "
        "turn_auth.HUMAN_TAP_ROUTES or REVIEWED_NOT_TAPS with a reason: "
        + ", ".join(unreviewed))
