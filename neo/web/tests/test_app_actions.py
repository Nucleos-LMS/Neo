"""App ACTIONS — an app's UI changes something AS THE VIEWER.

What is pinned here, in order of how badly it would hurt to lose:

1. The lab scope ceiling: a write may only touch
   /Sites/team-a and its children and the two test devices. It is
   refused SERVER-SIDE, before any Google call, for EVERYONE — a super admin
   included — and nothing (a scope row, a new slug, a traversal, a prefix
   look-alike, a canonical-path trick) widens it.
2. Only the viewer's OWN credential runs an action. No credential, or only
   an org-shared one, answers 409 needs_connect with a connect URL.
3. dry_run defaults to true; every POST is an audit row.
4. A sandboxed script entry is refused on a scoped connection (it would hold
   the raw credential, which no server-side guard can constrain).
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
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

SUPER = "boss@example.com"
MEMBER = "drew@example.com"
NOBODY = "mallory@example.com"
PRIMARY = "primary-nobody@example.com"

HOST_TPL = "{slug}.apps.echo.test"
ECHO_HOST = "echo.test"
APP = "ou_tool"
APP_HOST = "ou-tool.apps.echo.test"
LAB_ADMIN = "lab_gadmin"          # ceilinged by slug
PLAIN = "acme_gadmin"             # no ceiling by slug
LAB_CEILING = {
    "ou_roots": ["/Sites/team-a"],
    "device_serials": ["EXAMPLE0001", "EXAMPLE0002"],
    "device_origins": {"EXAMPLE0001": "/Staff/Lobby/Front  Desk",
                       "EXAMPLE0002": "/Sites/team-c/Kiosk"},
}

ACTIONS = {
    "set_policy": {"label": "Set policy", "connection": LAB_ADMIN,
                   "executor": "google_admin", "op": "policies.set"},
    "inherit": {"connection": LAB_ADMIN, "executor": "google_admin",
                "op": "policies.inherit"},
    "create_ou": {"connection": LAB_ADMIN, "executor": "google_admin",
                  "op": "orgunits.create"},
    "move_device": {"connection": LAB_ADMIN, "executor": "google_admin",
                    "op": "devices.move"},
    "list_ous": {"connection": LAB_ADMIN, "executor": "google_admin",
                 "op": "orgunits.list"},
    "plain_set": {"connection": PLAIN, "executor": "google_admin",
                  "op": "policies.set"},
    "scoped_script": {"connection": LAB_ADMIN, "entry": "do_it"},
    "plain_script": {"connection": PLAIN, "entry": "do_it"},
    "admin_only": {"connection": LAB_ADMIN, "executor": "google_admin",
                   "op": "orgunits.list", "who": "managers"},
}

POLICY = [{"schema": "chrome.devices.kiosk.AcPowerSettings",
           "value": {"acIdleAction": "SLEEP"}}]

# The fake Google admin directory.
OUS = {
    "/Sites": "s0", "/Sites/STAGING-2": "s1", "/Sites/team-b": "s2",
    "/Sites/team-a": "n0", "/Sites/team-a/Kiosk": "n1",
    "/Sites/team-a-evil": "e0",
    "/Staff/Lobby/Front  Desk": "o1",
    "/Sites/team-c/Kiosk": "o2",
}
DEVICES = {"EXAMPLE0001": "/Staff/Lobby/Front  Desk",
           "EXAMPLE0002": "/Sites/team-c/Kiosk",
           "PRODDEVICE1": "/Sites/STAGING-2"}


class _Resp:
    def __init__(self, status, data):
        self.status_code = status
        self._d = data
        self.content = json.dumps(data).encode() if data is not None else b""

    def json(self):
        return self._d


class FakeGoogle:
    """Records every request; answers like the Directory / Chrome Policy APIs."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None, dict | None]] = []
        self.sessions = 0
        self.canon_override: dict[str, str] = {}

    def factory(self, cred):
        self.sessions += 1
        self.cred = cred
        return self

    def request(self, method, url, params=None, json=None, timeout=None):  # noqa: A002
        self.calls.append((method, url, params, json))
        from urllib.parse import unquote
        if method == "GET" and "/orgunits/" in url:
            path = "/" + unquote(url.split("/orgunits/", 1)[1])
            hit = next((p for p in OUS if p.lower() == path.lower()), None)
            if hit is None:
                return _Resp(404, {"error": {"message": "not found"}})
            canon = self.canon_override.get(hit, hit)
            return _Resp(200, {"orgUnitPath": canon, "orgUnitId": "id:" + OUS[canon]})
        if method == "GET" and url.endswith("/orgunits"):
            return _Resp(200, {"organizationUnits": [
                {"orgUnitPath": p, "orgUnitId": "id:" + i} for p, i in OUS.items()]})
        if method == "GET" and url.endswith("/devices/chromeos"):
            s = params["query"].split(":", 1)[1]
            if s not in DEVICES:
                return _Resp(200, {})
            return _Resp(200, {"chromeosdevices": [
                {"serialNumber": s, "deviceId": "dev-" + s, "orgUnitPath": DEVICES[s]}]})
        if method == "POST" and url.endswith("moveDevicesToOu"):
            for d in json["deviceIds"]:
                DEVICES[d.removeprefix("dev-")] = params["orgUnitPath"]
            return _Resp(200, {})
        if method == "POST":
            return _Resp(200, {})
        return _Resp(500, {"error": {"message": "unexpected"}})

    def writes(self):
        return [c for c in self.calls if c[0] == "POST"]


