""""Ask me first" on a shared sign-in, end to end (routes/grants.py, the
"connection" kind of domain/access_requests.py, connections.shared_use_approved).

The member asks, the owner hears about it and answers, and what the member's
Neo gets from the credential choke point follows the answer. Before, the page
promised this and nothing filed a request, nobody was told, an approval was
never read, and the wrappers handed the shared file over with nobody asked.
"""
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import connections as conns  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402

ALEX = "alex@example.com"        # primary: owns the built-in connections
KIT = "kit@example.com"      # member who asks
ROBIN = "robin@example.com"      # member who registered an app of their own
GUEST = "guest@example.com"
APP = "clickup"                  # a built-in with one shared sign-in
OWN = "robins_tool"


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return self

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


@pytest.fixture
def app(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "grants-test.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ",".join((ALEX, KIT, ROBIN, GUEST)))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("NEO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setattr(conns, "PRIMARY_USER", ALEX, raising=False)
    for k in ("NEO_REQUESTER", "ECHO_REQUESTER", "NEO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    import neo.web.app as m
    a = m.create_app()
    base = a.state.store
    base = getattr(base, "_base", base)
    for who, role in ((ALEX, "super_admin"), (KIT, "member"), (ROBIN, "member"),
                      (GUEST, "guest")):
        base.add_invited_user(who, role=role)
        base.set_user_role(who, role)
    (creds / "clickup_token.json").write_text(json.dumps({"api_key": "invented"}))
    a.state.t_base, a.state.t_creds = base, creds
    return a


@pytest.fixture
def base(app):
    return app.state.t_base


def _as(app, email):
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return c


def _ask(app, who=KIT, slug=APP, status=201):
    r = _as(app, who).post(f"/api/connections/{slug}/request-borrow",
                           json={"reason": "the weekly report"})
    assert r.status_code == status, r.text
    return r.json()["request"]["id"] if status in (200, 201) else r.json()


def _answer(app, rid, what="approve", who=ALEX):
    return _as(app, who).post(f"/api/connections/borrow-requests/{rid}/{what}")


def _usable(who=KIT, slug=APP):
    """Both ways the shared sign-in reaches a member's Neo must agree."""
    grant = conns.credentials_for(who, slug)
    default = Path("/nonexistent/shared.json")
    try:
        wrapper = conns.resolve_token_file(slug, user=who, default=default) != default
    except conns.CredentialDenied:
        wrapper = False
    assert wrapper is bool(grant.available)
    assert (conns.shared_session_denial(who, slug) is None) is wrapper
    return wrapper


def _registered(app, owner=ROBIN, slug=OWN):
    from neo.domain import org_apps
    org_apps.add_app({"slug": slug, "display_name": "Robin's tool", "kind": "api_key",
                      "identity_mode": "org",
                      "api_base_url": "https://api.example.com"},
                     created_by=owner, visibility="org")
    conns.org_credential_file(slug).write_text(json.dumps({"api_key": "invented"}))


def test_anonymous_gets_nothing(app):
    c = TestClient(app, base_url="https://testserver")
    assert c.post(f"/api/connections/{APP}/request-borrow").status_code == 401
    assert c.get("/api/connections/borrow-requests").status_code == 401
    assert c.post("/api/connections/borrow-requests/x/approve").status_code == 401
    assert c.post("/api/connections/borrow-requests/x/deny").status_code == 401
    assert c.post(f"/api/connections/{APP}/take-back").status_code == 401


def test_nobody_asked_means_nobody_uses_it(app):
    assert _usable() is False
    assert _usable(ALEX) is True
    with pytest.raises(conns.CredentialDenied, match="owner's yes"):
        conns.resolve_token_file(APP, user=KIT)


def test_ask_tells_the_owner_and_yes_opens_it(app, base):
    rid = _ask(app)
    assert _usable() is False, "asking is not a yes"
    # The owner is told: a card in their own thread and a bell row.
    from neo.domain import access_requests as ar
    row = ar.get(rid)
    card = base.get_vulcan_draft(row["inbox_task"], row["draft_id"])
    assert card and base.get_task(row["inbox_task"])["owner_email"] == ALEX
    bell = _as(app, ALEX).get("/api/notifications").json()
    assert KIT in json.dumps(bell)

    seen = _as(app, ALEX).get("/api/connections/borrow-requests").json()
    assert [(x["id"], x["requester_email"], x["reason"]) for x in seen["incoming"]] == [
        (rid, KIT, "the weekly report")]
    assert _ask(app, status=200) == rid, "asking twice is one request"

    r = _answer(app, rid)
    assert r.status_code == 200 and r.json()["request"]["status"] == "approved"
    assert _usable() is True
    assert _usable(ROBIN) is False, "one person's yes is theirs alone"
    # The member hears the answer, and the owner sees who may use it.
    assert "gave you access" in json.dumps(_as(app, KIT).get("/api/notifications").json())
    after = _as(app, ALEX).get("/api/connections/borrow-requests").json()
    assert after["incoming"] == []
    assert [(g["slug"], g["borrower_email"]) for g in after["granted"]] == [(APP, KIT)]
    assert _answer(app, rid).status_code == 409


def test_no_stays_closed(app):
    rid = _ask(app)
    assert _answer(app, rid, "deny").status_code == 200
    assert _usable() is False
    assert _answer(app, rid).status_code == 409, "a refused request cannot be approved later"
    assert _usable() is False


@pytest.mark.parametrize("who", [KIT, ROBIN, GUEST])
def test_only_the_owner_answers(app, who):
    rid = _ask(app)
    for what in ("approve", "deny"):
        assert _answer(app, rid, what, who).status_code == 403
        r = _as(app, who).post(f"/api/access-requests/{rid}/decide",
                               json={"decision": what})
        assert r.status_code == 403
    assert _usable() is False


def test_a_task_may_ask_but_never_answer(app, base, monkeypatch):
    now = int(time.time())
    task, _ = base.get_or_create_task(
        thread_ts="t", session_uuid="t", conversation_id=None, local_task_id="t",
        user_message="t", now=now, task_kind="dm_claude", owner_email=KIT)
    mine, _ = base.get_or_create_task(
        thread_ts="o", session_uuid="o", conversation_id=None, local_task_id="o",
        user_message="o", now=now, task_kind="dm_claude", owner_email=ALEX)
    c = TestClient(app, base_url="http://127.0.0.1:8443", client=("127.0.0.1", 51000))

    def h(who, n):
        return {tp.HEADER: tp.mint(n, who), "accept": "application/json"}

    from neo.core import service_send
    monkeypatch.setattr(service_send, "_ask", lambda store, q: None)   # no channel here
    r = c.post(f"/api/connections/{APP}/request-borrow", json={}, headers=h(KIT, task))
    # The owner hears from it, so the person says yes first.
    from neo.domain import access_requests as ar
    assert r.status_code == 202 and r.json()["needs_yes"], r.text
    assert ar.connection_requests(ALEX)[0] == []
    held = r.json()["id"]
    q = service_send.question(base, held, KIT)
    assert ALEX in str(q["show"])
    with c:                         # the yes runs the request inside the running app
        assert c.get("/api/me", headers=h(KIT, task)).status_code == 200
        out = service_send.decide(base, held, q["digest"], by=KIT, yes=True, via="web")
    assert out["status"] == "sent", out
    [row] = ar.connection_requests(ALEX)[0]
    rid = row["id"]
    assert ar.get(rid)["task_number"] == task
    for path, body in ((f"/api/connections/borrow-requests/{rid}/approve", {}),
                       (f"/api/connections/borrow-requests/{rid}/deny", {}),
                       (f"/api/access-requests/{rid}/decide", {"decision": "approve"})):
        assert c.post(path, json=body, headers=h(ALEX, mine)).status_code == 403
    assert ar.get(rid)["status"] == "pending" and _usable() is False
    # Nor by writing the yes itself, or by opening the connection to everyone.
    with pytest.raises(ValueError):
        base.for_owner(ALEX).grant_connection(ALEX, KIT, APP)
    r = c.patch(f"/api/integrations/{APP}/sharing", json={"policy": "org"},
                headers=h(ALEX, mine))
    assert r.status_code == 403


def test_a_yes_can_be_taken_back(app):
    _answer(app, _ask(app))
    assert _usable() is True
    r = _as(app, ROBIN).post(f"/api/connections/{APP}/take-back", json={"email": KIT})
    assert r.status_code == 403 and _usable() is True
    r = _as(app, ALEX).post(f"/api/connections/{APP}/take-back", json={"email": KIT})
    assert r.status_code == 200 and _usable() is False
    _answer(app, _ask(app))
    assert _usable() is True, "they may ask again"


def test_only_me_ends_every_yes_for_good(app):
    _answer(app, _ask(app))
    owner = _as(app, ALEX)
    for policy in ("personal", "approve"):
        assert owner.patch(f"/api/integrations/{APP}/sharing",
                           json={"policy": policy}).status_code == 200
        assert _usable() is False


def test_policy_changed_while_a_request_waits(app):
    rid = _ask(app)
    _as(app, ALEX).patch(f"/api/integrations/{APP}/sharing", json={"policy": "personal"})
    r = _answer(app, rid)
    assert r.status_code == 409 and r.json()["error"] == "not_shared"
    assert _usable() is False


def test_a_yes_ends_with_the_membership(app, base):
    _answer(app, _ask(app))
    base.set_user_role(KIT, "guest")
    assert _usable() is False
    base.remove_user(KIT)
    assert _usable() is False


def test_an_app_answers_to_its_own_owner(app):
    _registered(app)
    assert _usable(ROBIN, OWN) is True, "the owner needs nobody's yes"
    rid = _ask(app, slug=OWN)
    assert _answer(app, rid, who=ALEX).status_code == 403, "not the primary's to give"
    assert _answer(app, rid, who=ROBIN).status_code == 200
    assert _usable(slug=OWN) is True


def test_a_yes_ends_with_its_owner(app, base):
    """The owner left: their yes goes too, and the primary user is asked next."""
    _registered(app)
    _answer(app, _ask(app, slug=OWN), who=ROBIN)
    base.remove_user(ROBIN)
    assert _usable(slug=OWN) is False
    rid = _ask(app, slug=OWN)
    assert _answer(app, rid, who=ALEX).status_code == 200
    assert _usable(slug=OWN) is True


def test_a_new_app_of_the_same_name_starts_closed(app, monkeypatch):
    from neo.domain import org_apps
    _registered(app)
    _answer(app, _ask(app, slug=OWN), who=ROBIN)
    waiting = _ask(app, who=ALEX, slug=OWN, status=409)  # primary already has it
    assert waiting["error"] in ("already_allowed", "already_owner")
    monkeypatch.setattr(org_apps, "record_stamp",
                        lambda slug, conn=None: (ROBIN, int(time.time()) + 60))
    assert _usable(slug=OWN) is False


@pytest.mark.parametrize("who,slug,status,error", [
    (KIT, "no_such_thing", 404, "no_such_resource"),
    (GUEST, APP, 403, "not_org_member"),
    (ALEX, APP, 409, "already_owner"),
    (KIT, "metabase", 409, "not_connected"),
])
def test_what_cannot_be_asked_for(app, who, slug, status, error):
    assert _ask(app, who, slug, status)["error"] == error


def test_a_yes_and_a_no_together_cannot_both_win(app):
    from concurrent.futures import ThreadPoolExecutor
    from neo.domain import access_requests as ar
    base = app.state.t_base
    for _ in range(5):
        rid = _ask(app)

        def go(d):
            try:
                return ar.decide(rid, clicker=ALEX, decision=d, store=base)["status"]
            except ar.AccessRequestError as e:
                return e.code
        with ThreadPoolExecutor(2) as ex:
            got = list(ex.map(go, ("approve", "deny")))
        assert got.count("already_decided") == 1
        assert _usable() is (ar.get(rid)["status"] == "approved")
        base.revoke_connection_grant(ALEX, KIT, APP)


def test_unreadable_answers_are_a_no(app, monkeypatch, tmp_path):
    _answer(app, _ask(app))
    monkeypatch.setattr(conns, "_state_db", lambda: tmp_path / "gone.db")
    assert conns.shared_use_approved(KIT, APP) is False


# ── the page: who gets the control, and a refusal that says why ─────────────

def _access(app, who):
    r = _as(app, who).get("/api/integrations")
    assert r.status_code == 200, r.text
    return r.json()["sharing_access"]


def test_the_control_is_offered_only_to_who_may_change_it(app):
    _registered(app)
    assert _access(app, ALEX)[APP] == {"can_change": True}
    member = _access(app, KIT)[APP]
    assert member == {"can_change": False, "state": "ask", "owner": ALEX}
    assert _access(app, ROBIN)[OWN] == {"can_change": True}, "their own app"
    assert _access(app, ROBIN)[APP]["can_change"] is False
    assert APP not in _access(app, GUEST)


def test_a_member_sees_where_their_request_stands(app):
    rid = _ask(app)
    assert _access(app, KIT)[APP]["state"] == "asked"
    assert _access(app, ROBIN)[APP]["state"] == "ask", "nobody else's request"
    assert _answer(app, rid, "deny").status_code == 200
    assert _access(app, KIT)[APP]["state"] == "declined"
    assert _answer(app, _ask(app)).status_code == 200
    assert _access(app, KIT)[APP]["state"] == "approved"
    boss = _as(app, ALEX)
    for policy, state in (("org", "open"), ("personal", "closed")):
        assert boss.patch(f"/api/integrations/{APP}/sharing",
                          json={"policy": policy}).status_code == 200
        assert _access(app, KIT)[APP]["state"] == state


def test_what_the_page_offers_is_what_the_server_accepts(app):
    _registered(app)
    for who in (ALEX, KIT, ROBIN, GUEST):
        offered = _access(app, who)
        for slug in (APP, OWN):
            r = _as(app, who).patch(f"/api/integrations/{slug}/sharing",
                                    json={"policy": "approve"})
            may = bool(offered.get(slug, {}).get("can_change"))
            assert (r.status_code == 200) is may, (who, slug, r.text)
            if not may:
                assert r.status_code == 403
                assert "owner" in r.json()["detail"]


# --- found by the review ------------------------------------------------------

def test_a_fault_while_checking_never_hands_over_the_shared_file(app, monkeypatch):
    shared = app.state.t_creds / "clickup_token.json"

    def locked(*a):
        raise sqlite3.OperationalError("database is locked")
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "_owner_of", locked)
    with pytest.raises(conns.CredentialDenied):
        conns.resolve_token_file(APP, user=KIT, default=shared)
    # The person it belongs to, and the org's own jobs, are not locked out.
    assert conns.resolve_token_file(APP, user=ALEX, default=shared) == shared
    assert conns.resolve_token_file(APP, default=shared) == shared


@pytest.mark.parametrize("policy", ["approve", "personal"])
def test_an_older_shared_file_follows_the_same_rule(app, base, policy):
    """A wrapper may know a file name the resolver does not."""
    old = app.state.t_creds / "notion_token.json"
    old.write_text('{"api_key": "invented"}')
    base.set_connection_sharing("notion", policy, set_by=ALEX)
    for who in (KIT, GUEST):
        with pytest.raises(conns.CredentialDenied):
            conns.resolve_token_file("notion", user=who, default=old)
    assert conns.resolve_token_file("notion", user=ALEX, default=old) == old
    base.set_connection_sharing("notion", "org", set_by=ALEX)
    assert conns.resolve_token_file("notion", user=KIT, default=old) == old


def test_the_contact_card_waits_for_the_yes_too(app, monkeypatch):
    from neo.domain import clickup
    from neo.domain.app_plugins.hubspot import contacts as crm
    from neo.web.routes import contacts
    monkeypatch.setattr(contacts, "CREDS", app.state.t_creds)
    contacts._CACHE.clear()
    (app.state.t_creds / "clickup_enabled.flag").write_text("1")
    (app.state.t_creds / "hubspot.json").write_text('{"access_token": "invented"}')
    used = []
    monkeypatch.setattr(crm, "_api", lambda *a, **k: used.append("hubspot") or {
        "results": [{"id": "1", "properties": {"email": "x@example.com"}}]})
    monkeypatch.setattr(clickup, "find_member", lambda *a, **k: used.append("clickup") or [])

    def look(who):
        return [_as(app, who).get("/api/contacts/lookup", params={
            "source": s, "email": "x@example.com", "name": ""}).json()["status"]
            for s in ("hubspot", "clickup")]
    assert look(KIT) == look(GUEST) == ["disconnected", "disconnected"]
    assert used == []
    assert look(ALEX)[0] == "found" and "clickup" in used


def test_a_half_done_yes_leaves_nothing_open(app, base):
    from neo.domain import access_requests as ar
    second = app.state.t_creds / "notion_oauth_token.json"
    second.write_text('{"access_token": "invented"}')
    tn, _ = base.get_or_create_task(
        thread_ts="half-1", session_uuid="s-half", conversation_id="c-half",
        local_task_id="half", user_message="hi", now=int(time.time()),
        task_kind="dm_claude", owner_email=KIT)
    row = ar.create(base, requester=KIT, task_number=tn, reason="both", items=[
        {"resource": "connection", "id": APP}, {"resource": "connection", "id": "notion"}])
    second.unlink()                     # disconnected before the answer
    r = _as(app, ALEX).post(f"/api/access-requests/{row['id']}/decide",
                            json={"decision": "approve"})
    assert r.status_code == 409 and ar.get(row["id"])["status"] == "pending"
    assert not _usable()


def test_take_back_finds_the_person_or_says_it_did_not(app, base):
    _answer(app, _ask(app))
    base.add_alias("kit.other@example.com", KIT, source="self-link")
    c = _as(app, ALEX)
    r = c.post(f"/api/connections/{APP}/take-back", json={"email": "nobody@example.com"})
    assert r.status_code == 404 and _usable()
    r = c.post(f"/api/connections/{APP}/take-back", json={"email": "kit.other@example.com"})
    assert r.status_code == 200 and not _usable()


def test_the_page_does_not_name_apps_the_viewer_cannot_see(app, base):
    base.set_connection_sharing("hidden_deal", "personal", set_by=ALEX)
    base.set_connection_runtime("hidden_deal", "server", set_by=ALEX)
    assert "hidden_deal" not in _as(app, KIT).get("/api/integrations").text
