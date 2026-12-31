"""Every path that resolves a PINNED device waits for a quiet one.

A change taught ``devices.runtime_for(..., wait_secs=N)`` to
poll a QUIET pinned device — present, tunnel-bearing, heartbeat napped by
macOS — before refusing, and gave the wait to ``social_browser.open_bridge``
only. Two other pinned paths still refused instantly on a transient quiet:

  * ``app_runner.device_browser`` — an app automation pinned to one Mac
    (``device`` on the record, or a per-run ``--device``);
  * the browser pane's "Runs on" pick (``_device_for`` with an explicit
    device, reached from ``/api/browser-connect/{p}/open`` and the pane's
    WebSocket ``_run_session``).

Pinned = wait (off the event loop), refuse after the window and SAY how long
it waited. Unpinned = never wait. Never another device.
"""
from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.core import devices as dv                 # noqa: E402
from neo.domain import app_runner as ar             # noqa: E402
from neo.web.routes import browser_session as bs   # noqa: E402

ALEX = "alex@example.com"
AIR_LABEL = "Alex's MacBook Air"
AIR = {"device_id": "paired-air", "label": AIR_LABEL,
       "cdp_url": "https://air.example", "owner_email": ALEX, "user": ALEX,
       "online": True, "bridge_ready": True, "quiet": False, "last_seen": 2000}
QUIET_AIR = {**AIR, "online": False, "bridge_ready": False, "quiet": True,
             "seconds_ago": 200}
MINI = {"device_id": "paired-mini", "label": "Alex's Mac mini",
        "cdp_url": "https://mini.example", "owner_email": ALEX, "user": ALEX,
        "online": True, "bridge_ready": True, "quiet": False, "last_seen": 1000}


class _Clock:
    """Fake time for devices.py: sleep advances monotonic instantly. The
    callers time the wait with their OWN ``time`` module, so the clock is
    installed there too."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = 0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.sleeps += 1
        self.now += s

    def ns(self):
        import time as _real
        return types.SimpleNamespace(time=_real.time, monotonic=self.monotonic,
                                     sleep=self.sleep)


@pytest.fixture()
def fleet(monkeypatch):
    """The Air (quiet until ``beat_at`` on the fake clock) and a LIVE mini —
    the mini is there so any fall-back to another box would show."""
    clock = _Clock()
    state = {"beat_at": None}

    def visible(who):
        air = AIR if (state["beat_at"] is not None
                      and clock.now >= state["beat_at"]) else QUIET_AIR
        return [dict(air), dict(MINI)] if who == ALEX else []

    monkeypatch.setattr(dv, "visible_devices", visible)
    monkeypatch.setattr(dv, "_canon", lambda e: (e or "").strip().lower() or None)
    monkeypatch.setattr(dv, "_primary", lambda: ALEX)
    monkeypatch.setattr(dv, "pick_device", lambda who: dict(MINI))
    monkeypatch.setattr(dv, "PINNED_WAIT_SECS", 60)
    monkeypatch.setattr(dv, "time", clock.ns())
    monkeypatch.setattr(ar, "time", clock.ns())
    monkeypatch.setattr(bs, "time", clock.ns())
    monkeypatch.setattr(bs, "_devices", lambda: dv)
    return types.SimpleNamespace(clock=clock, state=state)


# --- devices: the public helpers --------------------------------------------

def test_pinned_waitable_is_only_a_quiet_tunnel_bearing_device():
    assert dv.pinned_waitable(dict(QUIET_AIR))
    assert not dv.pinned_waitable(dict(AIR)), "ready needs no wait"
    assert not dv.pinned_waitable({**QUIET_AIR, "cdp_url": None})
    assert not dv.pinned_waitable({**QUIET_AIR, "quiet": False}), "long gone"
    assert not dv.pinned_waitable(None)


# --- 1. app_runner.device_browser ------------------------------------------

@pytest.fixture()
def bridge(monkeypatch):
    from neo.domain import social_browser as sb
    monkeypatch.setattr(sb, "_bridge_ws_endpoint", lambda cdp: f"ws://{cdp}/x")
    monkeypatch.setattr(dv, "cdp_headers", lambda *a, **k: {})


def test_app_run_waits_for_a_quiet_pinned_device_that_beats(fleet, bridge):
    fleet.state["beat_at"] = 12
    waited: dict = {}
    got = ar.device_browser(ALEX, "acme_budget", {"device": "paired-air"},
                            waited=waited)
    assert got and got["device_id"] == "paired-air" and got["pinned"] is True
    assert 12 <= fleet.clock.now < 60, "returned as soon as it beat"
    assert waited["secs"] == pytest.approx(fleet.clock.now)


def test_app_run_refuses_after_the_window_and_says_how_long(fleet, bridge):
    waited: dict = {}
    assert ar.device_browser(ALEX, "acme_budget", {"device": "paired-air"},
                             waited=waited) is None
    assert fleet.clock.now == pytest.approx(60), "the whole window, no longer"
    msg = ar._no_device_error("acme_budget", ALEX, "paired-air", waited["secs"])
    assert "waited 60s" in msg and AIR_LABEL in msg
    assert "Mac mini" not in msg, "never another box"


def test_app_run_unpinned_never_waits(fleet, bridge, monkeypatch):
    seen = {}
    real = dv.runtime_for

    def spy(requester, device_id=None, **kw):
        seen.update(kw, device_id=device_id)
        return real(requester, device_id=device_id, **kw)

    monkeypatch.setattr(dv, "runtime_for", spy)
    got = ar.device_browser(ALEX, "acme_budget", {})
    assert seen == {"device_id": None}, "unpinned keeps the old call shape"
    assert got["device_id"] == "paired-mini" and fleet.clock.sleeps == 0


def test_app_run_pinned_wait_can_be_turned_off(fleet, bridge):
    waited: dict = {}
    assert ar.device_browser(ALEX, "acme_budget", {"device": "paired-air"},
                             pinned_wait_secs=0, waited=waited) is None
    assert fleet.clock.sleeps == 0
    assert "did not wait" in ar._no_device_error("acme_budget", ALEX, "paired-air",
                                                 waited["secs"])


def test_run_refusal_carries_the_wait(fleet, bridge, monkeypatch):
    """app_runner.run threads device_browser's measured wait into its error."""
    from neo.domain import org_apps
    from neo.domain import app_automations as store
    spec = {"slug": "acme_budget", "kind": "browser_session", "device": "paired-air"}
    monkeypatch.setattr(org_apps, "get_spec", lambda s: dict(spec))
    monkeypatch.setattr(store, "get_automation", lambda s: {"source": "x"})
    monkeypatch.setattr(org_apps, "visible_to", lambda *a, **k: True)
    monkeypatch.setattr(org_apps, "_owner_of", lambda s: ALEX)
    monkeypatch.setattr(org_apps, "_visibility_of", lambda s: "private")
    monkeypatch.setattr(org_apps, "list_shares", lambda s: [])
    monkeypatch.setattr(org_apps, "granted_permissions", lambda s: {"device_browser"})
    monkeypatch.setattr(org_apps, "pending_permissions", lambda s, sp: set())
    launched = []
    r = ar.run("acme_budget", requester=ALEX, launcher=lambda a: launched.append(a))
    assert not r.ok and r.status == "refused" and not launched
    assert "waited 60s" in r.error and AIR_LABEL in r.error