def _seed_user(org_apps, email: str, role: str) -> None:
    conn = sqlite3.connect(org_apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)")
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
        " VALUES (?, ?, ?, 0, ?)", (uuid.uuid4().hex, email, role, int(time.time())))
    conn.commit()
    conn.close()


def _sa_token(subject: str | None) -> dict:
    d = {"key_json": json.dumps({"type": "service_account",
                                 "client_email": "mailbox1016@mail.example",
                                 "private_key": "not-a-real-key"})}
    if subject:
        d["subject"] = subject
    return d


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "acts.db"))
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", HOST_TPL)
    monkeypatch.setenv("VULCAN_PUBLIC_URL", f"https://{ECHO_HOST}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-for-app-actions")
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("NEO_PRIMARY_USER", PRIMARY)
    monkeypatch.setenv("NEO_APP_HIDDEN_MEMO_SECS", "0")
    monkeypatch.setenv("ECHO_APP_HIDDEN_MEMO_SECS", "0")
    (tmp_path / "creds").mkdir()

    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.domain import app_ui as app_ui_mod
    importlib.reload(app_ui_mod)
    import neo.web.routes.app_ui as ui_routes
    importlib.reload(ui_routes)
    from neo.core import connections
    from neo.domain import app_actions
    from neo.domain.app_plugins.google_admin import ops as google_admin_exec
    connections._hidden_memo.clear()

    _seed_user(org_apps, SUPER, "super_admin")
    for e in (MEMBER, NOBODY):
        _seed_user(org_apps, e, "member")
    for slug in (LAB_ADMIN, PLAIN):
        org_apps.add_app({"slug": slug, "display_name": slug.title(),
                          "kind": "service_account", "identity_mode": "personal",
                          "category": "Admin"}, created_by=SUPER, visibility="org")
    org_apps.add_app({"slug": APP, "display_name": "OU Tool", "kind": "app",
                      "identity_mode": "org", "category": "Admin", "app_actions": ACTIONS}, created_by=SUPER, visibility="org")

    # The ceiling is deployment DATA now, seeded like prod's.
    for kind, key in (("connection", LAB_ADMIN), ("domain", "lab-network.example")):
        app_actions.ceiling_set(kind, key, LAB_CEILING, actor=SUPER, note="test seed")

    fake = FakeGoogle()
    monkeypatch.setattr(google_admin_exec, "session_factory", fake.factory)
    saved_devices = dict(DEVICES)

    def connect(viewer, slug=LAB_ADMIN, subject="admin@lab-network.example", body=None):
        p = connections.token_path(viewer, slug)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(body if body is not None else _sa_token(subject)))
        connections._hidden_memo.clear()
        return p

    client = TestClient(create_app(), base_url=f"https://{ECHO_HOST}")

    def act(viewer, name, params=None, **body):
        tok = ui_routes.mint_token(APP, viewer)
        payload = {"params": params or {}, **body}
        return client.post(f"https://{APP_HOST}/t/{tok}/_echo/act/{name}", json=payload)

    def get(viewer, sub):
        tok = ui_routes.mint_token(APP, viewer)
        return client.get(f"https://{APP_HOST}/t/{tok}/_echo/{sub}")

    yield type("Env", (), {"apps": org_apps, "acts": app_actions, "gx": google_admin_exec,
                           "fake": fake, "connect": staticmethod(connect),
                           "act": staticmethod(act), "get": staticmethod(get),
                           "connections": connections, "tmp": tmp_path})
    DEVICES.clear()
    DEVICES.update(saved_devices)


