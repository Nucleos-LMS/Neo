"""Which machine an app runs on is the app's own setting, not a dispatch guess.

When it is guessed, a connector can work from one machine on one run and come back
"not signed in" from another machine on the next.

The bug these tests pin: ``devices.pick_device`` returns the freshest-
heartbeating online device the requester owns, ``runtime_for`` had no way to
say which one, and ``app_runner.device_browser`` took whatever came back. A
browser_session app's signed-in session lives in exactly ONE Chrome profile,
so with two live Macs the run was a coin flip — and the losing side does not
error, it returns a confidently wrong "logged out" answer.

So: the device is a field on the record, a pinned app REFUSES rather than
falling back to another box, and the refusal names the machine.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.domain import app_runner as ar   # noqa: E402
from neo.core import devices as dv      # noqa: E402
from neo.domain import org_apps           # noqa: E402

ALEX = "alex@example.com"
HARP = "harp@example.com"

AIR = {"device_id": "paired-air", "label": "Alex's MacBook Air",
       "cdp_url": "https://air.example", "owner_email": ALEX, "user": ALEX,
       "online": True, "bridge_ready": True, "last_seen": 2000}
MINI = {"device_id": "paired-mini", "label": "Alex's Mac mini",
        "cdp_url": "https://mini.example", "owner_email": ALEX, "user": ALEX,
        "online": True, "bridge_ready": True, "last_seen": 1000}


@pytest.fixture()
def two_macs(monkeypatch):
    """Two paired Macs, the Air heartbeating more recently than the mini."""
    monkeypatch.setattr(dv, "visible_devices", lambda who: [dict(AIR), dict(MINI)])
    monkeypatch.setattr(dv, "_canon", lambda e: (e or "").strip().lower() or None)
    monkeypatch.setattr(dv, "_primary", lambda: ALEX)
    return None


# --- resolving a device reference ------------------------------------------

def test_find_device_matches_an_id_a_label_and_a_unique_substring(two_macs):
    assert dv.find_device(ALEX, "paired-mini")["label"] == "Alex's Mac mini"
    assert dv.find_device(ALEX, "alex's mac mini")["device_id"] == "paired-mini"
    assert dv.find_device(ALEX, "mini")["device_id"] == "paired-mini"
    assert dv.find_device(ALEX, "Air")["device_id"] == "paired-air"


def test_an_ambiguous_or_unknown_reference_resolves_to_nothing(two_macs):
    assert dv.find_device(ALEX, "Alex's Mac") is None, "two matches is not a choice"
    assert dv.find_device(ALEX, "thinkpad") is None
    assert dv.find_device(ALEX, "") is None and dv.find_device(ALEX, None) is None


# --- runtime_for honours the pin -------------------------------------------

def test_unpinned_still_takes_the_freshest_live_device(two_macs):
    assert dv.runtime_for(ALEX)["device_id"] == "paired-air"
    assert dv.runtime_for(ALEX)["pinned"] is False


def test_a_pin_beats_the_freshest_heartbeat(two_macs):
    rt = dv.runtime_for(ALEX, device_id="paired-mini")
    assert rt["device_id"] == "paired-mini", "the Air heartbeated later and loses"
    assert rt["cdp_url"] == "https://mini.example" and rt["pinned"] is True


def test_a_pinned_device_that_is_not_ready_refuses_instead_of_falling_back(monkeypatch):
    down = {**MINI, "bridge_ready": False, "cdp_url": None}
    monkeypatch.setattr(dv, "visible_devices", lambda who: [dict(AIR), dict(down)])
    monkeypatch.setattr(dv, "_canon", lambda e: (e or "").strip().lower() or None)
    monkeypatch.setattr(dv, "_primary", lambda: ALEX)
    assert dv.runtime_for(ALEX, device_id="paired-mini") is None, (
        "falling through to the Air is the bug — its Chrome has no session")
    assert dv.runtime_for(ALEX)["device_id"] == "paired-air", "unpinned is unaffected"


def test_a_pin_cannot_reach_someone_elses_box(monkeypatch):
    """visible_devices is the choke point: a pin is resolved inside it."""
    monkeypatch.setattr(dv, "visible_devices", lambda who: [] if who == HARP else [dict(MINI)])
    monkeypatch.setattr(dv, "_canon", lambda e: (e or "").strip().lower() or None)
    monkeypatch.setattr(dv, "_primary", lambda: ALEX)
    assert dv.runtime_for(HARP, device_id="paired-mini") is None


# --- the record is where the device lives -----------------------------------

def test_pinned_device_prefers_the_per_run_override_then_the_record():
    assert ar.pinned_device({"device": "paired-mini"}) == "paired-mini"
    assert ar.pinned_device({"device": "paired-mini"}, "paired-air") == "paired-air"
    assert ar.pinned_device({}) is None
    assert ar.pinned_device({"device": "  "}, "  ") is None


def test_device_browser_asks_for_the_machine_the_record_names(two_macs, monkeypatch):
    from neo.domain import social_browser as sb
    monkeypatch.setattr(sb, "_bridge_ws_endpoint", lambda cdp: f"ws://{cdp}/x")
    got = ar.device_browser(ALEX, "acme_budget", {"device": "paired-mini"})
    assert got["device_id"] == "paired-mini" and got["pinned"] is True
    assert "mini.example" in got["ws"]
    # An explicit per-run choice overrides the record.
    assert ar.device_browser(ALEX, "acme_budget", {"device": "paired-mini"},
                             device_id="paired-air")["device_id"] == "paired-air"


def test_the_record_accepts_a_device_only_on_a_browser_session_app():
    base = {"slug": "acme_budget", "display_name": "Acme Budget", "identity_mode": "personal"}
    assert org_apps.validate_spec(
        {**base, "kind": "browser_session", "device": "paired-mini"}) == []
    assert org_apps.validate_spec(
        {**base, "kind": "api_key", "device": "paired-mini"}), (
        "an API-key app has no browser to pin")
    bad = org_apps.validate_spec(
        {**base, "kind": "browser_session", "device": "../../etc/passwd"})
    assert bad and "device" in bad[0]


# --- the refusal has to name the machine ------------------------------------

def test_the_refusal_names_the_pinned_machine_and_why(two_macs, monkeypatch):
    down = {**MINI, "bridge_ready": False, "online": False, "cdp_url": None}
    monkeypatch.setattr(dv, "visible_devices", lambda who: [dict(AIR), dict(down)])
    msg = ar._no_device_error("acme_budget", ALEX, "paired-mini")
    assert "Mac mini" in msg and "not running" in msg
    assert "MacBook Air" not in msg, "never point them at the box that has no session"


def test_the_refusal_says_so_when_the_pin_matches_nothing(two_macs):
    msg = ar._no_device_error("acme_budget", ALEX, "paired-gone")
    assert "paired-gone" in msg and "not one of yours" in msg


def test_an_unpinned_app_still_gets_the_start_the_bridge_message(two_macs):
    assert "start the bridge" in ar._no_device_error("acme_budget", ALEX, None)


# --- a QUIET pinned device is waited for, not refused ----------------------
#
# A sleeping laptop's heartbeat can be a few minutes stale (the OS naps the
# timer) and fresh again shortly after. A pin cannot fall back to another box, so a
# quiet-but-present pinned device is re-polled for a bounded time first.

import types  # noqa: E402

QUIET_AIR = {**AIR, "online": False, "bridge_ready": False, "quiet": True,
             "seconds_ago": 200}


class _Clock:
    """Fake time for devices.py: sleep advances monotonic instantly."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = 0

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.sleeps += 1
        self.now += s

    def install(self, monkeypatch):
        import time as _real
        monkeypatch.setattr(dv, "time", types.SimpleNamespace(
            time=_real.time, monotonic=self.monotonic, sleep=self.sleep))
        return self


