"""First-run wizard API (``/setup``) — Neo onboarding, workstream D.

A fresh instance has no administrator. The installer (workstream B) mints a
random one-time token, stores ONLY its sha256 hex in ``$NEO_SETUP_TOKEN_FILE``
(default ``$NEO_DATA/setup-token.sha256``) and prints
``<base>/setup?token=<raw>``. This module is the other half:

  * ``GET  /setup``                      -> the SPA's wizard screen
                                            (``/app/setup?token=...``)
  * ``GET  /api/first-run/status``       open?  token valid?  defaults
  * ``POST /api/first-run/verify-setup-code``  terminal code -> proof
  * ``POST /api/first-run/admin-email``  pin the admin address ONCE (only when
                                            the installer's prefill had none)
  * ``POST /api/first-run/send-code``    mail a 6-digit code to that address
  * ``POST /api/first-run/verify-code``  code -> one-time verification nonce
  * ``POST /api/first-run/resend-link``  an expired link asks for a new one
  * ``POST /api/first-run/complete``     one validated submit of every step

TWO HALVES, TWO CHANNELS (split code). The installer
asks only for the admin's email and MAILS the setup link
(``neo/core/setup_link.py``); the terminal that ran it shows a one-time SETUP
CODE (``K7QM-4MX``) that never leaves that terminal. Whoever carries the mail
therefore holds only half. For such a link (``split_required``):

  * ``status`` says only ``setup_code_required`` until the code is proven: no
    defaults, no prefill, no masked address;
  * ``verify-setup-code`` checks the code (constant time, ``ADDR_LIMITER``
    per client, ``CODE_MAX_ATTEMPTS`` per code, then the code and link are
    burned until root runs ``neo-setup resend``) and returns a short-lived
    proof bound to this token and this code;
  * every other endpoint that reads the prefill or completes setup requires
    that proof in the ``X-Neo-Setup-Proof`` header (``_gate``);
  * a link minted before codes existed has no code to prove: it FAILS
    CLOSED (``setup_code_missing``; the operator runs ``sudo neo-setup
    resend``).

A link shown in a terminal (``neo-setup send --print``, the legacy installer
output) already put both halves in one place, so it keeps the EMAILED-code
step instead: ``complete`` needs the nonce from a 6-digit code mailed to the
address the SERVER fixed (``neo/core/setup_code.py``, ``setup_mail.py``).
A server with no mail path holds that code for the operator instead
(``sudo neo-setup show-code``; ``setup_code.CONSOLE_GUIDANCE``), so a
self-hosted box can finish setup without turning the factor off.
``NEO_SETUP_EMAIL_CODE=off`` (air-gapped installs only) turns off that
code entirely; it never turns off the terminal code.

Either way the admin address is pinned server-side by the installer's
prefill and ``complete`` always uses it (``body.admin_email`` is ignored).
The link expires after 24h; the holder of an expired emailed link may ask
for a fresh one (``resend-link``), which goes only to the pinned address and
keeps the same setup code.

Reachable ONLY while no admin exists AND only with the installer's token.
Once the first admin exists the wizard is closed for good (403
``setup_closed``), the token file is deleted, and every later change goes
through ``/api/org/config`` as a signed-in super admin.

The wizard writes org settings (org_kv) only — plus the three things that are
not settings: the admin's users row, the admin's password, and the AI
credentials, which go through the EXISTING write-only paths (the seat-token
store behind ``POST /api/settings/seat`` and the SECRET_CARD creds-file
writer) and are never returned.
"""
from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

_REPO = str(Path(__file__).resolve().parents[3])
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from neo.core import org_config, passwords  # noqa: E402
from neo.core import setup_code  # noqa: E402
from neo.core import setup_link  # noqa: E402

router = APIRouter()
log = logging.getLogger("neo.web.first_run")

_ADMIN_ROLES = ("super_admin", "owner")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Settings the wizard may write, beyond the ones it derives itself.
WIZARD_KEYS = (
    "org_name", "org_kind",
    "auth_password_enabled", "auth_google_enabled", "auth_microsoft_enabled",
    "ai_billing_policy",
    "access_mode", "public_base_url",
    "update_mode", "update_channel", "update_window",
    "share_usage_stats", "allow_neo_mods",
)


def _store(request: Request):
    return getattr(request.app.state, "store", None)


def _base(store):
    return getattr(store, "_base", store)