# --- 1. the lab ceiling ------------------------------------------------------


@pytest.mark.parametrize("ou", [
    "/Sites/STAGING-2", "/Sites/team-b", "/Sites", "/", "/Sites/team-a-evil",
    "/Sites/team-a/../STAGING-2", "/Sites/team-a/./x", "/sites/staging-2",
    "Sites/STAGING-2",
])
def test_out_of_scope_ous_are_refused_for_a_super_admin(env, ou):
    env.connect(SUPER)
    for name, params in (("set_policy", {"ou": ou, "values": POLICY}),
                         ("inherit", {"ou": ou, "schemas": ["chrome.devices.X"]}),
                         ("create_ou", {"path": ou + "/New"})):
        r = env.act(SUPER, name, params, dry_run=False)
        assert r.status_code in (400, 403), (name, ou, r.text)
        assert r.json()["ok"] is False
    assert env.fake.writes() == []
    # refused before a session was even built
    assert env.fake.sessions == 0


def test_in_scope_policy_set_dry_runs_then_applies(env):
    env.connect(SUPER)
    r = env.act(SUPER, "set_policy", {"ou": "/Sites/team-a/Kiosk", "values": POLICY})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dry_run"] is True                 # the default
    req = body["result"]["request"]["requests"][0]
    assert req["policyTargetKey"]["targetResource"] == "orgunits/n1"
    assert req["updateMask"] == "acIdleAction"
    assert env.fake.writes() == []

    r = env.act(SUPER, "set_policy", {"ou": "/Sites/team-a/Kiosk", "values": POLICY},
                dry_run=False)
    assert r.status_code == 200 and r.json()["result"]["applied"] is True
    (w,) = env.fake.writes()
    assert w[1].endswith("/policies/orgunits:batchModify")
    assert w[3]["requests"][0]["policyTargetKey"]["targetResource"] == "orgunits/n1"


def test_canonical_path_is_rechecked(env):
    """Google says the OU the app named is really somewhere else: refused."""
    env.connect(SUPER)
    env.fake.canon_override["/Sites/team-a/Kiosk"] = "/Sites/STAGING-2"
    r = env.act(SUPER, "set_policy", {"ou": "/Sites/team-a/Kiosk", "values": POLICY},
                dry_run=False)
    assert r.status_code == 403 and r.json()["error"] == "out_of_scope"
    assert env.fake.writes() == []