@pytest.fixture()
def quiet_air(monkeypatch):
    monkeypatch.setattr(dv, "_canon", lambda e: (e or "").strip().lower() or None)
    monkeypatch.setattr(dv, "_primary", lambda: ALEX)
    return _Clock().install(monkeypatch)


def test_a_quiet_pinned_device_that_beats_within_the_window_is_used(quiet_air, monkeypatch):
    calls = []

    def find(who, ref):
        calls.append(quiet_air.now)
        # quiet for the first 12s, then the heartbeat lands
        return dict(QUIET_AIR) if quiet_air.now < 12 else dict(AIR)

    monkeypatch.setattr(dv, "find_device", find)
    rt = dv.runtime_for(ALEX, device_id="paired-air", wait_secs=180)
    assert rt and rt["device_id"] == "paired-air" and rt["pinned"] is True
    assert 12 <= quiet_air.now < 180, "returned as soon as it was ready"
    assert len(calls) >= 3, "it polled"


def test_a_quiet_pinned_device_that_never_beats_returns_none_after_the_wait(quiet_air, monkeypatch):
    monkeypatch.setattr(dv, "find_device", lambda who, ref: dict(QUIET_AIR))
    assert dv.runtime_for(ALEX, device_id="paired-air", wait_secs=60) is None
    assert quiet_air.now == pytest.approx(60), "waited the whole window, no longer"


