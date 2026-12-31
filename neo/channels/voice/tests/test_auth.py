"""Unit tests for layered inbound-call authentication.

Run: pytest tests/test_auth.py -v
"""
import os

# Test config — set BEFORE importing auth so module-level constants take these values.
os.environ["TWILIO_AUTH_TOKEN"] = "test-token-123"
os.environ["VOICE_ALLOWED_CALLERS"] = "+15555550101,+19995550103"
os.environ["VOICE_STIR_REQUIRED"] = "true"
os.environ["VOICE_STIR_LEVELS"] = "A"
os.environ["VOICE_WS_SECRET"] = "ws-secret-abc"

import importlib

from neo.channels.voice import auth  # noqa: E402

importlib.reload(auth)

from twilio.request_validator import RequestValidator  # noqa: E402

VALIDATOR = RequestValidator("test-token-123")
URL = "https://example.com/twilio/voice"


# ---- L1: caller allowlist ---------------------------------------------------
def test_l1_allowed_e164():
    assert auth.is_caller_allowed("+15555550101") is True


def test_l1_allowed_normalized():
    assert auth.is_caller_allowed("5555550101") is True
    assert auth.is_caller_allowed("15555550101") is True
    assert auth.is_caller_allowed("(555) 555-0101") is True
    assert auth.is_caller_allowed("1-555-555-0101") is True


def test_l1_rejects_random():
    assert auth.is_caller_allowed("+19995550104") is False


def test_l1_rejects_empty():
    assert auth.is_caller_allowed(None) is False
    assert auth.is_caller_allowed("") is False


def test_l1_multiple_allowed_callers():
    assert auth.is_caller_allowed("+19995550103") is True


# ---- L2: Twilio signature ---------------------------------------------------
def test_l2_valid_signature():
    params = {"From": "+15555550101", "CallSid": "CAxxx"}
    sig = VALIDATOR.compute_signature(URL, params)
    assert auth.verify_twilio_signature(URL, params, sig) is True


def test_l2_invalid_signature():
    assert auth.verify_twilio_signature(URL, {"From": "+1"}, "bogus") is False
    assert auth.verify_twilio_signature(URL, {"From": "+1"}, "") is False


def test_l2_signature_url_mismatch():
    params = {"From": "+1"}
    sig = VALIDATOR.compute_signature(URL, params)
    assert auth.verify_twilio_signature(URL + "evil", params, sig) is False


# ---- L3: STIR/SHAKEN --------------------------------------------------------
def test_l3_attested_a():
    assert auth.is_stir_attested("TN-Validation-Passed-A") is True


def test_l3_rejects_b_when_a_only():
    assert auth.is_stir_attested("TN-Validation-Passed-B") is False


def test_l3_rejects_failed():
    assert auth.is_stir_attested("TN-Validation-Failed-A") is False


def test_l3_rejects_no_validation():
    assert auth.is_stir_attested("No-TN-Validation") is False


def test_l3_rejects_empty():
    assert auth.is_stir_attested(None) is False
    assert auth.is_stir_attested("") is False


# ---- L4: WS bearer token (per-call signed, short-TTL) -----------------------

def test_l4_mint_then_verify():
    """Round-trip: minted token validates."""
    tok = auth.mint_ws_token("CAtest123")
    assert auth.verify_ws_token(tok) is True


def test_l4_verify_with_call_sid_binding():
    """Token bound to call_sid CAtest123 only validates against that CallSid."""
    tok = auth.mint_ws_token("CAtest123")
    assert auth.verify_ws_token(tok, expected_call_sid="CAtest123") is True
    assert auth.verify_ws_token(tok, expected_call_sid="CAdifferent") is False


def test_l4_expired_token():
    """Token with negative TTL is already expired (deterministic)."""
    tok = auth.mint_ws_token("CAtest123", ttl_sec=-10)
    assert auth.verify_ws_token(tok) is False


def test_l4_malformed_token():
    """Random / wrong-shape tokens fail."""
    assert auth.verify_ws_token("not.even.signed") is False
    assert auth.verify_ws_token("missing.parts") is False
    assert auth.verify_ws_token("") is False
    assert auth.verify_ws_token(None) is False