def test_only_lab_devices_move_and_only_in_scope_or_home(env):
    env.connect(SUPER)
    r = env.act(SUPER, "move_device", {"serial": "PRODDEVICE1",
                                       "ou": "/Sites/team-a/Kiosk"}, dry_run=False)
    assert r.status_code == 403
    r = env.act(SUPER, "move_device", {"serial": "EXAMPLE0001", "ou": "/Sites/STAGING-2"},
                dry_run=False)
    assert r.status_code == 403
    assert env.fake.calls == []            # refused before Google was even asked
    # EXAMPLE0002's home is not EXAMPLE0001's home
    r = env.act(SUPER, "move_device", {"serial": "EXAMPLE0001",
                                       "ou": "/Sites/team-c/Kiosk"}, dry_run=False)
    assert r.status_code == 403
    assert env.fake.writes() == []

    r = env.act(SUPER, "move_device", {"serial": "EXAMPLE0001",
                                       "ou": "/Sites/team-a/Kiosk"}, dry_run=False)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["verified"] is True
    r = env.act(SUPER, "move_device", {
        "serial": "EXAMPLE0001", "ou": "/Staff/Lobby/Front  Desk"},
        dry_run=False)
    assert r.status_code == 200, r.text
    assert DEVICES["EXAMPLE0001"] == "/Staff/Lobby/Front  Desk"


def test_a_scope_row_cannot_widen_the_ceiling(env):
    with pytest.raises(ValueError):
        env.acts.set_scope(LAB_ADMIN, {"ou_roots": ["/Sites"]}, actor=SUPER)
    with pytest.raises(ValueError):
        env.acts.set_scope(LAB_ADMIN, {"ou_roots": ["/Sites/team-a"],
                                    "device_serials": ["PRODDEVICE1"]}, actor=SUPER)
    with pytest.raises(PermissionError):
        env.acts.set_scope(LAB_ADMIN, {"ou_roots": ["/Sites/team-a/Kiosk"]}, actor=MEMBER)
    # narrowing is fine, and takes effect
    env.acts.set_scope(LAB_ADMIN, {"ou_roots": ["/Sites/team-a/Kiosk"]}, actor=SUPER)
    env.connect(SUPER)
    r = env.act(SUPER, "create_ou", {"path": "/Sites/team-a/Other"}, dry_run=False)
    assert r.status_code == 403


def test_a_corrupt_or_injected_wide_row_is_still_narrowed(env):
    """Even a row written behind set_scope's back can't escape the ceiling."""
    with env.acts._conn() as c:
        c.execute("INSERT OR REPLACE INTO app_action_scopes VALUES (?,?,?,?,?)",
                  (LAB_ADMIN, json.dumps({"ou_roots": ["/"], "device_serials": ["PRODDEVICE1"]}),
                   SUPER, 0, ""))
    eff = env.acts.effective_scope(LAB_ADMIN)
    assert eff["ou_roots"] == [] and eff["device_serials"] == []


def test_lab_account_under_another_slug_is_still_ceilinged(env):
    """The ceiling follows the credential's DOMAIN, not just the slug."""
    env.acts.set_scope(PLAIN, {"ou_roots": ["/Sites"]}, actor=SUPER)
    env.connect(SUPER, slug=PLAIN, subject="admin@lab-network.example")
    r = env.act(SUPER, "plain_set", {"ou": "/Sites/STAGING-2", "values": POLICY},
                dry_run=False)
    assert r.status_code == 403
    assert env.fake.writes() == []
    # a non-lab account under the same slug gets the stored scope
    env.connect(SUPER, slug=PLAIN, subject="admin@acme.com")
    r = env.act(SUPER, "plain_set", {"ou": "/Sites/STAGING-2", "values": POLICY},
                dry_run=False)
    assert r.status_code == 200, r.text


def test_no_scope_row_means_no_writes_on_an_unceilinged_connection(env):
    env.connect(SUPER, slug=PLAIN, subject="admin@acme.com")
    r = env.act(SUPER, "plain_set", {"ou": "/Anything", "values": POLICY}, dry_run=False)
    assert r.status_code == 403 and "no write scope" in r.json()["detail"]


def test_script_actions_are_refused_on_a_scoped_connection(env):
    env.connect(SUPER)
    called = []
    out = env.acts.perform(APP, env.apps.get_spec(APP), "scoped_script", viewer=SUPER,
                           can_manage=True, params={}, dry_run=False,
                           runner=lambda *a, **k: called.append(1))
    assert out.status == 403 and called == []
    # a lab account connected under an unscoped slug is caught by its domain
    env.connect(SUPER, slug=PLAIN, subject="admin@lab-network.example")
    out = env.acts.perform(APP, env.apps.get_spec(APP), "plain_script", viewer=SUPER,
                           can_manage=True, params={}, dry_run=False,
                           runner=lambda *a, **k: called.append(1))
    assert out.status == 403 and called == []


