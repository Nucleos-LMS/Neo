"""Phase G — device identity: owner-bound registration, default-private
visibility, per-person shares (guests included), and the Phase B interplay
(shared DEVICE, requester-owned CREDENTIAL).

What this guards against: a member's connect card offering RUNS ON
"Owners-Mac-mini.local" — any registered box to any user.
These tests pin the closure:

  * registration heartbeats bind to the PAIRING identity (owner never set
    by the request body) and unauthenticated registers are rejected;
  * picker isolation: Riley sees NO device until Alex shares one; after
    the share Riley sees exactly that one; revoke restores isolation;
  * a GUEST can receive a share (Riley is a guest — intended);
  * the runtime pick for a requester with no grant returns None (stream
    fallback), never Alex's box;
  * interplay: Riley's LinkedIn capture on the SHARED device lands in
    Riley's own per-user vault while the device row stays Alex's.
"""
import json
import os
import sys
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.app import create_app  # noqa: E402

ALEX = "alex@example.com"
HARP = "person13@example.com"


class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "devices-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{HARP}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g")
    monkeypatch.delenv("ECHO_DESKTOP_SECRET", raising=False)
    # Paired-token store must be test-scoped, not the repo's data dir.
    from neo.web.routes import browser_session as bs
    monkeypatch.setattr(bs, "_DEVICES_FILE", tmp_path / "desktop_devices.json")
    return creds, tmp_path


@pytest.fixture
def app(env):
    import neo.web.app as m
    return m.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email, role=None):
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    if role:
        app.state.store.upsert_user(email, name=email.split("@")[0])
        app.state.store.set_user_role(email, role)


def _pair_and_register(client, label="Owners-Mac-mini.local"):
    """Pair as the CURRENT session user, then heartbeat-register the device."""
    r = client.post("/api/desktop/pair", json={"label": label})
    assert r.status_code == 200, r.text
    tok = r.json()
    r2 = client.post("/api/desktop/register", json={
        "secret": tok["token"], "cdp_url": "https://tunnel.example/cdp",
        "label": label,
    })
    assert r2.status_code == 200, r2.text
    return tok["device_id"]


# --- registration auth + owner binding -----------------------------------------

def test_unauthenticated_register_rejected(client, env):
    r = client.post("/api/desktop/register", json={
        "cdp_url": "https://x.example", "label": "Rogue",
    })
    assert r.status_code == 401
    r = client.post("/api/desktop/register", json={
        "cdp_url": "https://x.example", "secret": "wrong", "label": "Rogue",
    })
    assert r.status_code == 401