def token_file() -> Path:
    explicit = os.environ.get("NEO_SETUP_TOKEN_FILE")
    if explicit:
        return Path(explicit)
    from neo.core import paths
    return Path(paths.data()) / "setup-token.sha256"


# Answers the installer collected in the terminal (neo/install/install.sh
# asks them before it starts). Prefills ONLY: the wizard still shows every
# field and the admin confirms or corrects it; nothing here is trusted as a
# setting until /api/first-run/complete validates the whole form. Never holds
# a secret (password and Claude token are typed in the browser, never into a
# terminal or an ssh session's scrollback).
PREFILL_KEYS = ("org_name", "org_kind", "access_mode", "public_base_url",
                "admin_email", "admin_name", "timezone")


def prefill_file() -> Path:
    explicit = os.environ.get("NEO_SETUP_PREFILL_FILE")
    if explicit:
        return Path(explicit)
    return token_file().parent / "setup-prefill.json"


def read_prefill() -> dict:
    """The installer's answers, filtered to PREFILL_KEYS strings. {} on any
    problem — a broken prefill must never block the wizard."""
    import json
    try:
        raw = json.loads(prefill_file().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: str(raw[k]).strip()[:200] for k in PREFILL_KEYS
            if isinstance(raw.get(k), str) and str(raw[k]).strip()}


def _admin_exists(store) -> bool:
    try:
        return any((u.get("role") or "").lower() in _ADMIN_ROLES
                   for u in (_base(store).list_users() or []))
    except Exception:  # noqa: BLE001 — can't tell: treat as closed (fail safe)
        return True


def setup_open(store=None) -> bool:
    """True while this instance has no administrator and was never set up.

    Fails CLOSED: an unreadable users table or settings reads as 'set up'."""
    try:
        if org_config.get("setup_completed", db=store):
            return False
    except Exception:  # noqa: BLE001
        return False
    return not _admin_exists(store)


def token_state(raw: str | None) -> str:
    """"ok" | "expired" | "bad": constant-time compare of sha256(raw) against
    the installer's file, then the link's 24h expiry (setup-link.json). A
    meta file that exists but cannot be read FAILS CLOSED ("bad")."""
    return setup_link.token_state(token_file(), raw)


def check_token(raw: str | None) -> bool:
    return token_state(raw) == "ok"


def split_required() -> bool:
    """The current link was emailed: its other half is the terminal's code."""
    return setup_link.split_required(token_file())


def code_required() -> bool:
    """The EMAILED code is the second factor for a link that was shown in a
    terminal (both halves already sit there). An emailed link's second factor
    is the terminal's setup code instead (``split_required``)."""
    return setup_code.required() and not split_required()


PROOF_HEADER = "X-Neo-Setup-Proof"


def _proof_ok(request: Request) -> bool:
    return setup_link.check_proof(token_file(), request.headers.get(PROOF_HEADER))


def _split_refusal(state: str) -> JSONResponse | None:
    if state == "missing":
        return JSONResponse({"error": "setup_code_missing",
                             "detail": "This setup link was issued before setup codes existed. "
                                       "On the server, run sudo neo-setup resend for a new link "
                                       "and code."}, status_code=403)
    if state == "burned":
        return JSONResponse({"error": "setup_code_burned",
                             "detail": setup_link.BURNED_DETAIL}, status_code=403)
    return None


def _split_state() -> str:
    """"ok" | "missing" | "burned" | "unreadable" for an emailed link."""
    try:
        return setup_link.code_state(token_file())
    except setup_link.SetupLinkError:
        return "unreadable"


def pinned_admin_email() -> str:
    """The admin address the installer pinned (prefill). /setup cannot change it."""
    e = read_prefill().get("admin_email", "").strip().lower()
    return e if _EMAIL_RE.match(e) and setup_code.valid_email(e) else ""


def _addr_key(request: Request) -> str:
    from .password_auth import _client_addr
    return f"setup:{_client_addr(request)}"


