"""Connecting is a SESSION with states, so something can come back to you.

``<a href>`` has no state, which is why a 2FA prompt could never reach the
user and why a method that turned out to be blocked was a dead end rather
than a fork. These pin the state machine that replaces it.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path


import pytest  # noqa: E402

from neo.web import connect_session as cs  # noqa: E402

OAUTH = {"type": "oauth", "rank": 0, "status": "unavailable",
         "label": "Salesforce API", "slug": "salesforce"}
BROWSER = {"type": "browser", "rank": 3, "status": "available",
           "label": "Browser sign-in", "slug": "salesforce_browser",
           "start_route": "/browser-session/salesforce"}


@pytest.fixture(autouse=True)
def _clean():
    cs._SESSIONS.clear()
    yield
    cs._SESSIONS.clear()


def _start(method=OAUTH, ladder=(OAUTH, BROWSER)):
    return cs.start(app_id="salesforce", app_name="Salesforce",
                    user="alex@example.com", ladder=list(ladder),
                    method=dict(method))


def test_a_session_is_one_persons_sign_in_attempt():
    """Another signed-in user must not be able to read or drive it."""
    s = _start()
    assert cs.get(s.id, user="ALEX@example.com") is not None  # case-insensitive
    assert cs.get(s.id, user="skyler@example.com") is None


def test_needs_human_carries_the_reason_not_a_separate_flow():
    s = _start(BROWSER)
    for reason in ("sign_in", "2fa", "captcha", "sso"):
        out = cs.note(s.id, "needs_human", reason=reason, message=f"m:{reason}")
        assert out.state == "needs_human" and out.reason == reason
    assert [e["reason"] for e in cs.get(s.id).events][-4:] == [
        "sign_in", "2fa", "captcha", "sso"]


def test_fallback_moves_down_the_ladder_automatically():
    """The user asked to connect an app, not to pick an auth strategy."""
    s = _start(OAUTH)
    assert s.next_method()["type"] == "browser"
    out = cs.fall_back(s.id)
    assert out.method["type"] == "browser"
    assert out.state == "picking_method"


def test_an_exhausted_ladder_fails_honestly():
    s = _start(BROWSER, ladder=(OAUTH, BROWSER))
    out = cs.fall_back(s.id)
    assert out.state == "failed" and out.reason == "no_method"
    assert "none of them is open to you" in out.message


def test_a_landed_connection_cannot_be_un_connected_by_a_late_frame():
    """The browser keeps emitting while it closes; a stale beat must not
    overwrite a connection that actually landed."""
    s = _start(BROWSER)
    cs.note(s.id, "connected", message="Salesforce is connected.")
    cs.note(s.id, "needs_human", reason="sign_in", message="stale")
    assert cs.get(s.id).state == "connected"


def test_an_unknown_state_is_a_programming_error_not_a_silent_no_op():
    s = _start()
    with pytest.raises(ValueError):
        cs.note(s.id, "almost_connected")


def test_abandoned_sessions_are_reaped():
    s = _start()
    cs._SESSIONS[s.id].updated = time.time() - cs.TTL_SECONDS - 1
    assert cs.get(s.id) is None


def test_the_payload_tells_the_wizard_what_to_render():
    s = _start(OAUTH)
    cs.note(s.id, "needs_human", reason="2fa", message="Enter the code")
    d = cs.get(s.id).as_dict()
    assert d["state"] == "needs_human" and d["reason"] == "2fa"
    assert d["terminal"] is False
    assert d["next_method"]["type"] == "browser"   # the fork is always visible
    assert d["ladder"][0]["type"] == "oauth"
