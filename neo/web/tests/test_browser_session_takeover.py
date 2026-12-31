"""Two live browser windows of the SAME person must not evict each other.

Someone opens one browser card on a phone while their computer still has a
different one open. Both streams are gated by one process-wide semaphore, and
the takeover rule used to be "same requester wins" with no regard for WHICH
window. So the phone closed the computer's socket and took the slot, the
computer's client auto-reconnected and closed the phone's, and the two traded
it every couple of seconds — forever, because the client resets its backoff on
every successful open. On screen it read "Connection dropped. Reconnecting…"
on a blank canvas.

Each eviction also raced the loser's ``_attach``, so the journal filled with
``RuntimeError: Cannot call "send" once a close message has been sent`` —
noise that hid any real failure.

The rule is now: the same person reopening the SAME site takes the slot back
(the reconnect the feature exists for); a DIFFERENT site only displaces an
incumbent that looks abandoned, so one dead socket cannot strand every other
site for good.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from starlette.websockets import WebSocketState

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT.parent))

from neo.web.routes import browser_session as bs  # noqa: E402

_JS = (_ROOT.parents[1] / "neo" / "web" / "static" / "browser_session.js").read_text()


class _FakeWS:
    def __init__(self, connected: bool = True) -> None:
        self.application_state = (
            WebSocketState.CONNECTED if connected else WebSocketState.DISCONNECTED
        )


@pytest.fixture(autouse=True)
def _restore_live():
    before = dict(bs._LIVE)
    yield
    bs._LIVE.clear()
    bs._LIVE.update(before)


def _hold(user: str, platform: str, *, connected: bool = True, age: float = 0.0):
    """Put a session in the gate-holder slot, beating `age` seconds ago."""
    import time
    bs._LIVE.update(user=user, ws=_FakeWS(connected), platform=platform,
                    beat=time.monotonic() - age)


# --- the bug itself ------------------------------------------------------

def test_other_platform_same_user_does_not_take_over():
    """The exact loop: phone on amazon must not evict the Mac on linkedin."""
    _hold("alex@example.com", "linkedin_billing")
    assert bs._may_take_over("alex@example.com", "amazon") is False


def test_neither_side_can_evict_the_other():
    """Symmetry — otherwise the loop just runs the other direction."""
    _hold("alex@example.com", "amazon")
    assert bs._may_take_over("alex@example.com", "linkedin_billing") is False


# --- the feature that must survive --------------------------------------

def test_same_user_same_platform_takes_the_slot_back():
    """Reconnecting to your own in-flight sign-in still wins."""
    _hold("alex@example.com", "amazon")
    assert bs._may_take_over("alex@example.com", "amazon") is True


def test_a_different_person_never_takes_over():
    _hold("alex@example.com", "amazon")
    assert bs._may_take_over("finley@example.com", "amazon") is False


def test_anonymous_never_takes_over():
    _hold("alex@example.com", "amazon")
    assert bs._may_take_over(None, "amazon") is False
    assert bs._may_take_over("", "amazon") is False


# --- the safety valve ----------------------------------------------------

def test_abandoned_incumbent_is_displaced_by_another_platform():
    """One dead socket must not strand every other site for good."""
    _hold("alex@example.com", "linkedin_billing",
          age=bs._ABANDONED_SECS + 5)
    assert bs._may_take_over("alex@example.com", "amazon") is True


def test_disconnected_socket_counts_as_abandoned():
    _hold("alex@example.com", "linkedin_billing", connected=False)
    assert bs._incumbent_abandoned() is True
    assert bs._may_take_over("alex@example.com", "amazon") is True


def test_a_fresh_beat_is_not_abandoned():
    _hold("alex@example.com", "amazon")
    assert bs._incumbent_abandoned() is False


def test_empty_slot_is_abandoned():
    bs._LIVE.update(user=None, ws=None, platform=None, beat=0.0)
    assert bs._incumbent_abandoned() is True
    assert bs._may_take_over("alex@example.com", "amazon") is False


def test_beat_refreshes_liveness():
    _hold("alex@example.com", "amazon", age=bs._ABANDONED_SECS + 5)
    assert bs._incumbent_abandoned() is True
    bs._beat()
    assert bs._incumbent_abandoned() is False


def test_idle_window_outlives_one_ping_interval():
    """The client pings every 10s; the threshold must be comfortably above
    it, or a session nobody is touching gets evicted between beats."""
    assert bs._ABANDONED_SECS >= 30


# --- the refusal has to be actionable ------------------------------------

def test_busy_refusal_names_the_holder_and_stops_the_retry():
    # Scoped to the WEBSOCKET HANDLER's refusal. There is now a second busy
    # payload (the bridge-fallback one in _take_gate_late), and keying off
    # the first `"t": "busy"` in the file silently moved this assertion onto
    # it when that was added.
    src = (_ROOT / "routes" / "browser_session.py").read_text()
    handler = src[src.index("async def browser_session_ws("):]
    i = handler.index('"t": "busy"')
    blob = handler[i - 1400:i + 300]
    assert '"retry": False' in blob, "a terminal refusal must tell the client to stop"
    assert "other_label" in blob, "the refusal must name the window to close"
    assert "can_take_over" in blob, "the refusal must offer the way out"


# --- client side ---------------------------------------------------------

def test_client_pings_so_an_idle_session_stays_live():
    assert 't: "ping"' in _JS
    assert "pingTimer = setInterval" in _JS


def test_client_stops_retrying_on_a_terminal_busy():
    i = _JS.index('msg.t === "busy"')
    blob = _JS[i:i + 900]
    assert "msg.retry === false" in blob
    assert "stopped = true" in blob


def test_stopped_suppresses_the_reconnect_loop():
    i = _JS.index("function scheduleReconnect")
    blob = _JS[i:i + 200]
    assert "stopped" in blob, "scheduleReconnect must honour the stop flag"


def test_reload_button_reconnects_when_the_socket_is_down():
    i = _JS.index('reloadBtn.addEventListener')
    blob = _JS[i:i + 600]
    assert "connect()" in blob
    assert "stopped = false" in blob


def test_ping_is_not_mistaken_for_input():
    src = (_ROOT / "routes" / "browser_session.py").read_text()
    i = src.index("async def recv_input")
    blob = src[i:i + 900]
    assert 't == "ping"' in blob
    assert "_beat()" in blob


# --- the way OUT of a refusal (same day, next failure) --------
#
# Scoping automatic takeover to the same site killed the loop and replaced it
# with a dead end: the refusal said "close that window", the window was a
# linkedin_billing tab on another device, and the 10s heartbeat added in the
# same change keeps an idle one looking alive forever — so the abandoned
# valve never fires. Alex sat behind his own window with nothing to tap. A
# deliberate tap is now allowed to take the slot; nothing automatic is.

def test_a_tap_takes_the_slot_from_your_own_other_window():
    _hold("alex@example.com", "linkedin_billing")
    assert bs._may_take_over("alex@example.com", "amazon") is False
    assert bs._may_take_over("alex@example.com", "amazon", consented=True) is True


def test_consent_never_reaches_across_users():
    """The override is "take MY other window", not "take anyone's"."""
    _hold("finley@example.com", "linkedin_billing")
    assert bs._may_take_over("alex@example.com", "amazon", consented=True) is False


def test_consent_still_needs_a_live_incumbent_to_be_meaningful():
    bs._LIVE.update(user="alex@example.com", ws=None, platform=None, beat=0.0)
    assert bs._may_take_over("alex@example.com", "amazon", consented=True) is False


def test_only_a_tap_sets_the_takeover_flag_and_it_is_spent_once():
    """If a RECONNECT could carry takeover=1, the loop comes straight back:
    two clients would each take the slot on every retry. The flag is set in
    the button handler alone and cleared the moment it is put on the URL."""
    assert 'takeover = true;' in _JS
    assert _JS.count("takeover = true;") == 1
    assert 'if (takeover) { qs.push("takeover=1"); takeover = false; }' in _JS
    # and the button only exists when the server says the holder is yours
    assert "msg.can_take_over" in _JS


# --- a window on YOUR machine does not spend the server's budget ----------
#
# The slot rations Chromiums launched by THIS process. A desktop-bridge run
# launches none — it drives the Chrome already open on the user's Mac — so
# gating it refused a window to protect a budget it never spent.

def test_a_bridge_run_needs_no_server_slot(monkeypatch):
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: {"label": "Owners-Mac-mini.local"})
    assert bs._needs_server_browser("alex@example.com", "auto") is False


def test_a_pinned_vps_runtime_always_needs_the_slot(monkeypatch):
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: {"label": "Owners-Mac-mini.local"})
    for pinned in ("vps", "cloud", "server"):
        assert bs._needs_server_browser("alex@example.com", pinned) is True


def test_no_reachable_device_means_the_server_browser(monkeypatch):
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    assert bs._needs_server_browser("alex@example.com", "auto") is True


def test_an_unknowable_device_lookup_fails_closed(monkeypatch):
    """Guessing "no slot needed" here would let an unbounded number of server
    Chromiums launch. Assume it costs one."""
    def _boom(r, rt="auto", **_k):
        raise RuntimeError("devices.json unreadable")
    monkeypatch.setattr(bs, "_device_for", _boom)
    assert bs._needs_server_browser("alex@example.com", "auto") is True


def test_the_bridge_fallback_still_settles_up_before_launching_chromium():
    """The exemption is only honest if the fallback path takes the gate."""
    src = (_ROOT / "routes" / "browser_session.py").read_text()
    fallback = src[src.index("if browser is None:"):]
    assert "_take_gate_late" in fallback[:600]