def test_no_wait_secs_means_no_wait(quiet_air, monkeypatch):
    monkeypatch.setattr(dv, "find_device", lambda who, ref: dict(QUIET_AIR))
    assert dv.runtime_for(ALEX, device_id="paired-air") is None
    assert quiet_air.sleeps == 0


def test_an_unpinned_run_never_waits(quiet_air, monkeypatch):
    monkeypatch.setattr(dv, "pick_device", lambda who: None)
    monkeypatch.setattr(dv, "find_device", lambda who, ref: dict(QUIET_AIR))
    assert dv.runtime_for(ALEX, wait_secs=180) is None
    assert quiet_air.sleeps == 0


def test_an_unknown_pinned_device_never_waits(quiet_air, monkeypatch):
    monkeypatch.setattr(dv, "find_device", lambda who, ref: None)
    assert dv.runtime_for(ALEX, device_id="thinkpad", wait_secs=180) is None
    assert quiet_air.sleeps == 0


def test_a_long_gone_or_tunnelless_pinned_device_never_waits(quiet_air, monkeypatch):
    gone = {**AIR, "online": False, "bridge_ready": False, "quiet": False,
            "cdp_url": None}
    monkeypatch.setattr(dv, "find_device", lambda who, ref: dict(gone))
    assert dv.runtime_for(ALEX, device_id="paired-air", wait_secs=180) is None
    no_tunnel = {**QUIET_AIR, "cdp_url": None}
    monkeypatch.setattr(dv, "find_device", lambda who, ref: dict(no_tunnel))
    assert dv.runtime_for(ALEX, device_id="paired-air", wait_secs=180) is None
    assert quiet_air.sleeps == 0


def test_the_wait_never_degrades_to_another_device(quiet_air, monkeypatch):
    monkeypatch.setattr(dv, "find_device", lambda who, ref: dict(QUIET_AIR))
    monkeypatch.setattr(dv, "pick_device", lambda who: dict(MINI))
    assert dv.runtime_for(ALEX, device_id="paired-air", wait_secs=30) is None


def test_open_bridge_waits_on_a_pin_and_says_how_long(two_macs, monkeypatch):
    from neo.domain import social_browser as sb
    seen = {}

    def fake_runtime_for(requester, device_id=None, wait_secs=0.0):
        seen["wait_secs"] = wait_secs
        return None

    clock = iter([100.0, 147.0])
    monkeypatch.setattr(dv, "runtime_for", fake_runtime_for)
    monkeypatch.setattr(sb, "time", types.SimpleNamespace(
        monotonic=lambda: next(clock)))
    with pytest.raises(sb.PinnedDeviceOffline) as e:
        sb.open_bridge(object(), requester=ALEX, device_id="paired-air")
    assert seen["wait_secs"] == dv.PINNED_WAIT_SECS > 0
    assert "after waiting 47s" in str(e.value)
    assert "MacBook Air" in str(e.value)


def test_open_bridge_pinned_wait_can_be_turned_off(two_macs, monkeypatch):
    from neo.domain import social_browser as sb
    seen = {}

    def fake_runtime_for(requester, device_id=None, wait_secs=0.0):
        seen["wait_secs"] = wait_secs
        return None

    monkeypatch.setattr(dv, "runtime_for", fake_runtime_for)
    with pytest.raises(sb.PinnedDeviceOffline) as e:
        sb.open_bridge(object(), requester=ALEX, device_id="paired-air",
                       pinned_wait_secs=0)
    assert seen["wait_secs"] == 0
    assert "did not wait" in str(e.value)


def test_open_bridge_unpinned_asks_for_no_wait(two_macs, monkeypatch):
    from neo.domain import social_browser as sb
    seen = {}

    def fake_runtime_for(requester, device_id=None, **kw):
        seen.update(kw, device_id=device_id)
        return None

    monkeypatch.setattr(dv, "runtime_for", fake_runtime_for)
    assert sb.open_bridge(object(), requester=ALEX) is None
    assert seen == {"device_id": None}


def test_pinned_wait_default_is_180_and_env_overridable(monkeypatch):
    monkeypatch.delenv("NEO_PINNED_DEVICE_WAIT_SECS", raising=False)
    monkeypatch.delenv("ECHO_PINNED_DEVICE_WAIT_SECS", raising=False)
    assert dv._int_setting("PINNED_DEVICE_WAIT_SECS", 180) == 180
    monkeypatch.setenv("NEO_PINNED_DEVICE_WAIT_SECS", "45")
    assert dv._int_setting("PINNED_DEVICE_WAIT_SECS", 180) == 45
    monkeypatch.setenv("NEO_PINNED_DEVICE_WAIT_SECS", "nonsense")
    assert dv._int_setting("PINNED_DEVICE_WAIT_SECS", 180) == 180
