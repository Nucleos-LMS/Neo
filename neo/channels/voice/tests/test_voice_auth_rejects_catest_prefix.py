"""neo/channels/voice/auth.authenticate_inbound_call must reject synthetic
CAtest_* CallSids unless VOICE_TEST_MODE=1 is set.

Real failure being addressed (bugs/test-isolation-no-prod-leakage.md):,
the live phone agent service journal showed
`AUTHED inbound call: ... CallSid=CAtest_1779228717` lines while the
swarm pytest gate was running. Production Twilio never sends "CAtest_"
CallSids; only pytest fixtures do. Treating them like real calls let
test harnesses register live media sessions against the production
service. This L0 guard closes that.
"""
from __future__ import annotations

import importlib
import os

# Auth module reads env at import time; set the same values test_auth.py
# uses so the L2 signature check passes for the L0 / L1 / L3 unit slices.
os.environ["TWILIO_AUTH_TOKEN"] = "test-token-123"
os.environ["VOICE_ALLOWED_CALLERS"] = "+15555550101"
os.environ["VOICE_STIR_REQUIRED"] = "true"
os.environ["VOICE_STIR_LEVELS"] = "A"
os.environ["VOICE_WS_SECRET"] = "ws-secret-abc"

from neo.channels.voice import auth  # noqa: E402


def _signed(params: dict) -> tuple[str, dict, str]:
    """Compute a valid Twilio signature for params so L2 always passes."""
    from twilio.request_validator import RequestValidator
    url = "https://example.com/twilio/voice"
    validator = RequestValidator("test-token-123")
    sig = validator.compute_signature(url, params)
    return url, params, sig


def test_voice_auth_rejects_catest_prefix(monkeypatch):
    """CAtest_* CallSid with VOICE_TEST_MODE unset → rejection at L0."""
    monkeypatch.delenv("VOICE_TEST_MODE", raising=False)
    importlib.reload(auth)
    params = {
        "From": "+15555550101",
        "CallSid": "CAtest_1779228717",
        "StirVerstat": "TN-Validation-Passed-A",
    }
    url, params, sig = _signed(params)
    ok, reason = auth.authenticate_inbound_call(
        request_url=url, form_params=params, signature_header=sig,
    )
    assert ok is False, "CAtest_* CallSid must NOT authenticate in prod"
    assert "L0" in reason
    assert "CAtest_1779228717" in reason


def test_voice_auth_accepts_catest_when_test_mode_enabled(monkeypatch):
    """Same CallSid, but with VOICE_TEST_MODE=1 → passes."""
    monkeypatch.setenv("VOICE_TEST_MODE", "1")
    importlib.reload(auth)
    params = {
        "From": "+15555550101",
        "CallSid": "CAtest_1779228717",
        "StirVerstat": "TN-Validation-Passed-A",
    }
    url, params, sig = _signed(params)
    ok, reason = auth.authenticate_inbound_call(
        request_url=url, form_params=params, signature_header=sig,
    )
    assert ok is True, (
        f"CAtest_* CallSid must authenticate when VOICE_TEST_MODE=1 "
        f"(reason: {reason})"
    )


def test_voice_auth_accepts_real_call_sid(monkeypatch):
    """Real Twilio CallSid ("CA" + 32 hex) is unaffected by the L0 guard."""
    monkeypatch.delenv("VOICE_TEST_MODE", raising=False)
    importlib.reload(auth)
    params = {
        "From": "+15555550101",
        "CallSid": "CA1234567890abcdef1234567890abcdef",
        "StirVerstat": "TN-Validation-Passed-A",
    }
    url, params, sig = _signed(params)
    ok, reason = auth.authenticate_inbound_call(
        request_url=url, form_params=params, signature_header=sig,
    )
    assert ok is True, (
        f"Real Twilio CallSid must keep authenticating (reason: {reason})"
    )


def test_is_test_call_sid_predicate():
    """The public predicate covers the documented shapes and only those."""
    assert auth.is_test_call_sid("CAtest_1779228717") is True
    assert auth.is_test_call_sid("CAtest_") is True
    assert auth.is_test_call_sid("catest_lower") is True
    assert auth.is_test_call_sid("CA1234567890abcdef1234567890abcdef") is False
    assert auth.is_test_call_sid("") is False
    assert auth.is_test_call_sid(None) is False