def test_pair_binds_owner_and_register_keeps_it(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    device_id = _pair_and_register(client)
    from neo.core import devices as dv
    row = dv.get_device(device_id)
    assert row and row["owner_email"] == ALEX
    # A heartbeat cannot re-assign ownership (body has no say):
    client.post("/api/desktop/register", json={
        "secret": "nope", "cdp_url": "https://x", "label": "Stolen",
    })
    assert dv.get_device(device_id)["owner_email"] == ALEX


def test_env_secret_register_binds_primary(client, app, env, monkeypatch):
    monkeypatch.setenv("ECHO_DESKTOP_SECRET", "legacy-shared")
    r = client.post("/api/desktop/register", json={
        "secret": "legacy-shared", "cdp_url": "https://t.example",
        "label": "Legacy Mac",
    })
    assert r.status_code == 200
    from neo.core import devices as dv
    assert dv.get_device("legacy-env")["owner_email"] == ALEX


# --- picker isolation + shares ---------------------------------------------------

def test_picker_isolation_share_and_revoke(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    device_id = _pair_and_register(client)

    from neo.core import devices as dv
    # Riley (guest) sees NOTHING before a share — not even the label.
    assert dv.visible_devices(HARP) == []
    assert dv.pick_device(HARP) is None
    # Alex sees + picks their own box.
    assert dv.pick_device(ALEX)["device_id"] == device_id

    # Alex shares the device with Riley — a GUEST, by design.
    assert dv.share_device(device_id, HARP, shared_by=ALEX)
    vis = dv.visible_devices(HARP)
    assert [d["device_id"] for d in vis] == [device_id]
    assert vis[0]["owned"] is False
    assert dv.pick_device(HARP)["device_id"] == device_id

    # Revoke restores isolation.
    assert dv.revoke_device_share(device_id, HARP)
    assert dv.pick_device(HARP) is None


def test_status_endpoint_scoped_to_requester(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    device_id = _pair_and_register(client)
    r = client.get("/api/desktop/status")
    assert r.json()["online"] is True

    _login(client, app, HARP, role="guest")
    r = client.get("/api/desktop/status")
    body = r.json()
    assert body["online"] is False
    assert body["label"] is None  # no label leak of someone else's box

    from neo.core import devices as dv
    dv.share_device(device_id, HARP, shared_by=ALEX)
    r = client.get("/api/desktop/status")
    body = r.json()
    assert body["online"] is True
    assert body["label"] == "Owners-Mac-mini.local"


def test_browser_connect_open_never_offers_foreign_device(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    _pair_and_register(client)
    _login(client, app, HARP, role="guest")
    r = client.post("/api/browser-connect/linkedin/open")
    body = r.json()
    # No grant → streamed VPS window for the guest's OWN login; never Alex's Chrome.
    assert body["mode"] == "stream"


def test_share_api_owner_only_and_guest_grantable(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    device_id = _pair_and_register(client)

    # Riley (not the owner) cannot manage shares.
    _login(client, app, HARP, role="guest")
    r = client.post(f"/api/devices/{device_id}/share", json={"email": HARP})
    assert r.status_code == 403

    # Owner grants the guest; list shows it; revoke removes it.
    _login(client, app, ALEX, role="super_admin")
    r = client.post(f"/api/devices/{device_id}/share", json={"email": HARP})
    assert r.status_code == 200 and r.json()["ok"]
    r = client.get("/api/devices")
    mine = [d for d in r.json()["devices"] if d["device_id"] == device_id]
    assert mine and [s["email"] for s in mine[0]["shares"]] == [HARP]
    r = client.post(f"/api/devices/{device_id}/revoke", json={"email": HARP})
    assert r.status_code == 200
    r = client.get("/api/devices")
    mine = [d for d in r.json()["devices"] if d["device_id"] == device_id]
    assert mine and mine[0]["shares"] == []


def test_devices_section_renders_on_integrations(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    _pair_and_register(client)
    page = client.get("/integrations")
    assert page.status_code == 200
    assert 'id="my-devices"' in page.text
    assert "Owners-Mac-mini.local" in page.text
    assert "private to you by default" in page.text


# --- Phase B × Phase G interplay -------------------------------------------------

def test_shared_device_capture_lands_in_requesters_vault(client, app, env):
    """Riley signs in to LinkedIn on Alex's SHARED device: the cookies land in
    Riley's per-user vault (users/person13@example.com/...), NOT the flat file —
    while the device row stays Alex's with an explicit share."""
    creds, _tmp = env
    _login(client, app, ALEX, role="super_admin")
    device_id = _pair_and_register(client)
    from neo.core import devices as dv
    dv.share_device(device_id, HARP, shared_by=ALEX)

    from neo.domain import social_browser as sb
    cookies = [{"name": "li_at", "value": "riley-session-cookie",
                "domain": ".linkedin.com"}]
    result = sb.save_session_cookies("linkedin", cookies, user=HARP)
    assert result["ok"], result

    vault_file = creds / "users" / HARP / "linkedin_browser_cookies.json"
    assert vault_file.exists(), "session must land in Riley's vault"
    assert not (creds / "linkedin_browser_cookies.json").exists(), (
        "the flat (Alex-legacy) cookie file must NOT be written for Riley"
    )
    assert json.loads(vault_file.read_text())["li_at"] == "riley-session-cookie"
    # ...and the DEVICE remains Alex's, with the explicit per-person share.
    row = dv.get_device(device_id)
    assert row["owner_email"] == ALEX
    assert [s["email"] for s in dv.list_shares(device_id)] == [HARP]


def test_primary_capture_keeps_legacy_flat_path(client, app, env):
    creds, _tmp = env
    from neo.domain import social_browser as sb
    cookies = [{"name": "li_at", "value": "alex-cookie", "domain": ".linkedin.com"}]
    result = sb.save_session_cookies("linkedin", cookies, user=ALEX)
    assert result["ok"]
    assert (creds / "linkedin_browser_cookies.json").exists()
    assert not (creds / "users" / ALEX / "linkedin_browser_cookies.json").exists()


# --- unpair: owner-scoped --------------------------------------------------------

def test_unpair_requires_ownership_not_just_a_session(client, app, env):
    """Being signed in is not enough to unpair a device: a member must not
    unpair another person's. Ownership is required."""
    _login(client, app, ALEX)
    device_id = _pair_and_register(client)

    _login(client, app, HARP)
    r = client.delete(f"/api/devices/{device_id}")
    assert r.status_code == 403, r.text
    assert r.json()["error"] == "owner_only"

    # Still there for its owner.
    _login(client, app, ALEX)
    ids = [d["device_id"] for d in client.get("/api/devices").json()["devices"]]
    assert device_id in ids


def test_owner_can_unpair_and_it_disappears(client, app, env):
    _login(client, app, ALEX)
    device_id = _pair_and_register(client)

    r = client.delete(f"/api/devices/{device_id}")
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True and r.json()["removed"] == 1

    ids = [d["device_id"] for d in client.get("/api/devices").json()["devices"]]
    assert device_id not in ids
    # Idempotent: a second unpair removes nothing rather than erroring.
    assert client.delete(f"/api/devices/{device_id}").status_code in (200, 403)


def test_super_admin_can_unpair_someone_elses_device(client, app, env):
    """A box whose owner has left the org still needs cleaning up."""
    _login(client, app, ALEX)
    device_id = _pair_and_register(client)

    _login(client, app, HARP, role="super_admin")
    r = client.delete(f"/api/devices/{device_id}")
    assert r.status_code == 200, r.text
    assert r.json()["removed"] == 1


# --- presence-only heartbeats (tunnel down, app alive) --------------------------
# The Air's tunnel died and the app switched to presence-only beats
# (desktop/bridge.js omits cdp_url when its end-to-end probe fails). The server
# 400'd all 2,000 of them over 20 hours, so the device vanished from presence
# entirely and its self-reported reason was thrown away — "Mac is off" and "Mac
# is on, tunnel broken" became indistinguishable, and they need opposite fixes.

def test_presence_only_beat_is_accepted(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    r = client.post("/api/desktop/pair", json={"label": "Owners-MacBook-Air.local"})
    tok = r.json()

    r2 = client.post("/api/desktop/register", json={
        "secret": tok["token"], "label": "Owners-MacBook-Air.local",
        "bridge": {"running": True, "lastError": "cloudflared exited (code=1)."},
    })
    assert r2.status_code == 200, r2.text
    assert r2.json()["ok"] is True
    assert r2.json()["presence_only"] is True


def test_presence_only_device_is_known_but_not_usable(client, app, env):
    """It must be visible as a paired device, and must NOT be pickable.

    The two facts are carried by SEPARATE keys, which is what lets the UI say
    "app online — bridge off" instead of picking one of two wrong answers.
    This test asserted ``online is False`` when it was written,
    because ``devices._online`` was then the only notion of liveness. The web
    app has read both keys since the multi-device work in July: green on
    ``bridge_ready``, amber on ``online && !bridge_ready``, grey otherwise. So
    ``online`` means "the app is beating" and ``bridge_ready`` means "it can
    host a session right now" — this commit's own rationale ("Mac is off" and
    "Mac is on, tunnel broken" need opposite fixes) is precisely why they
    cannot be the same field. The intent below is unchanged: visible, and
    never a session host.
    """
    _login(client, app, ALEX, role="super_admin")
    tok = client.post("/api/desktop/pair", json={"label": "Air"}).json()
    client.post("/api/desktop/register", json={
        "secret": tok["token"], "label": "Air", "bridge": {"running": True},
    })

    from neo.core import devices as dv
    seen = {d["device_id"]: d for d in dv.visible_devices(ALEX)}
    assert tok["device_id"] in seen, "a beating device must not disappear"
    assert seen[tok["device_id"]]["online"] is True, "the app IS beating"
    assert seen[tok["device_id"]]["bridge_ready"] is False, "but has no tunnel"
    assert dv.pick_device(ALEX) is None, "no tunnel = never a session host"


def test_tunnel_loss_takes_a_live_device_offline(client, app, env):
    """The beat that drops cdp_url must clear the stale one, not keep it."""
    _login(client, app, ALEX, role="super_admin")
    device_id = _pair_and_register(client, label="Air")
    from neo.core import devices as dv
    assert dv.pick_device(ALEX) is not None

    tok = client.post("/api/desktop/pair", json={"label": "Air"}).json()
    client.post("/api/desktop/register", json={
        "secret": tok["token"], "label": "Air",
        "bridge": {"running": True, "lastError": "tunnel-stale"},
    })
    assert dv.pick_device(ALEX) is None, "a dead tunnel must not stay pickable"


def test_malformed_cdp_url_is_still_a_bad_request(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    tok = client.post("/api/desktop/pair", json={"label": "Air"}).json()
    r = client.post("/api/desktop/register", json={
        "secret": tok["token"], "label": "Air", "cdp_url": "not-a-url",
    })
    assert r.status_code == 400
    assert r.json()["error"] == "bad_cdp_url"
