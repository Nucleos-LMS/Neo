""""Auto" on a CONNECT card must really be Auto, and must never sit on an
offline device.

The failure: the card READ "Auto", yet every Reauthorize tap answered
``POST /api/browser-connect/<app>/open 409``. A real "auto" never 409s. The
card's meta carried
``"default_runtime": "Owners-Mac-mini.local"``; desktop 0.8.0 had
renamed that Mac to ``"Owners-Mac-mini.local · ownermacmini"``. The <select>
had no option with the old value, so it DISPLAYED its first option ("Auto")
while the card SENT the dead label, and the server matched it to nothing. The
Auto chain was never even reached.

These pin:
1. a pre-0.8.0 bare-hostname label still names its device (uniquely);
2. a REMEMBERED runtime that is offline/unknown hands over to Auto with a
   notice; a DELIBERATE pick of an offline device still 409s;
3. Auto's order: last-signed-in device if online, else another ONLINE device
   (most recently seen), else the server browser, and /open says which and why.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import neo.web.routes.browser_session as bs  # noqa: E402

OWNER = "owner@example.com"
MINI = "Owners-Mac-mini.local · ownermacmini"
AIR = "Owners-MacBook-Air.local · owneruser"


def _dev(device_id, label, last_seen, ready=True):
    return {"device_id": device_id, "label": label, "cdp_url": f"https://{device_id}.example",
            "owner_email": OWNER, "user": OWNER, "online": ready,
            "bridge_ready": ready, "last_seen": last_seen}


@pytest.fixture()
def dv(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.core import devices
    importlib.reload(devices)
    fleet = {"mini": _dev("paired-mini", MINI, 9000),
             "air": _dev("paired-air", AIR, 1000)}
    monkeypatch.setattr(devices, "visible_devices", lambda who: list(fleet.values()))
    monkeypatch.setattr(bs, "_devices", lambda: devices)
    pins: dict[str, str] = {}
    monkeypatch.setattr(bs, "_app_pinned_device", lambda p: pins.get(p or ""))
    monkeypatch.setattr(bs, "_platform_name", lambda p: "Apple Developer")
    # the app record's pin applies only to the app's owner (multi-user phase 2)
    monkeypatch.setattr(bs, "_app_owner", lambda p: OWNER, raising=False)
    bs._PANES.clear()
    bs._PANE_NOTES.clear()
    devices._fleet = fleet
    devices._pins = pins
    yield devices
    bs._PANES.clear()
    bs._PANE_NOTES.clear()


# --- 1. legacy labels ---------------------------------------------------------

def test_a_pre_080_hostname_label_still_names_the_device(dv):
    # The exact value baked into the original card.
    got = bs._device_for(OWNER, "Owners-Mac-mini.local")
    assert got is not None and got["device_id"] == "paired-mini"


def test_a_legacy_label_shared_by_two_os_users_is_not_guessed():
    devs = [_dev("a", "Mac.local · member_a", 1), _dev("b", "Mac.local · bob", 2)]
    assert bs._find_device("Mac.local", devs) is None
    assert bs._find_device("Mac.local · bob", devs)["device_id"] == "b"


def test_a_full_label_for_another_os_user_never_falls_back_to_the_host():
    devs = [_dev("a", "Mac.local · member_a", 1)]
    assert bs._find_device("Mac.local · mallory", devs) is None


def test_exact_id_or_label_wins():
    devs = [_dev("a", "Mac.local", 1), _dev("b", "Mac.local · bob", 2)]
    assert bs._find_device("Mac.local", devs)["device_id"] == "a"
    assert bs._find_device("b", devs)["device_id"] == "b"


def test_auto_chain_resolves_a_legacy_label_pin(dv):
    # The app record pin / a remembered value written before the rename.
    dv._pins["apple_developer"] = "Owners-MacBook-Air.local"
    got = bs._device_for(OWNER, "auto", task_number=4050, platform="apple_developer")
    assert got["device_id"] == "paired-air"


# --- 3. Auto's order and its explanation -------------------------------------

def test_auto_takes_the_signin_device_when_online_and_says_why(dv):
    dv.remember_signin(OWNER, "apple_developer", "paired-air")
    why: dict = {}
    got = bs._device_for(OWNER, "auto", task_number=4050,
                         platform="apple_developer", why=why)
    assert got["device_id"] == "paired-air"
    assert why == {"source": "signin", "label": AIR}
    assert bs._auto_reason("signin", "apple_developer") == \
        "you last signed in to Apple Developer here"


def test_auto_skips_an_offline_signin_device_for_another_online_one(dv):
    dv.remember_signin(OWNER, "apple_developer", "paired-air")
    dv._fleet["air"].update(bridge_ready=False, online=False)
    why: dict = {}
    notes: list[str] = []
    got = bs._device_for(OWNER, "auto", task_number=4050, notices=notes,
                         platform="apple_developer", why=why)
    assert got["device_id"] == "paired-mini"
    assert why["source"] == "freshest"
    assert notes == [f"{AIR} is offline, using {MINI}."]


def test_auto_with_every_device_offline_is_the_server_browser_never_a_hang(dv):
    dv.remember_signin(OWNER, "apple_developer", "paired-air")
    for d in dv._fleet.values():
        d.update(bridge_ready=False, online=False)
    why: dict = {}
    assert bs._device_for(OWNER, "auto", task_number=4050,
                          platform="apple_developer", why=why) is None
    assert why["source"] == "server"


def test_auto_with_no_history_takes_the_freshest_online_device(dv):
    why: dict = {}
    got = bs._device_for(OWNER, "auto", platform="apple_developer", why=why)
    assert got["device_id"] == "paired-mini"
    assert why["source"] == "freshest"


# --- 2. /open: remembered vs deliberate --------------------------------------

pytest.importorskip("authlib")
from fastapi.testclient import TestClient  # noqa: E402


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
def client(dv, monkeypatch, tmp_path):
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", OWNER)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    app = vulcan_app_mod.create_app()
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": OWNER, "name": "Avery"})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    monkeypatch.setattr(bs, "_session_email", lambda request: OWNER)
    return c


def _open(c, **body):
    return c.post("/api/browser-connect/airbnb/open", json=body)


def test_open_with_the_stale_remembered_label_streams_on_the_real_device(client, dv):
    # The original case exactly: card default "Owners-Mac-mini.local", Mac online.
    r = _open(client, runtime="Owners-Mac-mini.local", task=4050, remembered=True)
    assert r.status_code == 200, r.text
    from urllib.parse import parse_qs, urlsplit
    q = parse_qs(urlsplit(r.json()["url"]).query)
    assert q["runtime"] == [MINI]


def test_open_with_a_remembered_offline_device_hands_over_to_auto(client, dv):
    dv._fleet["mini"].update(bridge_ready=False, online=False)
    r = _open(client, runtime=MINI, task=4050, remembered=True)
    assert r.status_code == 200, r.text
    d = r.json()
    assert "runtime=auto" in d["url"]
    assert d["auto"]["label"] == AIR
    assert any("isn't reachable" in n for n in d["notices"])


def test_open_with_a_deliberate_pick_of_an_offline_device_still_409s(client, dv):
    dv._fleet["mini"].update(bridge_ready=False, online=False)
    r = _open(client, runtime=MINI, task=4050)
    assert r.status_code == 409
    assert r.json()["error"] == "device_offline"


def test_open_auto_says_where_and_why(client, dv):
    dv.remember_signin(OWNER, "airbnb", "paired-air")
    d = _open(client, runtime="auto", task=4050).json()
    assert d["auto"] == {"label": AIR, "source": "signin",
                         "why": "you last signed in to Apple Developer here"}


def test_open_auto_with_nothing_online_says_server(client, dv):
    for x in dv._fleet.values():
        x.update(bridge_ready=False, online=False)
    d = _open(client, runtime="auto").json()
    assert d["ok"] is True and "runtime=auto" in d["url"]
    assert d["auto"]["source"] == "server"
    assert d["auto"]["why"] == "no computer of yours is online"
