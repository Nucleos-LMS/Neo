"""The job credential: a detached background job's own, narrow identity.

Browser work always runs as a background job with vault access. That work
(card swaps, sign-ins, multi-step pane runs) moves out of the chat turn into a
``neo detach`` job, so the job needs the requester's vault with NO per-entry
grant and no extra step.

``tools/detach.py launch`` asks the host for one of these automatically
(``POST /api/job-credentials`` with the turn token) and puts it in the job's
env as ``NEO_JOB_TOKEN``. ``neo.domain.social_browser`` (and so ``neo pane``)
sends it as ``X-Neo-Job-Token``. What it is:

* BOUND to the requester + task of the turn that launched the job, and to the
  job (name + a random id). The host signs it; the model cannot mint one (the
  signing key never enters a turn's env) and the payload is domain-separated
  from the turn token, so neither can stand in for the other.
* PANE-ONLY: the loopback middleware accepts it only on the bound task's
  browser-pane routes, the requester's tab list and the REDACTED vault list
  (:func:`allowed`). Every other /api route answers 403 ``job_token_scope``.
* FILL-ONLY: vault_fill / vault_card_fill / vault_signin / vault_otp run
  server-side exactly as for a turn; reveal and the OTP read stay human-only
  (they are not on the allowlist, and the session it injects is marked as a
  turn, which ``routes/vault._human_only`` refuses anyway). No route returns a
  secret to it.
* AUDITED: one ``job_cred_mint`` row, one ``job_vault_use`` row per vault step
  (ids only), one ``job_cred_revoke`` row.
* SHORT-LIVED and REVOKED when the job ends: ``detach.py _run`` revokes it
  right after the command exits (``POST /api/job-credentials/revoke``),
  trying again until the host answers when it is down, and
  the expiry (default 8h, max 12h) is the backstop when a runner dies. A
  ``rearm`` from a check-in turn mints a fresh one for a long job.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("job_credential")

ENV = "NEO_JOB_TOKEN"
HEADER = "X-Neo-Job-Token"
HEADER_B = b"x-neo-job-token"
VERSION = "j1"
JOB_DIR_ENV = "NEO_JOB_DIR"


# The shape detach.py saves a job's values in ("where the values live" there):
# env.json in the job dir points at a private directory outside it.
ENV_REF = "NEO_JOB_ENV_VALUES"
STORE_DIRS = ("job-secrets", ".neo-job-secrets")
STORE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*-[0-9a-f]{16}$")


def _private_json(p: Path) -> dict:
    """``p`` when it is ours and nobody else can read it, else {}."""
    st = p.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        return {}
    got = json.loads(p.read_text(encoding="utf-8"))
    return got if isinstance(got, dict) else {}


def current_token(environ=None) -> str:
    """The job credential to send RIGHT NOW. ``detach.py rearm`` saves a
    fresh one while the job keeps the token it captured at exec in its
    environment, so follow ``$NEO_JOB_DIR/env.json``
    per call when the files are there and private to us; else the env. A token
    in env.json itself comes from an older release and is the newest. Never
    logs the value."""
    e = os.environ if environ is None else environ
    jd = (e.get(JOB_DIR_ENV) or "").strip()
    if jd:
        try:
            saved = _private_json(Path(jd) / "env.json")
            tok, sd = saved.get(ENV), Path(saved.get(ENV_REF) or "")
            if not tok and sd.is_absolute() and ".." not in sd.parts \
                    and STORE_ID.match(sd.name) \
                    and {sd.parent.name, sd.parent.parent.name} & set(STORE_DIRS):
                tok = _private_json(sd / "env.json").get(ENV)
            if isinstance(tok, str) and tok.strip():
                return tok.strip()
        except Exception:  # noqa: BLE001 — absent/unreadable: fall back to env
            pass
    return (e.get(ENV) or "").strip()


SCOPE = "pane"
DEFAULT_TTL_SECS = 8 * 3600
MAX_TTL_SECS = 12 * 3600
# Domain separation: a turn token signs "task|requester|exp"; a job credential
# signs this prefix + JSON, so a valid signature over one is never valid for
# the other.
_DOMAIN = "neo-job-cred|v1|"
_JOB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _secret() -> bytes:
    from neo.core import turn_principal as tp
    return tp._secret()


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(payload: str, secret: Optional[bytes] = None) -> str:
    return _b64(hmac.new(secret or _secret(), (_DOMAIN + payload).encode("utf-8"),
                         hashlib.sha256).digest())


def mint(task_number: int, requester: str, job: str, *,
         ttl_secs: int = DEFAULT_TTL_SECS, now: Optional[int] = None,
         secret: Optional[bytes] = None) -> dict:
    """``{"token", "jti", "expires_at"}``. Raises ValueError on a bad
    requester/job (a credential always names a person and a job)."""
    who = (requester or "").strip().lower()
    if not who or "@" not in who:
        raise ValueError("requester required")
    job = (job or "").strip()
    if not _JOB_RE.match(job):
        raise ValueError("bad job name")
    ttl = max(60, min(int(ttl_secs or DEFAULT_TTL_SECS), MAX_TTL_SECS))
    exp = int(now if now is not None else time.time()) + ttl
    jti = secrets.token_hex(12)
    payload = json.dumps({"t": int(task_number), "r": who, "j": job, "i": jti,
                          "e": exp, "s": SCOPE}, separators=(",", ":"), sort_keys=True)
    tok = f"{VERSION}.{_b64(payload.encode('utf-8'))}.{_sign(payload, secret)}"
    return {"token": tok, "jti": jti, "expires_at": exp}


def verify(token: Optional[str], *, now: Optional[int] = None,
           secret: Optional[bytes] = None, check_revoked: bool = True) -> Optional[dict]:
    """``{"task_number", "requester", "job", "jti", "expires_at"}`` or None for
    anything not signed here, expired, or revoked."""
    try:
        if not token or not isinstance(token, str):
            return None
        version, p64, sig = token.strip().split(".")
        if version != VERSION:
            return None
        payload = _unb64(p64).decode("utf-8")
        if not hmac.compare_digest(_sign(payload, secret), sig):
            return None
        p = json.loads(payload)
        if p.get("s") != SCOPE:
            return None
        exp = int(p["e"])
        if exp < int(now if now is not None else time.time()):
            return None
        out = {"task_number": int(p["t"]), "requester": str(p["r"]).lower(),
               "job": str(p["j"]), "jti": str(p["i"]), "expires_at": exp}
        if not out["requester"] or not out["jti"]:
            return None
        if check_revoked and is_revoked(out["jti"]):
            return None
        return out
    except Exception:  # noqa: BLE001 — a malformed token is simply not one
        return None


def peek_task(token: Optional[str]) -> Optional[int]:
    """The task number a job credential NAMES, unverified — for a CLI that
    needs a default task. Never use it for an access decision."""
    try:
        return int(json.loads(_unb64(token.strip().split(".")[1]))["t"])  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------- revocation
#
# Revocations live in the HOST's runtime dir (the process that verifies), as
# one empty file per jti: survives a restart, needs no schema, and a revoked
# id stays revoked. Pruned of files older than MAX_TTL (their credentials have
# expired anyway).

_LOCK = threading.Lock()


def _revoked_dir() -> Path:
    override = os.environ.get("NEO_JOB_CRED_DIR")
    if override:
        return Path(override) / "revoked"
    from neo.core import paths
    return paths.runtime_dir("data") / "job_creds" / "revoked"


def _safe_jti(jti: str) -> Optional[str]:
    j = (jti or "").strip()
    return j if re.fullmatch(r"[0-9a-f]{8,64}", j) else None


def revoke(jti: str) -> bool:
    j = _safe_jti(jti)
    if not j:
        return False
    d = _revoked_dir()
    with _LOCK:
        d.mkdir(parents=True, exist_ok=True)
        (d / j).touch()
        _prune(d)
    return True


def is_revoked(jti: str) -> bool:
    j = _safe_jti(jti)
    if not j:
        return True
    try:
        return (_revoked_dir() / j).exists()
    except Exception:  # noqa: BLE001 — can't tell: refuse (fail closed)
        return True


def _prune(d: Path) -> None:
    cutoff = time.time() - MAX_TTL_SECS - 3600
    try:
        for f in d.iterdir():
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass
    except OSError:
        pass


# ------------------------------------------------------------------- scope

_PANE_RX = re.compile(r"^/api/browser-pane/(\d+)(/.*)?$")
_VM_RX = re.compile(r"^/api/vm/(\d+)(/.*)?$")
REVOKE_PATH = "/api/job-credentials/revoke"


def allowed(method: str, path: str, task_number: int) -> bool:
    """Whether a job credential bound to ``task_number`` may call this route.

    * anything under ``/api/browser-pane/<its task>`` (status, act — incl. the
      server-side vault_* fills —, pilot, tabs);
    * anything under ``/api/vm/<its task>`` (``neo vm``: the requester's own
      home VM, this task's tabs and lease);
    * ``GET /api/browser-tabs`` (the requester's own tab index);
    * ``GET /api/vault`` — the REDACTED list, for entry ids. Never
      ``/api/vault/<id>/reveal`` or ``/otp``, which hand back plaintext;
    * ``POST /api/job-credentials/revoke`` (the job ends itself).
    """
    m = (method or "").upper()
    p = re.sub(r"/{2,}", "/", path or "").rstrip("/") or "/"
    hit = _PANE_RX.match(p) or _VM_RX.match(p)
    if hit:
        return int(hit.group(1)) == int(task_number)
    if p == "/api/browser-tabs":
        return m in ("GET", "HEAD")
    if p == "/api/vault":
        return m in ("GET", "HEAD")
    if p == REVOKE_PATH:
        return m == "POST"
    return False
