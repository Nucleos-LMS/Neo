"""Vault entry sharing — people and org groups.

"share the vault passwords with Quinn ... share it with the whole DevOps
team ... as a Neo group." Pinned as HTTP contracts:

* the owner shares with a member -> the member LISTS it (shared: true,
  shared_by owner) and reveals it in their own browser;
* a turn token still can't reveal plaintext, even of a shared entry;
* a member it was NOT shared with 404s on every verb;
* a group share grants its members live, and leaving the group revokes;
* a viewer can't edit, delete, add a site, or (re)share;
* guests: can't be shared to, and never see a shared entry even if a row
  names them (they become a guest after the share).

Paths are relative to this file: the promotion gate runs the suite in a
detached worktree.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")
pytest.importorskip("cryptography")

from fastapi.testclient import TestClient  # noqa: E402

from neo.core import turn_principal as tp  # noqa: E402

OWNER = "alex@example.com"     # super admin + primary
SRI = "jordan@example.com"        # member it gets shared with
DEV = "dev@example.com"        # member, reached only via the group
NOBODY = "pat@example.com"     # member it is never shared with
GUEST = "gus@example.com"      # guest
STRANGER = "who@example.com"   # no users row at all
LOOP = ("127.0.0.1", 51000)
JSON = {"accept": "application/json"}
SECRET = "synthetic-Shared-Pw-0xBEEF"


class _FakeOAuthClient:
    def __init__(self, email):
        self.email = email

    async def authorize_access_token(self, request):
        return {"userinfo": {"email": self.email, "name": "T"}}


class _FakeOAuth:
    def __init__(self, email):
        self.email = email

    def create_client(self, name):
        return _FakeOAuthClient(self.email)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "vault-share.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS",
                       ",".join([OWNER, SRI, DEV, NOBODY, GUEST]))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", OWNER)
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    monkeypatch.delenv("NEO_TURN_API_AUTH", raising=False)
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    from cryptography.fernet import Fernet
    (creds / "vault_master.key").write_bytes(Fernet.generate_key())
    (creds / "vault_enabled.flag").write_text("")
    from neo.web import turn_auth
    turn_auth._AUDITED.clear()
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    st = a.state.store
    base = getattr(st, "_base", None) or st
    for email, role in ((OWNER, "super_admin"), (SRI, "member"), (DEV, "member"),
                        (NOBODY, "member"), (GUEST, "guest")):
        base.add_invited_user(email, role=role)
        base.set_user_role(email, role)
    tasks = {}
    for who in (OWNER, SRI):
        tn, _ = base.get_or_create_task(
            thread_ts=f"web-{who}", session_uuid=f"u-{who}", conversation_id=None,
            local_task_id=f"web-{who}", user_message="vault", now=1000,
            task_kind="dm_claude", owner_email=who)
        tasks[who] = tn
    from neo.core import vault
    eid = vault.add_entry("AWS root", "login", url="https://aws.example",
                          username="ops", password=SECRET,
                          totp_secret="JBSWY3DPEHPK3PXP", owner=OWNER)["id"]
    a.state._t = {"tasks": tasks, "eid": eid}
    return a


def _browser(app, email):
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth(email)
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return c


def _turn(app, email):
    c = TestClient(app, base_url="http://127.0.0.1:8443", client=LOOP)
    hdr = {**JSON, tp.HEADER: tp.mint(app.state._t["tasks"][email], email)}
    return c, hdr


def _share(c, eid, **body):
    return c.post(f"/api/vault/{eid}/share", headers=JSON, json=body)


def _listed(c, hdr=JSON):
    r = c.get("/api/vault", headers=hdr)
    assert r.status_code == 200, r.text
    return {e["id"]: e for e in r.json()["entries"]}


def _group(name, *members):
    from neo.core import org_groups
    g = org_groups.create_group(name, actor=OWNER)
    for m in members:
        org_groups.add_member(g["id"], m, actor=OWNER)
    return g["id"]


def test_owner_shares_with_member_who_lists_and_reveals(app):
    eid = app.state._t["eid"]
    owner = _browser(app, OWNER)
    r = _share(owner, eid, email=SRI)
    assert r.status_code == 200, r.text
    assert [p["email"] for p in r.json()["people"]] == [SRI]

    sri = _browser(app, SRI)
    rows = _listed(sri)
    assert eid in rows
    assert rows[eid]["shared"] is True and rows[eid]["shared_by"] == OWNER
    assert SECRET not in str(rows)
    rv = sri.post(f"/api/vault/{eid}/reveal", headers=JSON)
    assert rv.status_code == 200, rv.text
    assert rv.json()["entry"]["password"] == SECRET
    otp = sri.get(f"/api/vault/{eid}/otp", headers=JSON)
    assert otp.status_code == 200 and len(otp.json()["code"]) == 6

    # The owner's own list is unchanged and not marked shared.
    assert not _listed(owner)[eid].get("shared")

    # Unshare revokes.
    d = owner.request("DELETE", f"/api/vault/{eid}/share", headers=JSON,
                      json={"email": SRI})
    assert d.status_code == 200 and d.json()["removed"] is True
    assert eid not in _listed(sri)
    assert sri.post(f"/api/vault/{eid}/reveal", headers=JSON).status_code == 404


def test_turn_token_still_cannot_reveal_a_shared_entry(app, monkeypatch):
    eid = app.state._t["eid"]
    assert _share(_browser(app, OWNER), eid, email=SRI).status_code == 200
    c, hdr = _turn(app, SRI)
    assert eid in _listed(c, hdr)          # redacted list is fine
    r = c.post(f"/api/vault/{eid}/reveal", headers=hdr)
    assert r.status_code == 403 and r.json()["error"] == "human_tap_only"
    assert SECRET not in r.text
    with monkeypatch.context() as m:        # and the route says so itself, were it ever off that list
        from neo.web import turn_auth, turn_routes
        m.setattr(turn_auth, "HUMAN_TAP_ROUTES", ())
        m.setattr(turn_routes, "rule", lambda *a: "free")
        m.setattr(turn_routes, "judge", lambda *a: "free")
        m.setattr(turn_routes, "depends", lambda *a: False)
        r = c.post(f"/api/vault/{eid}/reveal", headers=hdr)
    assert r.status_code == 403 and r.json()["error"] == "human_only", r.text
    assert SECRET not in r.text


def test_turn_token_as_owner_may_not_share(app):
    # Sharing widens who gets a secret, so it is
    # the owner's own tap. A turn token is refused and nothing is shared;
    # it may still READ the share list.
    eid = app.state._t["eid"]
    c, hdr = _turn(app, OWNER)
    r = c.post(f"/api/vault/{eid}/share", headers=hdr, json={"email": SRI})
    assert r.status_code == 403, r.text
    assert SECRET not in r.text
    assert c.get(f"/api/vault/{eid}/shares", headers=hdr).json()["people"] == []
    assert _share(_browser(app, OWNER), eid, email=SRI).status_code == 200


def test_member_not_shared_with_404s_everywhere(app):
    eid = app.state._t["eid"]
    assert _share(_browser(app, OWNER), eid, email=SRI).status_code == 200
    pat = _browser(app, NOBODY)
    assert eid not in _listed(pat)
    assert pat.post(f"/api/vault/{eid}/reveal", headers=JSON).status_code == 404
    assert pat.get(f"/api/vault/{eid}/otp", headers=JSON).status_code == 404
    assert pat.get(f"/api/vault/{eid}/shares", headers=JSON).status_code == 404


def test_group_share_grants_and_leaving_revokes(app):
    eid = app.state._t["eid"]
    gid = _group("DevOps", DEV)
    owner = _browser(app, OWNER)
    r = _share(owner, eid, group_id=gid)
    assert r.status_code == 200, r.text
    assert r.json()["groups"][0]["name"] == "DevOps"

    dev = _browser(app, DEV)
    assert _listed(dev)[eid]["shared"] is True
    assert dev.post(f"/api/vault/{eid}/reveal", headers=JSON).status_code == 200

    from neo.core import org_groups
    org_groups.remove_member(gid, DEV, actor=OWNER)
    assert eid not in _listed(dev)
    assert dev.post(f"/api/vault/{eid}/reveal", headers=JSON).status_code == 404

    # Rejoin, then delete the group: its share rows die with it.
    org_groups.add_member(gid, DEV, actor=OWNER)
    assert eid in _listed(dev)
    org_groups.delete_group(gid, actor=OWNER)
    assert eid not in _listed(dev)
    assert owner.get(f"/api/vault/{eid}/shares", headers=JSON).json()["groups"] == []


def test_viewer_cannot_write_or_reshare(app):
    eid = app.state._t["eid"]
    assert _share(_browser(app, OWNER), eid, email=SRI).status_code == 200
    sri = _browser(app, SRI)
    assert sri.patch(f"/api/vault/{eid}", headers=JSON,
                     json={"label": "mine now", "password": "x"}).status_code == 404
    assert sri.delete(f"/api/vault/{eid}", headers=JSON).status_code == 404
    assert sri.post(f"/api/vault/{eid}/sites", headers=JSON,
                    json={"url": "https://evil.example"}).status_code == 404
    assert _share(sri, eid, email=NOBODY).status_code == 404
    assert sri.request("DELETE", f"/api/vault/{eid}/share", headers=JSON,
                       json={"email": SRI}).status_code == 404
    assert sri.get(f"/api/vault/{eid}/shares", headers=JSON).status_code == 404
    # Untouched for the owner.
    owner = _browser(app, OWNER)
    row = _listed(owner)[eid]
    assert row["label"] == "AWS root"
    assert owner.post(f"/api/vault/{eid}/reveal", headers=JSON).json()["entry"]["password"] == SECRET


def test_guests_and_strangers_refused(app):
    eid = app.state._t["eid"]
    owner = _browser(app, OWNER)
    r = _share(owner, eid, email=GUEST)
    assert r.status_code == 400 and "guest" in r.json()["error"]
    r = _share(owner, eid, email=STRANGER)
    assert r.status_code == 400 and "member" in r.json()["error"]
    assert owner.get(f"/api/vault/{eid}/shares", headers=JSON).json()["people"] == []
    # Bad bodies.
    assert _share(owner, eid).status_code == 400
    assert _share(owner, eid, email=SRI, group_id=1).status_code == 400
    assert _share(owner, eid, group_id=999).status_code == 400

    # A member shared with, later demoted to guest, sees nothing.
    assert _share(owner, eid, email=SRI).status_code == 200
    st = app.state.store
    (getattr(st, "_base", None) or st).set_user_role(SRI, "guest")
    from neo.core import vault, vault_shares
    assert vault_shares.can_view(vault.get_entry_safe(eid), SRI) is False
    gus = _browser(app, GUEST)
    assert gus.get("/api/vault", headers=JSON).status_code == 403


def test_deleting_entry_drops_its_shares(app):
    eid = app.state._t["eid"]
    owner = _browser(app, OWNER)
    assert _share(owner, eid, email=SRI).status_code == 200
    assert owner.delete(f"/api/vault/{eid}", headers=JSON).status_code == 200
    from neo.core import vault_shares
    assert vault_shares.shares_of(eid) == {"people": [], "groups": []}


def test_pane_fill_gate_accepts_a_shared_entry(app):
    """vault_signin/vault_fill go through _visible_entry: a shared login
    resolves for the viewer, a non-shared one stays no_entry."""
    from neo.web.routes import vault as vr
    from neo.core import vault
    eid = app.state._t["eid"]
    assert vr._visible_entry(vault, eid, SRI) is None
    assert _share(_browser(app, OWNER), eid, email=SRI).status_code == 200
    assert vr._visible_entry(vault, eid, SRI)["shared"] is True
    assert vr._own_entry(vault, eid, SRI) is None      # writes stay owner-only
    assert vr._visible_entry(vault, eid, NOBODY) is None
