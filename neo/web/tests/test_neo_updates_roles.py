"""Only a super admin, in person, can change anything about Neo's updates.

Every route of neo_updates.py is taken from the router itself, so a new one
that is not listed here fails the first test. The app, the sessions and the
role lookup are the real ones; people and data are invented."""
import json

import pytest
from fastapi.testclient import TestClient

from neo.core import turn_principal as tp
from neo.web.routes import neo_updates

SUPER, LEGACY, ADMIN, MEMBER = (f"{n}@corp-a.example" for n in ("boss", "legacy", "admin", "member"))
P = "/api/neo/updates"
AUTO = {"update_mode": "auto", "update_window": "00:00-23:59"}
DAILY = {"daily": {"enabled": True, "time": "03:00", "tz": "UTC", "auto_restart": True}}
READ = ("GET", P, None)
SUPER_ONLY = [
    ("GET", f"{P}/mods", None),
    ("GET", f"{P}/mods/{'a' * 40}/suggestion", None),
    ("PUT", f"{P}/settings", AUTO),
    ("POST", f"{P}/check", {}),
    ("POST", f"{P}/install", {}),
    ("POST", f"{P}/os-security", {}),
    ("POST", f"{P}/reboot", {"confirm": "restart"}),
    ("POST", f"{P}/reboot", {}),
    ("PUT", f"{P}/os-schedule", DAILY),
]
WRITES = [c for c in SUPER_ONLY if c[0] != "GET"]
CONFIG = ("PATCH", "/api/org/config", AUTO)


@pytest.fixture
def box(monkeypatch, tmp_path):
    """A packaged Neo that would take an install: a refusal is only ever the role's."""
    data, root = tmp_path / "data", tmp_path / "app"
    data.mkdir(), root.mkdir()
    (root / "MANIFEST.json").write_text(json.dumps({"version": "2026.12.30.1"}))
    for k, v in {"NEO_DATA": data, "NEO_STATE_DB": data / "s.db", "VULCAN_MULTI_USER": "1",
                 "VULCAN_SESSION_SECRET": "test-secret-do-not-use", "NEO_PRIMARY_USER": SUPER,
                 "ECHO_PRIMARY_USER": SUPER, "NEO_ALLOW_ANY_BRANCH": "1"}.items():
        monkeypatch.setenv(k, str(v))
    for k in ("NEO_FEED_URL", "NEO_OS_LANE_REQUEST", "ECHO_TURN_API_AUTH"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(neo_updates, "_ROOT", root)
    import neo.web.app as m
    app = m.create_app()
    s = app.state.store
    s = getattr(s, "_base", None) or s
    for e, r in ((SUPER, "super_admin"), (LEGACY, "owner"), (ADMIN, "admin"), (MEMBER, "member")):
        s.upsert_user(e, e, "microsoft")
        s.set_user_role(e, r)

    @app.get("/_login/{email}/{role}")
    def _login(email: str, role: str, request: m.Request):
        request.session["user"] = {"email": email, "role": role}
        return {}

    # Ahead of the catch-all that serves the web app's pages.
    app.router.routes.insert(0, app.router.routes.pop())
    app.state.base, app.state.data = s, data
    return app


def client(app, email=None, session_role="member"):
    c = TestClient(app, base_url="https://testserver", client=("127.0.0.1", 51000))
    if email:
        assert c.get(f"/_login/{email}/{session_role}").json() == {}
    return c


def call(c, what, **kw):
    method, path, body = what
    return c.request(method, path, json=body, headers={"accept": "application/json", **kw}) if body is not None \
        else c.request(method, path, headers={"accept": "application/json", **kw})


def settings():
    from neo.core import org_config
    return {k: org_config.get(k) for k in neo_updates.SETTING_KEYS}


def untouched(app, before):
    left = {p.name for p in app.state.data.iterdir()}
    return settings() == before and not [n for n in left if n.startswith(("update-", "os-"))]


def test_every_route_is_listed_here():
    have = {(m, r.path) for r in neo_updates.router.routes for m in r.methods}
    listed = {(m, p.replace("a" * 40, "{sha}")) for m, p, _ in [READ, *SUPER_ONLY]}
    assert have == listed


@pytest.mark.parametrize("who,session_role,status", [
    (None, "", 401), (MEMBER, "member", 403), (ADMIN, "admin", 403),
    # A session made before the person was demoted, and one of a removed person.
    (ADMIN, "super_admin", 403), (MEMBER, "super_admin", 403), ("gone@corp-a.example", "super_admin", 403)])
def test_nobody_else_can(box, who, session_role, status):
    c, before = client(box, who, session_role), settings()
    for what in (READ, *SUPER_ONLY, CONFIG):
        want = 200 if what is READ and who == ADMIN else status
        r = call(c, what)
        assert r.status_code == want, (what, r.text)
        assert untouched(box, before), what


@pytest.mark.parametrize("who", [SUPER, LEGACY])
def test_a_super_admin_can(box, who):
    c = client(box, who)      # the session still says "member": the database decides
    assert call(c, READ).status_code == 200
    r = call(c, ("POST", f"{P}/install", {}))
    assert r.status_code == 200, r.text
    assert json.loads((box.state.data / "update-request.json").read_text())["requested_by"] == who
    for what in (("PUT", f"{P}/settings", AUTO), ("PUT", f"{P}/os-schedule", DAILY), CONFIG):
        assert call(c, what).status_code == 200, what
    assert settings()["update_mode"] == "auto"


@pytest.mark.parametrize("who", [MEMBER, ADMIN, SUPER])
def test_a_running_task_cannot_whoever_it_is_for(box, who):
    n, _ = box.state.base.get_or_create_task(
        thread_ts="web-1", session_uuid="u1", conversation_id=None, local_task_id="web-1",
        user_message="x", now=1000, task_kind="dm_claude", owner_email=who)
    c, before, token = client(box), settings(), {"X-Neo-Turn-Token": tp.mint(n, who)}
    assert call(c, ("GET", f"/api/tasks/{n}", None), **token).status_code == 200
    for what in (*WRITES, CONFIG):
        r = call(c, what, **token)
        assert r.status_code == 403 and r.json()["error"] == "human_tap_only", (what, r.text)
        assert untouched(box, before), what