# --- 2. the pane's "Runs on" pick ------------------------------------------

def test_pane_pick_waits_for_a_quiet_pinned_device_that_beats(fleet):
    fleet.state["beat_at"] = 20
    d = bs._device_for(ALEX, AIR_LABEL, wait_secs=60)
    assert d and d["device_id"] == "paired-air"
    assert 20 <= fleet.clock.now < 60


def test_pane_pick_refuses_after_the_window(fleet):
    assert bs._device_for(ALEX, AIR_LABEL, wait_secs=60) is None
    assert fleet.clock.now == pytest.approx(60)


def test_pane_pick_without_wait_secs_never_waits(fleet):
    """The default is 0: every on-loop caller keeps its instant answer."""
    assert bs._device_for(ALEX, AIR_LABEL) is None
    assert fleet.clock.sleeps == 0


def test_pane_auto_never_waits(fleet, monkeypatch):
    monkeypatch.setattr(bs, "_task_device", lambda *a, **k: "paired-air")
    monkeypatch.setattr(dv, "remembered_pick", lambda *a, **k: None)
    d = bs._device_for(ALEX, "auto", task_number=1, wait_secs=60)
    assert d["device_id"] == "paired-mini", "auto's own fall-through, unchanged"
    assert fleet.clock.sleeps == 0


def test_a_quiet_pinned_pick_does_not_hold_a_server_slot(fleet, monkeypatch):
    assert bs._needs_server_browser(ALEX, AIR_LABEL) is False
    gone = {**QUIET_AIR, "quiet": False}
    monkeypatch.setattr(dv, "visible_devices", lambda who: [gone])
    assert bs._needs_server_browser(ALEX, AIR_LABEL) is True
    assert fleet.clock.sleeps == 0, "the gate check never waits"