def test_l4_tampered_signature():
    """Token where the sig has been altered fails constant-time comparison."""
    tok = auth.mint_ws_token("CAtest123")
    parts = tok.split(".")
    parts[2] = "0" * len(parts[2])
    bad = ".".join(parts)
    assert auth.verify_ws_token(bad) is False


def test_l4_prod_fails_closed_when_secret_missing():
    """Defense-in-depth: production with no VOICE_WS_SECRET refuses auth.

    Reproduces the swarm-review must-fix: 'L4 must fail closed in prod when
    VOICE_WS_SECRET is empty/missing/placeholder.'
    """
    saved_secret = auth.WS_SHARED_SECRET
    saved_dev = auth.VOICE_DEV_MODE
    try:
        auth.WS_SHARED_SECRET = ""
        auth.VOICE_DEV_MODE = False
        # mint_ws_token in prod with no secret raises rather than emit dev token.
        try:
            auth.mint_ws_token("CAtest123")
            assert False, "mint should have raised"
        except RuntimeError:
            pass
        # verify_ws_token in prod with no secret returns False for ANY input.
        assert auth.verify_ws_token("anything") is False
        assert auth.verify_ws_token("dev.CAtest123") is False
    finally:
        auth.WS_SHARED_SECRET = saved_secret
        auth.VOICE_DEV_MODE = saved_dev


def test_l4_prod_rejects_placeholder():
    """A placeholder secret like <SET-ME> must not authenticate."""
    saved = auth.WS_SHARED_SECRET
    saved_dev = auth.VOICE_DEV_MODE
    try:
        auth.WS_SHARED_SECRET = "<SET-ME>"
        auth.VOICE_DEV_MODE = False
        assert auth.verify_ws_token("anything") is False
    finally:
        auth.WS_SHARED_SECRET = saved
        auth.VOICE_DEV_MODE = saved_dev


def test_l4_dev_mode_accepts_unsigned():
    """VOICE_DEV_MODE=true allows 'dev.*' unsigned tokens for smoke tests."""
    saved = auth.WS_SHARED_SECRET
    saved_dev = auth.VOICE_DEV_MODE
    try:
        auth.WS_SHARED_SECRET = ""
        auth.VOICE_DEV_MODE = True
        tok = auth.mint_ws_token("CAtest123")
        assert tok.startswith("dev.")
        assert auth.verify_ws_token(tok) is True
    finally:
        auth.WS_SHARED_SECRET = saved
        auth.VOICE_DEV_MODE = saved_dev


# ---- Aggregate gate ---------------------------------------------------------
def _good_request():
    params = {"From": "+15555550101", "StirVerstat": "TN-Validation-Passed-A"}
    sig = VALIDATOR.compute_signature(URL, params)
    return URL, params, sig


def test_aggregate_passes_full_stack():
    url, params, sig = _good_request()
    ok, reason = auth.authenticate_inbound_call(
        request_url=url, form_params=params, signature_header=sig,
    )
    assert ok is True, reason


def test_aggregate_rejects_unknown_caller():
    params = {"From": "+19995550104", "StirVerstat": "TN-Validation-Passed-A"}
    sig = VALIDATOR.compute_signature(URL, params)
    ok, reason = auth.authenticate_inbound_call(
        request_url=URL, form_params=params, signature_header=sig,
    )
    assert ok is False
    assert "L1" in reason


def test_aggregate_rejects_failed_stir():
    params = {"From": "+15555550101", "StirVerstat": "TN-Validation-Failed-A"}
    sig = VALIDATOR.compute_signature(URL, params)
    ok, reason = auth.authenticate_inbound_call(
        request_url=URL, form_params=params, signature_header=sig,
    )
    assert ok is False
    assert "L3" in reason


def test_aggregate_rejects_bad_signature():
    params = {"From": "+15555550101", "StirVerstat": "TN-Validation-Passed-A"}
    ok, reason = auth.authenticate_inbound_call(
        request_url=URL, form_params=params, signature_header="bogus",
    )
    assert ok is False
    assert "L2" in reason