def test_script_action_runs_as_the_viewer_on_an_unscoped_connection(env):
    env.connect(MEMBER, slug=PLAIN, subject="me@acme.com")
    seen = {}

    class R:
        ok, status, result, error, cards, log = True, "ok", {"done": 1}, None, [], []

    def runner(slug, **kw):
        seen.update(kw, slug=slug)
        return R()
    out = env.acts.perform(APP, env.apps.get_spec(APP), "plain_script", viewer=MEMBER,
                           can_manage=False, params={"x": 1}, dry_run=True, runner=runner)
    assert out.status == 200, dict(out)
    assert seen["requester"] == MEMBER and seen["credential_slug"] == PLAIN
    assert seen["entry"] == "do_it" and seen["params"]["_dry_run"] is True


# --- 2. the viewer's OWN credential ---------------------------------------------


def test_unconnected_viewer_gets_needs_connect(env):
    r = env.act(MEMBER, "set_policy", {"ou": "/Sites/team-a", "values": POLICY})
    assert r.status_code == 409
    nc = r.json()["needs_connect"]
    assert nc["slug"] == LAB_ADMIN
    assert nc["connect_url"] == f"https://{ECHO_HOST}/app/integrations?app={LAB_ADMIN}"
    assert env.fake.sessions == 0
    lst = env.get(MEMBER, "act").json()["actions"]
    sp = next(a for a in lst if a["name"] == "set_policy")
    assert sp["connected"] is False and sp["needs_connect"]["slug"] == LAB_ADMIN


def test_anothers_credential_is_never_used(env):
    """The super admin is connected; a member still has to connect their own."""
    env.connect(SUPER)
    r = env.act(MEMBER, "set_policy", {"ou": "/Sites/team-a", "values": POLICY})
    assert r.status_code == 409


def test_org_shared_credential_does_not_count(env, monkeypatch):
    org_tp = env.connections._base() / (env.connections._legacy_filename(LAB_ADMIN)
                                        or f"{LAB_ADMIN}.json")
    org_tp.write_text(json.dumps(_sa_token("admin@lab-network.example")))
    monkeypatch.setattr(env.connections, "identity_mode", lambda slug: "org")
    monkeypatch.setattr(env.connections, "_sharing_policy", lambda slug: "org")
    # precondition: the choke point WOULD hand this member the org token
    g = env.connections.credentials_for(MEMBER, LAB_ADMIN)
    assert g.available and g.source == "org", g
    r = env.act(MEMBER, "set_policy", {"ou": "/Sites/team-a", "values": POLICY})
    assert r.status_code == 409


def test_sa_key_without_subject_asks_to_reconnect(env):
    env.connect(MEMBER, subject=None)
    r = env.act(MEMBER, "set_policy", {"ou": "/Sites/team-a", "values": POLICY})
    assert r.status_code == 409 and "subject" in r.json()["needs_connect"]["reason"]


def test_connected_member_acts_and_is_attributed(env):
    env.connect(MEMBER, subject="drew@lab-network.example")
    r = env.act(MEMBER, "set_policy", {"ou": "/Sites/team-a", "values": POLICY},
                dry_run=False)
    assert r.status_code == 200, r.text
    assert env.fake.cred["account"] == "drew@lab-network.example"
    rows = env.acts.audit_rows(APP)
    assert rows[0]["viewer"] == MEMBER and rows[0]["account"] == "drew@lab-network.example"
    assert rows[0]["status"] == "ok" and rows[0]["dry_run"] is False


def test_google_401_asks_to_reconnect(env, monkeypatch):
    env.connect(MEMBER)

    class Dead:
        def request(self, *a, **k):
            return _Resp(401, {"error": {"message": "nope"}})
    monkeypatch.setattr(env.gx, "session_factory", lambda cred: Dead())
    r = env.act(MEMBER, "list_ous", {})
    assert r.status_code == 409 and "needs_connect" in r.json()