# --- 2b. the pane socket: waits in a thread, then refuses with the time -----

class _PW:
    def __init__(self, seen):
        outer = seen

        class chromium:  # noqa: N801
            @staticmethod
            async def connect_over_cdp(url, **k):
                outer.append(url)
                raise RuntimeError("stop here: the device was resolved")

            @staticmethod
            async def launch(**k):
                raise RuntimeError("must not launch the server browser")
        self.chromium = chromium

    async def stop(self):
        pass


@pytest.fixture()
def pane(fleet, monkeypatch):
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES):
        d.clear()
    connected: list = []

    class _Starter:
        async def start(self):
            return _PW(connected)
    import playwright.async_api as pa
    monkeypatch.setattr(pa, "async_playwright", lambda: _Starter())
    monkeypatch.setattr(bs, "async_playwright", lambda: _Starter(), raising=False)

    async def _ws(cdp_url, *a, **k):
        return cdp_url.replace("https:", "wss:") + "/devtools/browser/x"
    monkeypatch.setattr(bs, "_desktop_ws_endpoint", _ws)
    monkeypatch.setattr(bs.browser_door, "device_ws", lambda ws: ws)
    monkeypatch.setattr(bs, "_cdp_headers", lambda *a, **k: {})
    picks: list = []
    monkeypatch.setattr(dv, "remember_pick", lambda r, ref, *a, **k: picks.append(ref))
    yield types.SimpleNamespace(connected=connected, picks=picks, **vars(fleet))
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES):
        d.clear()


def _session(runtime):
    pytest.importorskip("playwright.async_api")
    from neo.web.tests.test_browser_pane_park_drive import _WS

    async def go():
        ws = _WS()
        await bs._run_session(ws, bs.WEB_PLATFORM, None, 9, requester=ALEX,
                              start_url="https://x/", runtime=runtime)
        return ws
    return asyncio.run(go())


def test_pane_socket_waits_for_the_pinned_device_and_uses_it(pane):
    pane.state["beat_at"] = 15
    ws = _session(AIR_LABEL)
    notes = [m["msg"] for m in ws.sent if m.get("t") == "notice"]
    assert any("waiting up to 60s" in n for n in notes), notes
    assert pane.connected == ["wss://air.example/devtools/browser/x"], "connected to the AIR"
    assert pane.picks == ["paired-air"]


def test_pane_socket_refuses_after_the_window_and_says_how_long(pane):
    ws = _session(AIR_LABEL)
    err = next(m for m in ws.sent if m.get("t") == "error")
    assert "waited 60s" in err["msg"] and AIR_LABEL in err["msg"]
    assert pane.connected == [], "never another device"
    assert pane.clock.now == pytest.approx(60)


def test_pane_socket_offline_pick_says_it_did_not_wait(pane, monkeypatch):
    monkeypatch.setattr(dv, "visible_devices",
                        lambda who: [{**QUIET_AIR, "quiet": False}, dict(MINI)])
    ws = _session(AIR_LABEL)
    err = next(m for m in ws.sent if m.get("t") == "error")
    assert "did not wait" in err["msg"]
    assert pane.clock.sleeps == 0 and pane.connected == []


# --- 2c. /open lets a quiet pinned pick through to the pane ---------------

pytest.importorskip("authlib")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def client(fleet, monkeypatch):
    from neo.web.tests.test_connect_auto_runtime import _FakeOAuth
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ALEX)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    app = vulcan_app_mod.create_app()
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": ALEX, "name": "Alex"})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    monkeypatch.setattr(bs, "_session_email", lambda request: ALEX)
    return c


def test_open_hands_a_quiet_pinned_pick_to_the_pane_without_waiting(client, fleet):
    r = client.post("/api/browser-connect/airbnb/open", json={"runtime": AIR_LABEL})
    assert r.status_code == 200, r.text
    d = r.json()
    from urllib.parse import parse_qs, urlsplit
    assert parse_qs(urlsplit(d["url"]).query)["runtime"] == [AIR_LABEL]
    assert any("wait up to 60s" in n for n in d["notices"])
    assert fleet.clock.sleeps == 0, "the route answers a click; it never waits"


def test_open_still_409s_a_pick_that_is_not_quiet(client, fleet, monkeypatch):
    monkeypatch.setattr(dv, "visible_devices",
                        lambda who: [{**QUIET_AIR, "quiet": False}, dict(MINI)])
    r = client.post("/api/browser-connect/airbnb/open", json={"runtime": AIR_LABEL})
    assert r.status_code == 409
    assert r.json()["error"] == "device_offline" and r.json()["waited_secs"] == 0
