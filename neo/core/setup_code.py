"""Second factor for Neo's first-run wizard: an emailed one-time code.

WHY. ``/setup`` used to open on ONE factor: the
installer-printed link ``<base>/setup?token=<raw>``. Anyone who got the link
(a forwarded chat, a screenshot, a shoulder) could claim the admin account.
Now the wizard needs two things from two channels:

  * the setup LINK (never leaves the box / the installer's terminal), and
  * a 6-digit CODE mailed to the administrator address that the SERVER fixed.

Neither alone opens the wizard. ``neo/web/routes/first_run.py`` is the HTTP
half; this module owns the state and every limit, so the rules are testable
without a web app.

STATE. Small JSON files, mode 0600, in the directory that holds the setup
token (``setup-token.sha256``):

  ``setup-admin-email.json``  the address pinned in the wizard when the
                              installer's prefill had none (once per token)
  ``setup-code.json``         hmac(salt, code), expiry, attempts, send log
  ``setup-verified.json``     sha256 of the verification nonce + expiry

Every file records ``token_sha`` (the token file's digest). A file written
under a different setup token is ignored, so minting a fresh token is the one
way to reset the address and the send budget. The code is never stored, only
``hmac-sha256(per-file random salt, code)``; the nonce is stored as sha256.

NO MAIL ON THIS SERVER (staging reinstall). A self-hosted box
usually has no NEO_SMTP_URL and no publisher relay, and the only way past
this step was ``NEO_SETUP_EMAIL_CODE=off``, which drops the factor entirely.
Now, when no mail path exists, the code is held ON THE SERVER instead
(``setup-console-code.json``, 0600, beside the token) and the operator reads it
with ``sudo neo-setup show-code``. The two factors stay two channels: the link,
and root on the box. Mail still wins whenever it is configured.
``NEO_SETUP_CONSOLE_CODE=off`` turns the fallback off (back to "cannot send").

FAILS CLOSED. A state file that exists but cannot be read or parsed raises
``SetupCodeError("state_unreadable")``; nothing treats that as "no state".
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Optional

from neo.core import paths as _paths, safe_files

CODE_TTL_SECS = 10 * 60
NONCE_TTL_SECS = 30 * 60
MAX_ATTEMPTS = 5              # wrong guesses per code, then the code is burned
SEND_COOLDOWN_SECS = 60       # 1 send / 60 s
SENDS_PER_HOUR = 5
SENDS_PER_TOKEN = 10          # lifetime, per setup token

EMAIL_FILE = "setup-admin-email.json"
CODE_FILE = "setup-code.json"
VERIFIED_FILE = "setup-verified.json"
CONSOLE_FILE = "setup-console-code.json"
STATE_FILES = (EMAIL_FILE, CODE_FILE, VERIFIED_FILE, CONSOLE_FILE)

CONSOLE_GUIDANCE = (
    "This server has no email set up, so the code is not emailed. It is kept on "
    "the server instead: in a terminal on the server, run  sudo neo-setup show-code  "
    "and type the 6-digit code it prints. (To email codes instead, set NEO_SMTP_URL "
    "and NEO_SMTP_FROM in " + str(_paths.env_file()) + ".)")

_EMAIL_RE = re.compile(r"^[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"']+$")
_CODE_RE = re.compile(r"^\d{6}$")


class SetupCodeError(Exception):
    """A refusal with a stable machine code (the SPA keys its copy on it)."""

    def __init__(self, code: str, status: int = 400, detail: str = "", **extra):
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail
        self.extra = extra

    def body(self) -> dict:
        out = {"error": self.code}
        if self.detail:
            out["detail"] = self.detail
        out.update(self.extra)
        return out


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def required() -> bool:
    """Is the emailed code required? Default YES. Only an explicit
    ``NEO_SETUP_EMAIL_CODE=off`` (air-gapped installs; set in neo.env) turns it
    off, and it is read on every call so no restart is needed."""
    v = (os.environ.get("NEO_SETUP_EMAIL_CODE") or "").strip().lower()
    return v not in ("off", "0", "false", "no", "disabled")


def console_allowed() -> bool:
    """May a mail-less server hold the code for ``neo-setup show-code``?
    Default YES; ``NEO_SETUP_CONSOLE_CODE=off`` refuses instead."""
    v = (os.environ.get("NEO_SETUP_CONSOLE_CODE") or "").strip().lower()
    return v not in ("off", "0", "false", "no", "disabled")


def write_console_code(state_dir: Path, tsha: str, code: str, email: str,
                       now: Optional[float] = None) -> None:
    """Hold a code for the operator (0600, beside the token, same TTL as an
    emailed code). Only root or the service user can read it."""
    now = float(now if now is not None else time.time())
    _write(Path(state_dir) / CONSOLE_FILE,
           {"token_sha": tsha, "code": code, "email": (email or "").lower(),
            "expires_at": now + CODE_TTL_SECS})


def read_console_code(state_dir: Path, tsha: str, now: Optional[float] = None) -> Optional[dict]:
    """The live held code for THIS token, else None (absent, expired, or
    written under another token)."""
    now = float(now if now is not None else time.time())
    d = _for_token(_read(Path(state_dir) / CONSOLE_FILE), tsha)
    if not d or float(d.get("expires_at") or 0) <= now or not _CODE_RE.match(str(d.get("code") or "")):
        return None
    return d


def clear_console_code(state_dir: Path) -> None:
    try:
        (Path(state_dir) / CONSOLE_FILE).unlink()
    except FileNotFoundError:
        pass


def valid_email(addr: str) -> bool:
    addr = (addr or "").strip()
    return bool(addr) and len(addr) <= 254 and addr.isprintable() and bool(_EMAIL_RE.match(addr))


def mask_email(addr: str) -> str:
    """p***@example.org — enough for the right person to recognise it."""
    addr = (addr or "").strip()
    if "@" not in addr:
        return ""
    local, dom = addr.rsplit("@", 1)
    return f"{local[:1]}***@{dom}"


def token_digest(token_file: Path) -> str:
    """The installer's sha256 hex, which identifies THIS setup token."""
    try:
        d = safe_files.plain_text(token_file).strip().lower()
    except OSError as e:
        raise SetupCodeError("bad_setup_token", 403) from e
    if not re.fullmatch(r"[0-9a-f]{64}", d):
        raise SetupCodeError("bad_setup_token", 403)
    return d


