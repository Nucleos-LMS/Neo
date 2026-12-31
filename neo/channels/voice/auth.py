"""Inbound call authentication & authorization for the Pipecat voice agent.

Layered defense (in order; first failure rejects the call):

  L1  Caller-ID allowlist        From=<phone number> (the super admin only, by default)
  L2  Twilio signature validation HMAC of webhook URL+params with auth_token
                                  (proves request came from Twilio's infra,
                                  not a forged HTTP POST to our endpoint)
  L3  STIR/SHAKEN attestation     StirVerstat header must end in "-A"
                                  (carrier-validated; defeats caller-ID spoofing)
  L4  WebSocket bearer token      /ws?token=<short-TTL HMAC of CallSid+exp>
                                  (per-call signed token, defeats direct WS
                                  connection bypass AND log-replay attacks)

Deferred (later days):
  L5  SMS OTP for write ops       drafts, sends, calendar mutations
  L6  Voice biometric             ElevenLabs speaker verification on
                                  first user utterance

Capability gate: even after L1-L4 pass, voice is REDUCED-SCOPE by default
(read-only MCP). Full scope unlocks only after SMS confirmation (L5).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import time
from typing import Mapping

from twilio.request_validator import RequestValidator  # type: ignore

log = logging.getLogger("voice_auth")


# ---- Config -----------------------------------------------------------------
ALLOWED_CALLERS: set[str] = {
    n.strip()
    for n in __import__("neo.core.org_config", fromlist=["env_or"]).env_or(
        "voice_allowed_callers", "VOICE_ALLOWED_CALLERS").split(",")
    if n.strip()
}
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
WS_SHARED_SECRET = os.environ.get("VOICE_WS_SECRET", "")
# STIR/SHAKEN gate. Default OFF until verified that Twilio actually delivers
# StirVerstat for this number+region — otherwise we'll reject every legitimate
# call. Confirm via `gh stir-test` or by inspecting an inbound webhook log,
# THEN flip VOICE_STIR_REQUIRED=true.
STIR_REQUIRED = os.environ.get("VOICE_STIR_REQUIRED", "false").lower() == "true"
# StirVerstat values: TN-Validation-Passed-A, -B, -C, -Failed-*
STIR_ACCEPT_LEVELS = set(
    os.environ.get("VOICE_STIR_LEVELS", "A").upper().split(",")
)
# Dev mode opt-in. Required to skip WS auth or run without secrets.
# Production deployments MUST NOT set this; absence is fail-closed.
VOICE_DEV_MODE = os.environ.get("VOICE_DEV_MODE", "false").lower() == "true"
# Test-mode opt-in (bugs/test-isolation-no-prod-leakage.md). When unset
# (production default), the /twilio/voice gate rejects synthetic
# `CAtest_*` call SIDs that pytest harnesses generate — those should
# never reach the live voice service. CI and local test runs flip this
# to "1" to allow CAtest_* SIDs through, but production never has it.
VOICE_TEST_MODE = os.environ.get("VOICE_TEST_MODE", "").strip() == "1"
# WS token TTL: per-call signed token expires after this many seconds.
# Twilio establishes the Media Stream within 1-3s of TwiML; 60s is
# generous but keeps the replay window short.
WS_TOKEN_TTL_SEC = int(os.environ.get("VOICE_WS_TOKEN_TTL", "60"))
# Trusted proxy gate. When false, ignore X-Forwarded-* headers and use the
# raw request URL. When true, honor them (cloudflared / nginx in front).
TRUSTED_PROXY = os.environ.get("TRUSTED_PROXY", "false").lower() == "true"
# Public URL pin for L2 signature reconstruction. If set, this overrides
# the proxy headers entirely — most defense-in-depth option.
VOICE_PUBLIC_URL = os.environ.get("VOICE_PUBLIC_URL", "").rstrip("/")


def is_prod() -> bool:
    """Return True iff we should refuse fail-open behaviors. Single source
    of truth for the dev/prod switch."""
    return not VOICE_DEV_MODE


# ---- L2: Twilio signature ---------------------------------------------------
def verify_twilio_signature(
    request_url: str,
    form_params: Mapping[str, str],
    signature_header: str,
) -> bool:
    """Verify HMAC-SHA1 signature Twilio sends in X-Twilio-Signature.

    Args:
        request_url: full canonical URL Twilio called (https://host/path).
        form_params: parsed form-encoded POST body.
        signature_header: value of X-Twilio-Signature header.

    Returns True if the signature matches Twilio's auth_token-derived hash.
    """
    if not TWILIO_AUTH_TOKEN:
        log.error("TWILIO_AUTH_TOKEN not set; cannot validate signatures")
        return False
    if not signature_header:
        return False
    validator = RequestValidator(TWILIO_AUTH_TOKEN)
    return validator.validate(request_url, dict(form_params), signature_header)


# ---- L1: caller allowlist ---------------------------------------------------
def is_caller_allowed(from_number: str | None) -> bool:
    if not from_number:
        return False
    n = _normalize_number(from_number)
    return n in {_normalize_number(x) for x in ALLOWED_CALLERS}


def _normalize_number(n: str) -> str:
    """Normalize a phone number to E.164 ('<phone number>'). Tolerates '1-555-...',
    '(555) 555-0100', etc."""
    digits = re.sub(r"\D", "", n)
    if len(digits) == 10:
        digits = "1" + digits  # assume US
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    if n.startswith("+"):
        return "+" + digits
    return n  # give up; caller comparison will fail if it doesn't match


# ---- L3: STIR/SHAKEN --------------------------------------------------------
def is_stir_attested(stir_verstat: str | None) -> bool:
    """Return True if the STIR/SHAKEN attestation level is acceptable.

    Twilio passes StirVerstat in the webhook params. Format:
      TN-Validation-Passed-A  (full carrier attestation — defeats spoofing)
      TN-Validation-Passed-B  (partial)
      TN-Validation-Passed-C  (gateway only — weak)
      TN-Validation-Failed-*  (rejected by carrier validation)
      No-TN-Validation        (carrier didn't validate)

    Default config requires "-A" (highest). Override via VOICE_STIR_LEVELS=A,B.
    """
    if not STIR_REQUIRED:
        return True
    if not stir_verstat:
        return False
    s = stir_verstat.strip().upper()
    if "FAILED" in s or "NO-TN" in s:
        return False
    # Match the trailing letter
    m = re.search(r"-([A-Z])$", s)
    if not m:
        return False
    return m.group(1) in STIR_ACCEPT_LEVELS


# ---- L4: WebSocket auth (per-call short-TTL signed tokens) ------------------

def mint_ws_token(call_sid: str, ttl_sec: int | None = None) -> str:
    """Generate a per-call signed token for the TwiML <Stream url=?token=>.

    Format: <call_sid>.<exp_unix>.<hmac_sha256>
    The token is short-TTL (default 60s) and bound to call_sid so a leaked
    token from Twilio logs cannot be replayed against a different call.
    """
    if not WS_SHARED_SECRET:
        if is_prod():
            raise RuntimeError(
                "VOICE_WS_SECRET is unset in production. "
                "Set it or enable VOICE_DEV_MODE=true (NEVER in prod)."
            )
        log.warning("VOICE_WS_SECRET unset — using dev-mode unsigned token")
        return f"dev.{call_sid}"
    ttl = ttl_sec or WS_TOKEN_TTL_SEC
    exp = int(time.time()) + ttl
    payload = f"{call_sid}.{exp}".encode()
    sig = hmac.new(WS_SHARED_SECRET.encode(), payload, hashlib.sha256).hexdigest()
    return f"{call_sid}.{exp}.{sig}"


def verify_ws_token(token: str | None, expected_call_sid: str | None = None) -> bool:
    """Validate a per-call WS token.

    In production (default), refuses to authenticate when:
      - VOICE_WS_SECRET is unset/missing/placeholder (fails CLOSED)
      - token is missing or malformed
      - token has expired
      - signature mismatches
      - call_sid in token doesn't match the live call's CallSid
        (only enforced if expected_call_sid is provided; pipeline gets
        the real CallSid from Twilio's start frame)

    Dev-mode (VOICE_DEV_MODE=true) accepts unsigned 'dev.*' tokens for
    smoke tests — never use in prod.
    """
    if not WS_SHARED_SECRET or WS_SHARED_SECRET in ("<SET-ME>", "set-me", "SET-ME"):
        if is_prod():
            log.error("VOICE_WS_SECRET unset/placeholder in prod — refusing WS auth")
            return False
        log.warning("DEV-MODE: WS auth degraded (set VOICE_WS_SECRET for prod)")
        return token is not None and token.startswith("dev.")
    if not token:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    call_sid, exp_str, sig = parts
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    # Expiry check
    if time.time() > exp:
        log.info("WS token expired (call_sid=%s, exp=%d)", call_sid[:12], exp)
        return False
    # Signature check (constant-time)
    payload = f"{call_sid}.{exp}".encode()
    expected_sig = hmac.new(WS_SHARED_SECRET.encode(), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return False
    # Bind to live CallSid if caller provided it (defense against reuse).
    if expected_call_sid and expected_call_sid != call_sid:
        log.warning(
            "WS token call_sid mismatch: token=%s vs live=%s",
            call_sid[:12], expected_call_sid[:12],
        )
        return False
    return True


# Synthetic CallSids used by pytest fixtures. Real Twilio CallSids are
# "CA" + 32 lowercase hex chars (no underscore). The "CAtest_" shape only
# comes from internal harnesses — the production /twilio/voice endpoint
# should never honor it.
_TEST_CALL_SID_RE = re.compile(r"^CAtest_", re.IGNORECASE)


def is_test_call_sid(call_sid: str | None) -> bool:
    """True when `call_sid` is the synthetic `CAtest_*` shape used by
    pytest harnesses. Production never sees this shape from real Twilio."""
    if not call_sid or not isinstance(call_sid, str):
        return False
    return bool(_TEST_CALL_SID_RE.match(call_sid))


# ---- Aggregate gate ---------------------------------------------------------
def authenticate_inbound_call(
    *,
    request_url: str,
    form_params: Mapping[str, str],
    signature_header: str,
) -> tuple[bool, str]:
    """Run L0-L3 gates against a Twilio /twilio/voice POST. Returns (ok, reason).

    Twilio sets Direction to 'inbound' for someone calling us, and to
    'outbound-api' / 'outbound-dial' for calls we initiated via the REST API
    or TwiML <Dial>. For outbound calls we already trust them — we placed
    them — so L1 (caller allowlist) and L3 (STIR/SHAKEN) only apply to
    inbound. L2 (Twilio signature) always applies — it proves the request
    came from Twilio's infrastructure.

    L0 — synthetic-CallSid guard (bugs/test-isolation-no-prod-leakage.md).
    Real Twilio CallSids are "CA" + 32 hex chars; the "CAtest_" shape is
    pytest-only. Reject those unless VOICE_TEST_MODE=1 is set in the
    service environment (production never sets it). Runs FIRST so the
    test-mode gate is honored even when a future swarm run happens to
    spoof a valid signature.
    """
    call_sid = form_params.get("CallSid")
    if is_test_call_sid(call_sid) and not VOICE_TEST_MODE:
        return False, f"L0: synthetic test CallSid {call_sid!r} (VOICE_TEST_MODE unset)"

    # L2 first — if signature fails, we can't trust the rest of the form data.
    if not verify_twilio_signature(request_url, form_params, signature_header):
        return False, "L2: invalid Twilio signature"

    direction = (form_params.get("Direction") or "inbound").lower()
    is_outbound = direction.startswith("outbound")

    if not is_outbound:
        # L1 — caller allowlist (inbound only)
        from_n = form_params.get("From")
        if not is_caller_allowed(from_n):
            return False, f"L1: caller {from_n!r} not on allowlist"
        # L3 — STIR/SHAKEN (inbound only; outbound calls we placed don't have StirVerstat)
        stir = form_params.get("StirVerstat")
        if not is_stir_attested(stir):
            return False, f"L3: STIR/SHAKEN not attested (stir={stir!r})"
    else:
        # Outbound: also verify the To number is in our allowlist so we can't
        # accidentally dial random numbers via this endpoint. To = the party
        # we're calling.
        to_n = form_params.get("To")
        if not is_caller_allowed(to_n):
            return False, f"L1-out: callee {to_n!r} not on allowlist"

    return True, "ok"