# --- 3. protocol: dry run, audit, who ---------------------------------------------


def test_reads_are_unscoped(env):
    env.connect(MEMBER)
    r = env.act(MEMBER, "list_ous", {})
    assert r.status_code == 200
    assert any(o["path"] == "/Sites/STAGING-2" for o in r.json()["result"]["orgunits"])


def test_dry_run_must_be_a_bool_and_unknown_actions_404(env):
    env.connect(SUPER)
    r = env.act(SUPER, "set_policy", {"ou": "/Sites/team-a", "values": POLICY},
                dry_run="no")
    assert r.status_code == 400
    assert env.act(SUPER, "nope", {}).status_code == 404


def test_managers_only_action(env):
    env.connect(MEMBER)
    assert env.act(MEMBER, "admin_only", {}).status_code == 403
    env.connect(SUPER)
    assert env.act(SUPER, "admin_only", {}).status_code == 200


def test_every_post_is_audited_and_the_log_is_scoped(env):
    env.connect(SUPER)
    env.act(SUPER, "set_policy", {"ou": "/Sites/STAGING-2", "values": POLICY}, dry_run=False)
    env.act(MEMBER, "set_policy", {"ou": "/Sites/team-a", "values": POLICY})
    rows = env.acts.audit_rows(APP)
    assert [r["status"] for r in rows] == ["needs_connect", "refused"]
    mine = env.get(MEMBER, "act/_log").json()
    assert mine["scope"] == "mine" and {r["viewer"] for r in mine["rows"]} == {MEMBER}
    everything = env.get(SUPER, "act/_log").json()
    assert everything["scope"] == "all" and len(everything["rows"]) == 2


def test_a_stranger_token_for_a_private_app_is_404(env):
    env.apps.set_visibility(APP, "private", actor=SUPER)
    assert env.get(NOBODY, "act").status_code == 404
    assert env.act(NOBODY, "list_ous", {}).status_code == 404


# --- 4. declarations + guard units ---------------------------------------------------


def test_validate_actions():
    from neo.domain.app_actions import validate_actions
    assert validate_actions(ACTIONS) == []
    bad = {
        "a": {"connection": "x_y", "executor": "google_admin", "op": "policies.set"},
        "no_conn": {"executor": "google_admin", "op": "policies.set"},
        "both": {"connection": "abc", "executor": "google_admin", "op": "policies.set",
                 "entry": "x"},
        "bad_op": {"connection": "abc", "executor": "google_admin", "op": "users.delete"},
        "bad_ex": {"connection": "abc", "executor": "/bin/sh", "op": "x"},
        "bad_entry": {"connection": "abc", "entry": "os.system"},
        "bad_who": {"connection": "abc", "entry": "x", "who": "everyone"},
        "extra": {"connection": "abc", "entry": "x", "url": "https://evil"},
    }
    errs = " | ".join(validate_actions(bad))
    for frag in ("app_actions.a:", "no_conn", "both", "bad_op", "bad_ex", "bad_entry",
                 "bad_who", "extra"):
        assert frag in errs, frag
    assert validate_actions([]) != []


def test_record_validation_refuses_bad_actions(env):
    with pytest.raises(Exception):
        env.apps.add_app({"slug": "bad_app", "display_name": "Bad", "kind": "app",
                          "identity_mode": "org", "category": "Admin",
                          "app_actions": {"x1": {"connection": "abc"}}}, created_by=SUPER)


def test_ou_within_is_segmentwise_and_refuses_traversal():
    from neo.domain.app_actions import ou_within
    assert ou_within("/Sites/team-a/Kiosk", "/Sites/team-a")
    assert ou_within("/sites/TEAM-A", "/Sites/team-a")
    assert not ou_within("/Sites/team-a-evil", "/Sites/team-a")
    assert not ou_within("/Sites", "/Sites/team-a")
    for bad in ("/Sites/team-a/../STAGING-2", "/Sites/team-a/.", "/a\\b", "", "/x\x00"):
        with pytest.raises(ValueError):
            ou_within(bad, "/Sites/team-a")