def _read(path: Path) -> Optional[dict]:
    """None when the file is absent; the parsed dict otherwise. Anything else
    (unreadable, not JSON, not an object) refuses: fail closed."""
    try:
        raw = safe_files.plain_text(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise SetupCodeError("state_unreadable", 503,
                             f"cannot read {path.name}; re-run the installer for a fresh setup link") from e
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise SetupCodeError("state_unreadable", 503,
                             f"{path.name} is corrupt; re-run the installer for a fresh setup link") from e
    if not isinstance(data, dict):
        raise SetupCodeError("state_unreadable", 503,
                             f"{path.name} is corrupt; re-run the installer for a fresh setup link")
    return data


def _write(path: Path, data: dict) -> None:
    """Atomic 0600 write: the temp file is created 0600, never widened."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _for_token(data: Optional[dict], tsha: str) -> Optional[dict]:
    """State written under another setup token does not exist for this one."""
    if data is None:
        return None
    if not hmac.compare_digest(str(data.get("token_sha") or ""), tsha):
        return None
    return data


def _mac(salt_hex: str, code: str) -> str:
    return hmac.new(bytes.fromhex(salt_hex), code.encode("ascii"), hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# the administrator address
# ---------------------------------------------------------------------------

def admin_email(state_dir: Path, tsha: str, prefill_email: str = "") -> tuple[str, str]:
    """(address, source) — source is "installer", "pinned" or "" (unknown).

    The installer's prefill wins; a pin only exists when the prefill had no
    address. Raises on unreadable pin state."""
    pre = (prefill_email or "").strip().lower()
    if valid_email(pre):
        return pre, "installer"
    pin = _for_token(_read(Path(state_dir) / EMAIL_FILE), tsha)
    if pin and valid_email(str(pin.get("email") or "")):
        return str(pin["email"]).lower(), "pinned"
    return "", ""


def pin_email(state_dir: Path, tsha: str, email: str, prefill_email: str = "",
              now: Optional[float] = None) -> str:
    """Fix the administrator address ONCE for this setup token."""
    email = (email or "").strip().lower()
    current, source = admin_email(state_dir, tsha, prefill_email)
    if current:
        raise SetupCodeError("email_fixed", 409,
                             "The administrator address is already fixed for this setup link. "
                             "Re-run the installer for a fresh link to change it.",
                             masked_email=mask_email(current))
    if not valid_email(email):
        raise SetupCodeError("bad_email", 400, "Enter a valid email address.")
    _write(Path(state_dir) / EMAIL_FILE,
           {"token_sha": tsha, "email": email, "pinned_at": int(now or time.time())})
    return email


# ---------------------------------------------------------------------------
# send / verify
# ---------------------------------------------------------------------------

def _code_state(state_dir: Path, tsha: str) -> dict:
    st = _for_token(_read(Path(state_dir) / CODE_FILE), tsha)
    return st or {"token_sha": tsha, "sends": []}


def resend_in(state_dir: Path, tsha: str, now: Optional[float] = None) -> int:
    """Seconds until another send is allowed (0 = now). Raises on bad state."""
    now = float(now if now is not None else time.time())
    sends = [float(s) for s in _code_state(state_dir, tsha).get("sends") or []]
    if len(sends) >= SENDS_PER_TOKEN:
        return -1
    wait = 0.0
    if sends:
        wait = max(wait, sends[-1] + SEND_COOLDOWN_SECS - now)
    hour = [s for s in sends if s > now - 3600]
    if len(hour) >= SENDS_PER_HOUR:
        wait = max(wait, min(hour) + 3600 - now)
    return max(0, int(wait + 0.999))


def begin_send(state_dir: Path, tsha: str, now: Optional[float] = None) -> str:
    """Check the send limits, RECORD the attempt, and return a fresh code.

    The attempt is recorded before delivery so a failing relay cannot be
    hammered; the code itself is only stored by ``commit_code`` once delivery
    succeeded (a new send replaces the old code)."""
    now = float(now if now is not None else time.time())
    st = _code_state(state_dir, tsha)
    sends = [float(s) for s in st.get("sends") or []]
    if len(sends) >= SENDS_PER_TOKEN:
        raise SetupCodeError("send_limit_reached", 429,
                             "This setup link has used all its codes. Re-run the installer for a fresh link.")
    wait = resend_in(state_dir, tsha, now)
    if wait > 0:
        raise SetupCodeError("rate_limited", 429, f"Wait {wait} seconds before asking for another code.",
                             retry_after=wait)
    st["sends"] = sends + [now]
    _write(Path(state_dir) / CODE_FILE, st)
    return f"{secrets.randbelow(1_000_000):06d}"


def commit_code(state_dir: Path, tsha: str, code: str, email: str,
                now: Optional[float] = None) -> None:
    """Store hmac(salt, code) for a code that was delivered. Replaces any
    earlier code and resets its attempt counter."""
    now = float(now if now is not None else time.time())
    st = _code_state(state_dir, tsha)
    salt = secrets.token_hex(16)
    st.update({"salt": salt, "mac": _mac(salt, code), "email": email,
               "expires_at": now + CODE_TTL_SECS, "attempts": 0})
    _write(Path(state_dir) / CODE_FILE, st)


def verify(state_dir: Path, tsha: str, code: str, email: str,
           now: Optional[float] = None) -> str:
    """Check a typed code. Returns a fresh opaque nonce on success (stored as
    sha256, 30 min). Every wrong guess counts; the MAX_ATTEMPTS-th burns it."""
    now = float(now if now is not None else time.time())
    path = Path(state_dir) / CODE_FILE
    st = _code_state(state_dir, tsha)
    if int(st.get("attempts") or 0) >= MAX_ATTEMPTS:
        raise SetupCodeError("too_many_attempts", 429,
                             "Too many wrong codes. Ask for a new code.")
    if not st.get("mac") or not st.get("salt"):
        raise SetupCodeError("no_code", 400, "Ask for a code first.")
    if float(st.get("expires_at") or 0) <= now:
        raise SetupCodeError("expired", 400, "That code has expired. Ask for a new one.")
    # The address the code was sent to must still be the fixed address.
    if not hmac.compare_digest(str(st.get("email") or ""), (email or "").lower()):
        raise SetupCodeError("no_code", 400, "Ask for a code first.")
    typed = re.sub(r"\s+", "", str(code or ""))
    ok = bool(_CODE_RE.match(typed)) and hmac.compare_digest(_mac(st["salt"], typed), st["mac"])
    if not ok:
        st["attempts"] = int(st.get("attempts") or 0) + 1
        left = MAX_ATTEMPTS - st["attempts"]
        if left <= 0:
            # Burned: drop the MAC so nothing can ever match it again.
            st.pop("mac", None)
            st.pop("salt", None)
            st["attempts"] = MAX_ATTEMPTS
            _write(path, st)
            raise SetupCodeError("too_many_attempts", 429,
                                 "Too many wrong codes. Ask for a new code.")
        _write(path, st)
        raise SetupCodeError("wrong_code", 400, "That code is not right.", attempts_left=left)
    # Single use: the code is gone the moment it works.
    for k in ("mac", "salt", "expires_at", "attempts", "email"):
        st.pop(k, None)
    _write(path, st)
    clear_console_code(state_dir)
    nonce = secrets.token_urlsafe(32)
    _write(Path(state_dir) / VERIFIED_FILE,
           {"token_sha": tsha, "nonce_sha": hashlib.sha256(nonce.encode()).hexdigest(),
            "email": email.lower(), "expires_at": now + NONCE_TTL_SECS})
    return nonce


def _verified(state_dir: Path, tsha: str, now: float) -> Optional[dict]:
    v = _for_token(_read(Path(state_dir) / VERIFIED_FILE), tsha)
    if not v or float(v.get("expires_at") or 0) <= now:
        return None
    return v


def is_verified(state_dir: Path, tsha: str, email: str, now: Optional[float] = None) -> bool:
    """A live verification exists for this token AND the current address."""
    now = float(now if now is not None else time.time())
    v = _verified(state_dir, tsha, now)
    return bool(v) and hmac.compare_digest(str(v.get("email") or ""), (email or "").lower())


def check_nonce(state_dir: Path, tsha: str, nonce: str, email: str,
                now: Optional[float] = None) -> bool:
    """True when ``nonce`` is the live verification for this token + address."""
    now = float(now if now is not None else time.time())
    nonce = str(nonce or "")
    if not nonce or len(nonce) > 200:
        return False
    v = _verified(state_dir, tsha, now)
    if not v:
        return False
    got = hashlib.sha256(nonce.encode()).hexdigest()
    return (hmac.compare_digest(got, str(v.get("nonce_sha") or ""))
            and hmac.compare_digest(str(v.get("email") or ""), (email or "").lower()))


def consume_nonce(state_dir: Path) -> None:
    """Spend the verification (called once the submit is about to write)."""
    try:
        (Path(state_dir) / VERIFIED_FILE).unlink()
    except FileNotFoundError:
        pass


def clear(state_dir: Path) -> None:
    """Delete every state file (setup completed)."""
    for name in STATE_FILES:
        try:
            (Path(state_dir) / name).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