def _gate(request: Request, token: str | None, *, need_proof: bool = True):
    """None when the caller may use the wizard, else the refusal. For an
    emailed link that includes the terminal code's proof (``need_proof``),
    so nothing past the code step answers to the link alone."""
    if not setup_open(_store(request)):
        return JSONResponse({"error": "setup_closed",
                             "detail": "This instance already has an administrator."},
                            status_code=403)
    key = _addr_key(request)
    if passwords.ADDR_LIMITER.blocked(key):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    state = token_state(token)
    if state == "expired":
        # Only the holder of the REAL token ever sees this answer.
        return JSONResponse({"error": "setup_link_expired",
                             "detail": "This setup link has expired. Ask for a new one "
                                       "(it goes to the administrator email)."},
                            status_code=403)
    if state != "ok":
        passwords.ADDR_LIMITER.fail(key)
        return JSONResponse({"error": "bad_setup_token",
                             "detail": "Open the setup link the installer gave you."},
                            status_code=403)
    if split_required():
        cs = _split_state()
        if cs == "unreadable":
            return JSONResponse({"error": "state_unreadable",
                                 "detail": "Setup state on the server is unreadable. On the "
                                           "server, run sudo neo-setup resend."}, status_code=503)
        refusal = _split_refusal(cs)
        if refusal is not None:
            return refusal
        if need_proof and not _proof_ok(request):
            return JSONResponse({"error": "setup_code_required",
                                 "detail": "Enter the setup code shown in your terminal first."},
                                status_code=403)
    return None


def _state_dir() -> Path:
    """Second-factor state lives beside the token (same dir, same lifetime)."""
    return token_file().parent


def _admin_address() -> tuple[str, str]:
    """(address, source) for THIS setup token. Raises SetupCodeError."""
    tsha = setup_code.token_digest(token_file())
    return setup_code.admin_email(_state_dir(), tsha, read_prefill().get("admin_email", ""))


def _code_err(e: "setup_code.SetupCodeError") -> JSONResponse:
    headers = {}
    if e.extra.get("retry_after"):
        headers["Retry-After"] = str(e.extra["retry_after"])
    return JSONResponse(e.body(), status_code=e.status, headers=headers or None)