def test_executor_refuses_writes_without_scope_before_any_session():
    from neo.domain.app_plugins.google_admin import ops as gx
    made = []
    old = gx.session_factory
    gx.session_factory = lambda c: made.append(1)
    try:
        with pytest.raises(gx.ScopeError):
            gx.execute("policies.set", {"ou": "/Sites/team-a", "values": POLICY},
                       cred={"kind": "oauth", "account": None, "info": {}}, scope=None,
                       dry_run=True)
    finally:
        gx.session_factory = old
    assert made == []


def test_harness_runs_a_named_entry(tmp_path):
    """The sandbox harness calls run.json's 'entry', never a dunder."""
    src = (Path(__file__).resolve().parents[2] / "domain" / "app_harness.py").read_text()
    assert 'meta.get("entry")' in src or "meta.get('entry')" in src
    assert '"__"' in src or "'__'" in src



def test_runner_hands_a_script_only_the_viewers_own_credential(env, tmp_path, monkeypatch):
    """app_runner._identity_for(require_own=True) refuses an org-shared grant."""
    from neo.domain import app_runner
    tok = tmp_path / "t.json"
    tok.write_text(json.dumps({"access_token": "x"}))

    class G:
        available, token_path, deny_reason = True, tok, None
        def __init__(self, source):
            self.source = source
    monkeypatch.setattr(env.connections, "credentials_for", lambda *a, **k: G("org"))
    out = app_runner._identity_for(MEMBER, LAB_ADMIN, {}, None, require_own=True)
    assert out.get("deny_reason") and "secret" not in out
    plain = app_runner._identity_for(MEMBER, LAB_ADMIN, {}, None)
    assert plain.get("secret") == "x"
    monkeypatch.setattr(env.connections, "credentials_for", lambda *a, **k: G("own"))
    own = app_runner._identity_for(MEMBER, LAB_ADMIN, {}, None, require_own=True)
    assert own.get("deny_reason") is None and own.get("secret") == "x"


# --- ceilings are data: they tighten from the API side, never loosen ---------


def test_ceiling_cannot_be_widened_or_removed_without_the_operator_flag(env):
    a = env.acts
    env.connect(SUPER)
    with pytest.raises(ValueError, match="WIDEN"):
        a.ceiling_set("connection", LAB_ADMIN, {"ou_roots": ["/Sites"]}, actor=SUPER)
    with pytest.raises(ValueError, match="loosens"):
        a.ceiling_clear("connection", LAB_ADMIN, actor=SUPER)
    with pytest.raises(PermissionError):
        a.ceiling_set("connection", PLAIN, {"ou_roots": ["/X"]}, actor=MEMBER)
    # narrowing is fine, and is logged
    a.ceiling_set("connection", LAB_ADMIN, {"ou_roots": ["/Sites/team-a/Kiosk"]}, actor=SUPER)
    assert a.ceiling_for(LAB_ADMIN)["ou_roots"] == ["/Sites/team-a/Kiosk"]
    r = env.act(SUPER, "create_ou", {"path": "/Sites/team-a/Other"}, dry_run=False)
    assert r.status_code == 403
    # the operator path loosens, on the record
    a.ceiling_set("connection", LAB_ADMIN, LAB_CEILING, actor=SUPER, widen=True)
    n = a._ceil_conn().execute("SELECT COUNT(*) FROM app_action_ceiling_log").fetchone()[0]
    assert n >= 4


def test_unreadable_ceilings_table_refuses_every_write(env, monkeypatch):
    env.connect(SUPER)

    def boom():
        raise env.acts.CeilingsUnreadable("disk I/O error")
    monkeypatch.setattr(env.acts, "ceilings", boom)
    r = env.act(SUPER, "set_policy", {"ou": "/Sites/team-a/Kiosk", "values": POLICY},
                dry_run=False)
    assert r.status_code == 403
    assert env.acts.has_ceiling(PLAIN) is True
