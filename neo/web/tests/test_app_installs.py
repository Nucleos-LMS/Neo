"""External installs: an outside Workspace admin installs a Neo app read-only.

Pinned here, each one a guard that was mutation-tested:
* only read-only scopes can ever be declared;
* the consent callback only accepts a flow THIS browser started (state + nonce);
* a personal Gmail account or a non-admin cannot install;
* setup is bound to the installer's own install, and every POST carries csrf;
* a chosen OU must exist in the installer's own tenant;
* the refresh token lives in a 0640 credential file, never in app data;
* uninstall revokes at Google, deletes the token and purges config.
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import stat
import sys
import time
import urllib.parse
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from starlette.testclient import TestClient  # noqa: E402

from neo.web.app import create_app  # noqa: E402

OWNER = "owner@example.com"
HOST = "echo.test"
SLUG = "ou_watch"
RO = [
    "https://www.googleapis.com/auth/admin.directory.orgunit.readonly",
    "https://www.googleapis.com/auth/admin.directory.device.chromeos.readonly",
    "https://www.googleapis.com/auth/chrome.management.policy.readonly",
]
INSTALL = {
    "enabled": True, "provider": "google_workspace", "title": "OU Watch",
    "description": "Read-only review of Chrome OU policy.", "scopes": RO,
    "config_fields": [
        {"key": "orgunits", "type": "orgunits", "label": "OUs to monitor", "required": True},
        {"key": "recipients", "type": "emails", "label": "Daily report to"},
    ],
    "data_use": "Policy snapshots for the OUs you pick.",
    "support_email": "support@example.com",
    "operator": "Example Ops LLC",
}
SPEC = {"slug": SLUG, "display_name": "OU Watch", "kind": "app",
        "identity_mode": "org", "category": "IT", "install": INSTALL}
TENANT_OUS = ["/Sites", "/Sites/A", "/Sites/A/Kiosk", "/Sites/B"]


def _seed_user(org_apps, email, role):
    conn = sqlite3.connect(org_apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT NOT NULL"
        " UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL DEFAULT 'member',"
        " is_primary INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL,"
        " last_seen_at INTEGER)")
    conn.execute("INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
                 " VALUES (?, ?, ?, 0, ?)", (uuid.uuid4().hex, email, role, int(time.time())))
    conn.commit()
    conn.close()


class FakeGoogle:
    def __init__(self, inst):
        self.inst = inst
        self.calls = []
        self.userinfo = {"email": "admin@client.example", "email_verified": True,
                         "hd": "client.example"}
        self.granted = " ".join(["openid", "https://www.googleapis.com/auth/userinfo.email"] + RO)
        self.ou_status = 200
        self.refresh_error = None

    def __call__(self, method, url, *, data=None, token=None, timeout=20):
        g = self.inst.GOOGLE
        self.calls.append((method, url, dict(data or {}), token))
        if url == g["token_uri"]:
            if data["grant_type"] == "authorization_code":
                if data["code"] != "good-code":
                    raise self.inst.GoogleError(400, {"error": "invalid_grant"})
                return {"access_token": "at-1", "refresh_token": "rt-SECRET",
                        "scope": self.granted}
            if self.refresh_error:
                raise self.inst.GoogleError(400, {"error": self.refresh_error})
            return {"access_token": "at-2"}
        if url == g["userinfo_uri"]:
            return dict(self.userinfo)
        if url == g["ou_list_uri"]:
            if self.ou_status != 200:
                raise self.inst.GoogleError(self.ou_status, {"error": {"code": 403}})
            return {"organizationUnits": [{"orgUnitPath": p} for p in TENANT_OUS]}
        if url == g["revoke_uri"]:
            return {}
        raise AssertionError(f"unexpected call {method} {url}")


@pytest.fixture()
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("VULCAN_PUBLIC_URL", f"https://{HOST}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-installs")
    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.domain import app_ui
    importlib.reload(app_ui)
    from neo.domain import app_installs as inst
    importlib.reload(inst)
    import neo.web.routes.app_installs as routes
    importlib.reload(routes)
    _seed_user(org_apps, OWNER, "super_admin")
    org_apps.add_app(json.loads(json.dumps(SPEC)), created_by=OWNER)
    fake = FakeGoogle(inst)
    monkeypatch.setattr(inst, "_http", fake)
    client = TestClient(create_app(), base_url=f"https://{HOST}")

    def place_client():
        (creds / f"app_install_client__{SLUG}.json").write_text(json.dumps(
            {"web": {"client_id": "cid.apps.googleusercontent.com", "client_secret": "csec"}}))

    place_client()
    return type("Env", (), {"client": client, "inst": inst, "fake": fake,
                            "creds": creds, "apps": org_apps, "ui": app_ui,
                            "place_client": staticmethod(place_client)})


def _start(env):
    r = env.client.get(f"/install/{SLUG}/start", follow_redirects=False)
    assert r.status_code == 303
    q = urllib.parse.parse_qs(urllib.parse.urlparse(r.headers["location"]).query)
    return q


def _install(env):
    q = _start(env)
    r = env.client.get(f"/install/{SLUG}/callback",
                       params={"code": "good-code", "state": q["state"][0]},
                       follow_redirects=False)
    assert r.status_code == 303, r.text
    assert r.headers["location"] == f"/install/{SLUG}/setup"
    return env.inst.list_installs(SLUG)[0]


def _csrf(html_text):
    import re
    return re.search(r'name="csrf" value="([^"]+)"', html_text).group(1)


# --- the record ---------------------------------------------------------------


def test_only_read_only_scopes_can_be_declared(env):
    v = env.inst.validate_install
    assert v(INSTALL, "app") == []
    bad = dict(INSTALL, scopes=RO + ["https://www.googleapis.com/auth/chrome.management.policy"])
    assert any("not read-only" in e for e in v(bad, "app"))
    bad = dict(INSTALL, scopes=RO + ["https://www.googleapis.com/auth/admin.directory.orgunit"])
    assert any("not read-only" in e for e in v(bad, "app"))
    # a look-alike host is not a Google scope
    bad = dict(INSTALL, scopes=RO + ["https://evil.example/auth/x.readonly"])
    assert any("not read-only" in e for e in v(bad, "app"))
    with pytest.raises(ValueError):
        env.apps.update_app(SLUG, {"install": bad}, actor=OWNER)


def test_the_admin_proof_scope_is_required_and_kind_must_be_app(env):
    v = env.inst.validate_install
    assert any("must include" in e for e in v(dict(INSTALL, scopes=RO[1:]), "app"))
    assert any("kind=app" in e for e in v(INSTALL, "api_key"))
    assert any("unknown keys" in e for e in v(dict(INSTALL, oauth_client="x.json"), "app"))


def test_the_client_file_is_the_go_live_switch(env):
    (env.creds / f"app_install_client__{SLUG}.json").unlink()
    assert env.client.get(f"/install/{SLUG}").status_code == 404
    assert env.client.get(f"/install/{SLUG}/start", follow_redirects=False).status_code == 404
    # privacy/terms stay up: Google verification reads them before go-live
    assert env.client.get(f"/install/{SLUG}/privacy").status_code == 200
    env.place_client()
    r = env.client.get(f"/install/{SLUG}")
    assert r.status_code == 200 and "read-only" in r.text


def test_the_publisher_named_on_privacy_and_terms_comes_from_the_record(env):
    for page in ("privacy", "terms"):
        assert "Operated by Example Ops LLC" in env.client.get(f"/install/{SLUG}/{page}").text
    assert "servers operated by Example Ops LLC" in env.client.get(f"/install/{SLUG}/privacy").text
    assert any("operator" in e for e in env.inst.validate_install(dict(INSTALL, operator=5), "app"))


def test_a_disabled_or_unknown_app_has_no_install_page(env):
    assert env.client.get("/install/nope").status_code == 404
    env.apps.update_app(SLUG, {"install": dict(INSTALL, enabled=False)}, actor=OWNER)
    assert env.client.get(f"/install/{SLUG}").status_code == 404


def test_start_asks_google_for_offline_read_only_consent(env):
    q = _start(env)
    assert q["client_id"] == ["cid.apps.googleusercontent.com"]
    assert q["redirect_uri"] == [f"https://{HOST}/install/{SLUG}/callback"]
    assert q["access_type"] == ["offline"]
    assert set(RO) <= set(q["scope"][0].split())
    assert all(env.inst.is_readonly_scope(s) for s in q["scope"][0].split())


# --- consent callback ------------------------------------------------------------


def test_full_install_then_setup_then_mirror(env):
    rec = _install(env)
    assert rec["domain"] == "client.example" and rec["admin_email"] == "admin@client.example"
    assert rec["status"] == "active" and rec["mode"] == "oauth"
    path = env.creds / f"app_install__{SLUG}__{rec['id']}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert json.loads(path.read_text())["refresh_token"] == "rt-SECRET"

    r = env.client.get(f"/install/{SLUG}/setup")
    assert r.status_code == 200
    for p in TENANT_OUS:
        assert f'value="{p}"' in r.text
    r = env.client.post(f"/install/{SLUG}/setup", data={
        "csrf": _csrf(r.text), "orgunits": ["/Sites/A", "/Sites/B"],
        "recipients": "it@client.example\nCISO@client.example, it@client.example"})
    assert r.status_code == 200 and "Saved" in r.text
    got = env.inst.get_install(SLUG, rec["id"])["config"]
    assert got == {"orgunits": ["/Sites/A", "/Sites/B"],
                   "recipients": ["it@client.example", "ciso@client.example"]}

    mirror = env.ui.data_get(SLUG, "installs", scope="shared", viewer=OWNER)
    assert "rt-SECRET" not in mirror and "refresh" not in mirror
    assert json.loads(mirror)[0]["config"]["orgunits"] == ["/Sites/A", "/Sites/B"]
    # nothing secret in the DB either
    conn = sqlite3.connect(env.apps._db_path())
    dump = "\n".join(conn.iterdump())
    conn.close()
    assert "rt-SECRET" not in dump

    cred = env.inst.credentials_for(SLUG, rec["id"])
    assert cred["refresh_token"] == "rt-SECRET" and cred["client_id"].startswith("cid")
    assert env.inst.access_token(SLUG, rec["id"]) == "at-2"


def test_callback_refuses_a_forged_or_foreign_state(env):
    _start(env)
    r = env.client.get(f"/install/{SLUG}/callback",
                       params={"code": "good-code", "state": "forged"})
    assert r.status_code == 400
    assert env.inst.list_installs(SLUG) == []


def test_callback_refuses_a_flow_this_browser_did_not_start(env):
    q = _start(env)
    env.client.cookies.clear()           # the victim's browser has no nonce
    r = env.client.get(f"/install/{SLUG}/callback",
                       params={"code": "good-code", "state": q["state"][0]})
    assert r.status_code == 400
    assert env.inst.list_installs(SLUG) == []


def test_a_personal_gmail_account_cannot_install(env):
    env.fake.userinfo = {"email": "someone@gmail.com", "email_verified": True}
    q = _start(env)
    r = env.client.get(f"/install/{SLUG}/callback",
                       params={"code": "good-code", "state": q["state"][0]})
    assert r.status_code == 403
    assert env.inst.list_installs(SLUG) == []


def test_an_email_outside_the_hosted_domain_is_refused(env):
    env.fake.userinfo = {"email": "mailbox1018@mail.example", "email_verified": True, "hd": "client.example"}
    q = _start(env)
    r = env.client.get(f"/install/{SLUG}/callback",
                       params={"code": "good-code", "state": q["state"][0]})
    assert r.status_code == 403


def test_a_non_admin_cannot_install(env):
    env.fake.ou_status = 403
    q = _start(env)
    r = env.client.get(f"/install/{SLUG}/callback",
                       params={"code": "good-code", "state": q["state"][0]})
    assert r.status_code == 403 and "administrator" in r.text
    assert env.inst.list_installs(SLUG) == []


def test_an_unticked_permission_is_refused(env):
    env.fake.granted = " ".join(["openid"] + RO[:1])
    q = _start(env)
    r = env.client.get(f"/install/{SLUG}/callback",
                       params={"code": "good-code", "state": q["state"][0]})
    assert r.status_code == 400 and "not granted" in r.text
    assert env.inst.list_installs(SLUG) == []


# --- setup -------------------------------------------------------------------------


def test_setup_without_a_session_is_refused(env):
    _install(env)
    env.client.cookies.clear()
    assert env.client.get(f"/install/{SLUG}/setup").status_code == 401
    r = env.client.post(f"/install/{SLUG}/setup", data={"orgunits": "/Sites/A"})
    assert r.status_code == 401


def test_a_session_cookie_is_bound_to_one_app(env):
    _install(env)
    sess = env.client.cookies.get("neo_install")
    spec2 = json.loads(json.dumps(SPEC))
    spec2["slug"] = "ou_watch_two"
    env.apps.add_app(spec2, created_by=OWNER)
    (env.creds / "app_install_client__ou_watch_two.json").write_text(
        json.dumps({"client_id": "c2", "client_secret": "s2"}))
    env.client.cookies.clear()
    env.client.cookies.set("neo_install", sess, domain=HOST, path="/install/ou_watch_two")
    assert env.client.get("/install/ou_watch_two/setup").status_code == 401


def test_setup_post_needs_csrf(env):
    _install(env)
    r = env.client.post(f"/install/{SLUG}/setup", data={"orgunits": ["/Sites/A"]})
    assert r.status_code == 403
    assert env.inst.list_installs(SLUG)[0]["config"] == {}


def test_an_ou_outside_the_tenant_is_refused(env):
    rec = _install(env)
    page = env.client.get(f"/install/{SLUG}/setup").text
    r = env.client.post(f"/install/{SLUG}/setup", data={
        "csrf": _csrf(page), "orgunits": ["/Sites/A", "/Sites/Elsewhere"]})
    assert r.status_code == 400 and "not an org unit" in r.text
    assert env.inst.get_install(SLUG, rec["id"])["config"] == {}


def test_required_ous_and_bad_emails_are_refused(env):
    page = (_install(env), env.client.get(f"/install/{SLUG}/setup").text)[1]
    r = env.client.post(f"/install/{SLUG}/setup", data={"csrf": _csrf(page)})
    assert r.status_code == 400 and "required" in r.text
    r = env.client.post(f"/install/{SLUG}/setup", data={
        "csrf": _csrf(page), "orgunits": ["/Sites/A"], "recipients": "not-an-email"})
    assert r.status_code == 400 and "not an email" in r.text


def test_reinstall_by_the_same_domain_updates_the_one_row(env):
    a = _install(env)
    b = _install(env)
    assert a["id"] == b["id"] and len(env.inst.list_installs(SLUG)) == 1


# --- uninstall + lost access --------------------------------------------------------


def test_uninstall_revokes_deletes_and_purges(env):
    rec = _install(env)
    page = env.client.get(f"/install/{SLUG}/setup").text
    env.client.post(f"/install/{SLUG}/setup", data={
        "csrf": _csrf(page), "orgunits": ["/Sites/A"], "recipients": "it@client.example"})
    r = env.client.post(f"/install/{SLUG}/uninstall", data={"csrf": _csrf(page)})
    assert r.status_code == 200 and "Uninstalled" in r.text
    assert any(c[1] == env.inst.GOOGLE["revoke_uri"] and c[2]["token"] == "rt-SECRET"
               for c in env.fake.calls)
    assert not (env.creds / f"app_install__{SLUG}__{rec['id']}.json").exists()
    row = env.inst.list_installs(SLUG, include_uninstalled=True)[0]
    assert row["status"] == "uninstalled" and row["config"] == {}
    assert env.inst.credentials_for(SLUG, rec["id"]) is None
    assert json.loads(env.ui.data_get(SLUG, "installs", scope="shared", viewer=OWNER)) == []
    # the session is dead too
    assert env.client.get(f"/install/{SLUG}/setup").status_code == 401


def test_a_replayed_session_after_uninstall_is_refused(env):
    _install(env)
    sess = env.client.cookies.get("neo_install")
    page = env.client.get(f"/install/{SLUG}/setup").text
    env.client.post(f"/install/{SLUG}/uninstall", data={"csrf": _csrf(page)})
    env.client.cookies.set("neo_install", sess, domain=HOST, path=f"/install/{SLUG}")
    assert env.client.get(f"/install/{SLUG}/setup").status_code == 401
    r = env.client.post(f"/install/{SLUG}/setup", data={
        "csrf": _csrf(page), "orgunits": ["/Sites/A"]})
    assert r.status_code == 401


def test_uninstall_needs_csrf(env):
    _install(env)
    r = env.client.post(f"/install/{SLUG}/uninstall", data={})
    assert r.status_code == 403
    assert env.inst.list_installs(SLUG)[0]["status"] == "active"


def test_a_revoked_grant_marks_the_install_access_lost(env):
    rec = _install(env)
    env.fake.refresh_error = "invalid_grant"
    with pytest.raises(env.inst.GoogleError):
        env.inst.access_token(SLUG, rec["id"])
    assert env.inst.get_install(SLUG, rec["id"])["status"] == "access_lost"


# --- operator-registered (DWD) tenants -----------------------------------------------


def test_service_account_tenants_take_a_flat_file_and_read_only_scopes(env):
    (env.creds / "tenant_sa.json").write_text("{}")
    with pytest.raises(ValueError):
        env.inst.register_service_account(SLUG, domain="ours.org", subject="mailbox1019@mail.example",
                                          key_file="../tenant_sa.json", scopes=RO)
    with pytest.raises(ValueError):
        env.inst.register_service_account(
            SLUG, domain="ours.org", subject="mailbox1019@mail.example", key_file="tenant_sa.json",
            scopes=["https://www.googleapis.com/auth/chrome.management.policy"])
    iid = env.inst.register_service_account(
        SLUG, domain="ours.org", subject="mailbox1019@mail.example", key_file="tenant_sa.json",
        scopes=RO, config={"orgunits": ["/Sites"], "recipients": "mailbox1019@mail.example"})
    cred = env.inst.credentials_for(SLUG, iid)
    assert cred["mode"] == "dwd" and cred["key_path"].endswith("/tenant_sa.json")
    assert env.inst.get_install(SLUG, iid)["config"]["recipients"] == ["mailbox1019@mail.example"]