async def _json_body(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return None
    return body if isinstance(body, dict) else None


def email_status() -> dict:
    """What the wizard's first step needs. Only called behind a valid token."""
    from neo.core import setup_mail
    out: dict = {"email_code_required": code_required()}
    if not out["email_code_required"]:
        return out
    try:
        tsha = setup_code.token_digest(token_file())
        addr, source = setup_code.admin_email(
            _state_dir(), tsha, read_prefill().get("admin_email", ""))
        out.update({
            "masked_email": setup_code.mask_email(addr),
            "email_source": source,            # installer | pinned | ""
            "needs_email": not addr,
            "email_verified": bool(addr) and setup_code.is_verified(_state_dir(), tsha, addr),
            "resend_in": setup_code.resend_in(_state_dir(), tsha),
        })
    except setup_code.SetupCodeError as e:
        out.update({"state_error": e.code, "state_error_detail": e.detail})
    m = setup_mail.method()
    if m is None and setup_code.console_allowed():
        out["delivery"] = {"available": True, "method": "console",
                           "guidance": setup_code.CONSOLE_GUIDANCE}
        return out
    out["delivery"] = {"available": m is not None, "method": m}
    if m is None:
        out["delivery"]["guidance"] = setup_mail.NO_DELIVERY_GUIDANCE
    return out


def request_origin(request: Request) -> str:
    """scheme://host the caller used (proxy headers are applied by uvicorn
    when it trusts the proxy). Only ever a PREFILL the admin confirms."""
    try:
        return str(request.base_url).rstrip("/")
    except Exception:  # noqa: BLE001 — no suggestion beats a wrong one
        return ""


def public_url_problem(v: str) -> str | None:
    """Why a /setup public_base_url is unusable, else None. Required: every
    link Neo mails or posts (approval cards, sign-in, invites) is built on it."""
    from urllib.parse import urlsplit
    v = (v or "").strip()
    if not v:
        return ("the public address is required: the https:// address people "
                "open this instance at (e.g. https://neo.example.org)")
    try:
        u = urlsplit(v)
    except ValueError:
        return "that is not a valid web address"
    if u.scheme not in ("https", "http") or not u.hostname:
        return "use the full address, starting with https://"
    if u.query or u.fragment or u.username or u.password:
        return "just the address: no ?query, #fragment or user@ part"
    return None


@router.get("/setup")
def setup_entry(request: Request):
    """The installer's printed link. Hands off to the SPA's wizard route,
    keeping the token in the query (the SPA posts it back)."""
    tok = request.query_params.get("token") or ""
    if not setup_open(_store(request)):
        return RedirectResponse("/login", status_code=302)
    from urllib.parse import quote
    return RedirectResponse(f"/app/setup?token={quote(tok)}", status_code=302)


@router.get("/api/first-run/status")
def first_run_status(request: Request, token: str = ""):
    store = _store(request)
    is_open = setup_open(store)
    out = {"open": is_open, "token_valid": False}
    if not is_open:
        return out
    state = token_state(token)
    out["token_valid"] = state == "ok"
    if state == "expired":
        out["token_expired"] = True     # only ever said to the real token's holder
    if out["token_valid"] and split_required():
        # The emailed half alone learns nothing more than "now the code".
        out["setup_code_required"] = True
        cs = _split_state()
        out["setup_code_state"] = cs
        out["setup_code_verified"] = cs == "ok" and _proof_ok(request)
        if not out["setup_code_verified"]:
            return out
    if out["token_valid"]:
        from .org_config import sign_in_methods
        out["defaults"] = {k: org_config.get(k, db=store) for k in WIZARD_KEYS}
        pre = read_prefill()
        # An answer from the installer beats a registry DEFAULT, never a value
        # someone actually configured; enum answers must be a legal choice.
        for k in ("org_name", "org_kind", "access_mode", "public_base_url"):
            v = pre.get(k)
            if not v or org_config.is_set(k, db=store):
                continue
            kind = org_config.REGISTRY[k][0]
            if isinstance(kind, tuple) and v not in kind:
                continue
            if k == "public_base_url" and public_url_problem(v):
                continue
            out["defaults"][k] = v
        out["prefill"] = {k: pre[k] for k in ("admin_email", "admin_name", "timezone")
                          if k in pre}
        # The wizard REQUIRES the public address; prefill it with the origin
        # the admin reached /setup through, for them to confirm or correct.
        if not out["defaults"].get("public_base_url"):
            out["defaults"]["public_base_url"] = request_origin(request)
        out["choices"] = {k: list(t) for k, (t, *_r) in org_config.REGISTRY.items()
                          if k in WIZARD_KEYS and isinstance(t, tuple)}
        out["sign_in_methods"] = sign_in_methods(store)
        out["password_min_length"] = passwords.MIN_LENGTH
        out.update(email_status())
        out["admin_email_pinned"] = bool(pinned_admin_email())
        if out.get("email_code_required") and "prefill" in out:
            # The admin address is fixed server-side; before the code is
            # verified the wizard only ever shows it masked.
            out["prefill"].pop("admin_email", None)
    return out


@router.post("/api/first-run/verify-setup-code")
async def first_run_verify_setup_code(request: Request):
    """The terminal half: the code ``neo-setup`` printed when the install
    finished. A right code returns a short-lived proof the SPA sends back in
    ``X-Neo-Setup-Proof``; every wrong one counts (per client and per code)."""
    body = await _json_body(request)
    if body is None:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    err = _gate(request, body.get("token"), need_proof=False)
    if err:
        return err
    if not split_required():
        return JSONResponse({"error": "setup_code_off"}, status_code=409)
    key = _addr_key(request)
    try:
        proof = setup_link.verify_code(token_file(), body.get("code"))
    except setup_link.SetupLinkError as e:
        if e.code == "wrong_code":
            passwords.ADDR_LIMITER.fail(key)
            return JSONResponse({"error": "wrong_code", "detail": e.detail, **e.extra},
                                status_code=400)
        if e.code == "code_burned":
            passwords.ADDR_LIMITER.fail(key)
            log.warning("first-run: setup code burned after too many wrong tries")
            return _split_refusal("burned")
        if e.code == "code_missing":
            return _split_refusal("missing")
        return JSONResponse({"error": "state_unreadable",
                             "detail": "Setup state on the server is unreadable. On the server, "
                                       "run sudo neo-setup resend."}, status_code=503)
    log.info("first-run: setup code verified")
    return JSONResponse({"ok": True, "setup_proof": proof,
                         "expires_in": setup_link.PROOF_TTL_SECS},
                        headers={"Cache-Control": "no-store"})


@router.post("/api/first-run/admin-email")
async def first_run_admin_email(request: Request):
    """Pin the administrator address ONCE for this setup token — only when
    the installer wrote none. Changing it afterwards needs a fresh token."""
    body = await _json_body(request)
    if body is None:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    err = _gate(request, body.get("token"))
    if err:
        return err
    if not code_required():
        return JSONResponse({"error": "email_code_off"}, status_code=409)
    try:
        tsha = setup_code.token_digest(token_file())
        addr = setup_code.pin_email(_state_dir(), tsha, str(body.get("email") or body.get("admin_email") or ""),
                                    read_prefill().get("admin_email", ""))
    except setup_code.SetupCodeError as e:
        return _code_err(e)
    log.info("first-run: admin address pinned (%s)", setup_code.mask_email(addr))
    return {"ok": True, "masked_email": setup_code.mask_email(addr)}


@router.post("/api/first-run/send-code")
async def first_run_send_code(request: Request):
    from neo.core import setup_mail
    body = await _json_body(request)
    if body is None:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    err = _gate(request, body.get("token"))
    if err:
        return err
    if not code_required():
        return JSONResponse({"error": "email_code_off"}, status_code=409)
    try:
        tsha = setup_code.token_digest(token_file())
        addr, _src = _admin_address()
        if not addr:
            return JSONResponse({"error": "needs_email",
                                 "detail": "Enter the administrator email first."},
                                status_code=409)
        # No delivery path at all: refuse BEFORE spending any of the budget,
        # unless the server may hold the code for `neo-setup show-code`.
        console = setup_mail.method() is None
        if console and not setup_code.console_allowed():
            return JSONResponse({"error": "no_mail_delivery",
                                 "detail": setup_mail.NO_DELIVERY_GUIDANCE}, status_code=503)
        code = setup_code.begin_send(_state_dir(), tsha)
        if console:
            # Never logged and never returned: only root (or the service
            # user) on this box can read the held code.
            setup_code.write_console_code(_state_dir(), tsha, code, addr)
            setup_code.commit_code(_state_dir(), tsha, code, addr)
            log.warning("first-run: no mail on this server; a setup code for %s is waiting. "
                        "On the server run: sudo neo-setup show-code", setup_code.mask_email(addr))
            return {"ok": True, "masked_email": setup_code.mask_email(addr), "method": "console",
                    "detail": setup_code.CONSOLE_GUIDANCE,
                    "expires_in": setup_code.CODE_TTL_SECS,
                    "resend_in": setup_code.resend_in(_state_dir(), tsha)}
        try:
            how = setup_mail.deliver(addr, code)
        except setup_mail.MailDeliveryError as e:
            log.warning("first-run: setup code NOT delivered to %s: %s",
                        setup_code.mask_email(addr), e.code)
            status = 503 if e.code in ("no_mail_delivery", "smtp_misconfigured",
                                       "relay_not_enrolled") else 502
            if e.code == "relay_rate_limited":
                status = 429
            return JSONResponse({"error": e.code if e.code == "no_mail_delivery" else "delivery_failed",
                                 "reason": e.code, "detail": e.detail}, status_code=status)
        setup_code.commit_code(_state_dir(), tsha, code, addr)
    except setup_code.SetupCodeError as e:
        return _code_err(e)
    log.info("first-run: setup code sent to %s via %s", setup_code.mask_email(addr), how)
    return {"ok": True, "masked_email": setup_code.mask_email(addr), "method": how,
            "expires_in": setup_code.CODE_TTL_SECS,
            "resend_in": setup_code.resend_in(_state_dir(), tsha)}


@router.post("/api/first-run/verify-code")
async def first_run_verify_code(request: Request):
    body = await _json_body(request)
    if body is None:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    err = _gate(request, body.get("token"))
    if err:
        return err
    if not code_required():
        return JSONResponse({"error": "email_code_off"}, status_code=409)
    try:
        tsha = setup_code.token_digest(token_file())
        addr, _src = _admin_address()
        if not addr:
            return JSONResponse({"error": "needs_email"}, status_code=409)
        nonce = setup_code.verify(_state_dir(), tsha, str(body.get("code") or ""), addr)
    except setup_code.SetupCodeError as e:
        return _code_err(e)
    log.info("first-run: admin address verified (%s)", setup_code.mask_email(addr))
    # The verified person may now see their own address in full.
    return JSONResponse({"ok": True, "verification": nonce, "admin_email": addr,
                         "expires_in": setup_code.NONCE_TTL_SECS},
                        headers={"Cache-Control": "no-store"})


@router.post("/api/first-run/resend-link")
async def first_run_resend_link(request: Request):
    """"Email me a new link": for the holder of the current (possibly
    expired) link. The web app cannot mail it itself (it holds neither the
    instance key nor root), so it drops a request that the root
    ``neo-setup-mail.path`` unit turns into ``neo-setup resend``, which mails
    a fresh link to the PINNED address only, rate-limited."""
    body = await _json_body(request)
    if body is None:
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not setup_open(_store(request)):
        return JSONResponse({"error": "setup_closed"}, status_code=403)
    key = _addr_key(request)
    if passwords.ADDR_LIMITER.blocked(key):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    try:
        setup_link.request_resend(token_file(), str(body.get("token") or ""))
    except setup_link.SetupLinkError as e:
        if e.code in ("code_burned", "code_missing", "needs_root", "state_unreadable"):
            # Only the real token's holder gets here (request_resend checks it first).
            return JSONResponse({"error": "resend_needs_root",
                                 "reason": e.code,
                                 "detail": e.detail or "On the server, run sudo neo-setup resend."},
                                status_code=409)
        passwords.ADDR_LIMITER.fail(key)
        return JSONResponse({"error": "bad_setup_token"}, status_code=403)
    except OSError:
        log.warning("first-run: could not write the resend request", exc_info=True)
        return JSONResponse({"error": "resend_unavailable",
                             "detail": "Run sudo neo-setup resend on the server."},
                            status_code=503)
    addr = pinned_admin_email()
    log.info("first-run: new setup link requested (%s)", setup_code.mask_email(addr))
    return {"ok": True, "masked_email": setup_code.mask_email(addr) if addr else ""}


@router.post("/api/first-run/complete")
async def first_run_complete(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    err = _gate(request, body.get("token"))
    if err:
        return err
    store = _store(request)
    base = _base(store)

    # ---- second factor: the emailed code ---------------------------------
    # The admin address is the one the SERVER fixed and the code proved;
    # body.admin_email is ignored entirely while the code is required.
    verified_email = None
    if code_required():
        try:
            tsha = setup_code.token_digest(token_file())
            addr, _src = _admin_address()
            ok = bool(addr) and setup_code.check_nonce(
                _state_dir(), tsha, str(body.get("email_verification") or ""), addr)
        except setup_code.SetupCodeError as e:
            return _code_err(e)
        if not ok:
            return JSONResponse({"error": "email_not_verified",
                                 "detail": "Verify the administrator email with the emailed code first."},
                                status_code=403)
        verified_email = addr

    # ---- validate EVERYTHING before writing anything -------------------
    problems: dict[str, str] = {}
    # The installer's pinned address always wins over anything in the body.
    admin_email = (verified_email or pinned_admin_email()
                   or str(body.get("admin_email") or "").strip().lower())
    admin_name = str(body.get("admin_name") or "").strip()[:120] or None
    admin_password = body.get("admin_password")
    if not _EMAIL_RE.match(admin_email):
        problems["admin_email"] = "a valid email address is required"
    try:
        passwords.check_policy(admin_password if isinstance(admin_password, str) else "")
    except passwords.PasswordError as e:
        problems["admin_password"] = str(e)

    settings = {k: body[k] for k in WIZARD_KEYS if k in body}
    settings.setdefault("auth_password_enabled", True)
    if not str(settings.get("org_name") or "").strip():
        problems["org_name"] = "the organization needs a name"
    pub_problem = public_url_problem(str(settings.get("public_base_url") or ""))
    if pub_problem:
        problems["public_base_url"] = pub_problem
    coerced: dict = {}
    for k, v in settings.items():
        try:
            coerced[k] = org_config.coerce(k, v)
        except (org_config.OrgConfigError, KeyError) as e:
            problems[k] = str(e)
    # The first admin signs in with the password they just chose, so password
    # sign-in cannot be switched off from here (lock-out by wizard).
    if coerced.get("auth_password_enabled") is False:
        problems["auth_password_enabled"] = (
            "keep password sign-in on until another sign-in method is verified")

    # The admin's time zone (the terminal used to ask; the wizard does now).
    tz_name = str(body.get("timezone") or "").strip()
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            if len(tz_name) > 64:
                raise ValueError(tz_name)
            ZoneInfo(tz_name)
        except Exception:  # noqa: BLE001
            problems["timezone"] = "pick a time zone from the list"

    seat_token = str(body.get("seat_token") or "").strip()
    api_key = str(body.get("api_key") or "").strip()
    policy = coerced.get("ai_billing_policy",
                         org_config.get("ai_billing_policy", db=store))
    seat_note = None
    if seat_token:
        # One rule for every seat write (neo.core.seat_token): clean, shape,
        # one live check. Validated HERE so a bad token is a field error the
        # wizard shows, not a "connected" that fails on the first turn.
        from neo.core import seat_token as _st
        import asyncio as _aio
        try:
            seat_token, _outcome = await _aio.to_thread(_st.prepare, seat_token)
            seat_note = _st.note_for(_outcome)
        except _st.SeatTokenError as e:
            problems["seat_token"] = str(e)
    if api_key:
        from neo.core.spawn_options import org_api_key_problem
        bad_key = org_api_key_problem(api_key)
        if bad_key:
            problems["api_key"] = bad_key
    if policy == "api_key_only" and not api_key:
        problems["api_key"] = "api_key_only needs an organization API key"
    if problems:
        return JSONResponse({"error": "invalid", "fields": problems}, status_code=400)

    # Domain allow-list: the admin's own domain, unless it is a personal
    # instance (a gmail.com admin must not open the door to all of gmail).
    if coerced.get("org_kind", org_config.get("org_kind", db=store)) == "organization":
        dom = admin_email.rsplit("@", 1)[-1]
        if dom and dom not in _PUBLIC_MAIL_DOMAINS:
            coerced.setdefault("allowed_email_domains", dom)
    coerced["primary_user_email"] = admin_email
    coerced["setup_completed"] = True

    # ---- write -----------------------------------------------------------
    if verified_email:
        setup_code.consume_nonce(_state_dir())   # one submit per verification
    # Order matters: settings + credentials first, the admin row LAST — the
    # admin row is what closes the wizard, so a failure part-way leaves it
    # open to retry instead of half-configured and locked.
    org_config.set_many(coerced, by=admin_email, db=store)
    passwords.set_password(admin_email, admin_password, by=admin_email, db=store)
    if api_key:
        try:
            from neo.core import spawn_options
            spawn_options.store_org_api_key(api_key)
        except Exception as e:  # noqa: BLE001 — never echo the value
            log.warning("first-run: org api key not stored: %s", type(e).__name__)
            org_config.set("setup_completed", False, by=admin_email, db=store)
            return JSONResponse({"error": "api_key_store_failed",
                                 "detail": str(e)[:200]}, status_code=500)
    try:
        base.seed_primary_user(admin_email)
        base.upsert_user(admin_email, admin_name, "password")
        base.set_user_role(admin_email, "super_admin")
        if tz_name:
            import time as _t
            base.set_user_settings(admin_email, {"timezone": tz_name}, now=int(_t.time()))
    except Exception:  # noqa: BLE001
        log.exception("first-run: admin row failed")
        org_config.set("setup_completed", False, by=admin_email, db=store)
        return JSONResponse({"error": "admin_create_failed"}, status_code=500)
    seat_connected = False
    if seat_token:
        try:
            base.set_seat_token(admin_email, seat_token, label="setup",
                                validator=None)   # checked above
            import time as _t
            base.set_user_settings(admin_email, {"seat_first": True}, now=int(_t.time()))
            seat_connected = True
        except Exception as e:  # noqa: BLE001
            log.warning("first-run: seat token not stored: %s", type(e).__name__)

    setup_code.clear(_state_dir())
    tf = token_file()
    setup_link.clear_code_state(tf)
    for f in (tf, prefill_file(), setup_link.meta_path(tf), setup_link.request_path(tf)):
        try:
            f.unlink()
        except OSError:
            pass
    passwords.ADDR_LIMITER.clear(_addr_key(request))
    from .password_auth import mint_session
    mint_session(request, admin_email, "password")
    log.info("first-run complete: admin=%s org=%r policy=%s seat=%s key=%s",
             admin_email, coerced.get("org_name"), policy, seat_connected, bool(api_key))
    return {
        "ok": True,
        "admin": admin_email,
        "seat_connected": seat_connected,
        "seat_note": seat_note,
        "api_key_stored": bool(api_key),
        "values": org_config.all(db=store, include_admin_only=False),
        # Optional connectors are the existing wizard (super admin, signed in).
        "next": "/app/integrations#setup-wizard",
    }


_PUBLIC_MAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "yahoo.com", "icloud.com", "me.com", "aol.com", "proton.me",
    "protonmail.com", "gmx.com", "fastmail.com",
})


def register_router(app) -> None:
    app.include_router(router)
