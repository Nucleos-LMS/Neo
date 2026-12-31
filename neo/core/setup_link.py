"""The emailed one-time setup link and its terminal half: mint, mail, check.

A fresh Neo box has no administrator. The installer asks for ONE thing, the
admin's email, and this module finishes the job by mail instead of by
terminal (split code):

  * ``mint_link`` a random 48-hex token; only its sha256 is stored (the token
                 file the web app already checks), next to a META file
                 ``setup-link.json``: ``{token_sha, expires_at, via, kind,
                 base, code_salt, code_mac}``. ``expires_at`` is 24h out;
                 ``via`` says how the raw link left the box: ``"email"`` or
                 ``"terminal"``.
  * the SETUP CODE (``via="email"`` only): 7 characters from an unambiguous
                 31-letter alphabet, shown as ``K7QM-4MX`` (34.7 bits, from
                 ``secrets``). Only ``hmac-sha256(code_salt, code)`` is stored,
                 in the meta of the token it belongs to. The code is printed
                 ONCE in the root terminal that minted it and goes nowhere
                 else: not in the email, not to the relay, not in any log.
  * ``deliver``  sends the FIXED template (``render``) to the admin address
                 pinned at install: ``NEO_SMTP_URL`` when set, else the
                 publisher's link relay (``POST /api/neo/feed/v1/setup-link-mail``,
                 signed with the instance key, so this runs as root).
  * ``token_state`` / ``split_required`` / ``verify_code`` / ``check_proof``
                 are what ``/setup`` checks.

SECURITY MODEL: TWO HALVES, TWO CHANNELS. The emailed link is one half; the
code shown in the installer's terminal is the other. Whoever carries the mail
(the admin's provider, or the publisher's relay when the box has no
``NEO_SMTP_URL``) holds only the link, which on its own opens nothing: the
wizard asks for the code before it shows or accepts anything. The code is
checked in constant time; ``CODE_MAX_ATTEMPTS`` wrong tries burn it (and the
link with it) until root runs ``neo-setup resend``. The
attempt counter belongs to the CODE, so a web "email me a new link", which
keeps the operator's code, cannot reset it.

A link shown any other way (``--print``, the legacy installer output) already
put both halves in one terminal; it keeps the emailed-code step
(``setup_code``) instead. A link minted before the split code existed (meta
``via=email`` with no ``code_mac``) FAILS CLOSED: the operator runs
``sudo neo-setup resend`` (or ``sudo neo-setup code``). The admin address is
pinned server-side (the installer's prefill) and the wizard cannot change it.
The link works once, expires after 24h, and can be re-sent only to that
address: ``neo-setup resend`` as root (a fresh link AND code), or the setup
page's "email me a new link", which only drops a request file for the root
``neo-setup-mail.path`` unit (a fresh link, the SAME code re-bound to it, so
nothing new has to reach a terminal the web cannot see).

Kinds of link:
  direct   ``https://<host>/setup?token=...`` (the box got a certificate)
  private  ``http://localhost:8080/setup?token=...`` plus instructions to
           reach the box first (Tailscale, an SSH tunnel, or a domain)
"""
from __future__ import annotations

import fcntl
import hashlib
import hmac
import html as _html
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Optional

from neo.core import paths as _paths, safe_files

LINK_TTL_SECS = 24 * 3600
KINDS = ("direct", "private")
VIAS = ("email", "terminal")
PRIVATE_ORIGIN = "http://localhost:8080"
RELAY_PATH = "/api/neo/feed/v1/setup-link-mail"
SUBJECT = "Finish setting up Neo"
# The web page's "email me a new link": at most this many per window.
WEB_RESEND_LIMIT = 5
WEB_RESEND_WINDOW = 24 * 3600
WEB_RESEND_GAP = 60

# The terminal half. 31 symbols (no 0/O/1/I/L), 7 of them: 34.7 bits. Six would
# be 29.7 bits, under the 30-bit floor.
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
CODE_LEN = 7
CODE_MAX_ATTEMPTS = 10        # wrong tries per code, then code + link are burned
PROOF_TTL_SECS = 30 * 60      # a verified code is good for this long
ATTEMPTS_FILE = "setup-code-attempts.json"
PROOF_FILE = "setup-code-proof.json"
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")

_TOKEN_RE = re.compile(r"^[0-9a-f]{48}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = rf"(?:{_LABEL}\.)+[a-z]{{2,63}}"
_DIRECT_RE = re.compile(rf"^https://(?P<host>{_HOST})(?::(?P<port>[0-9]{{1,5}}))?"
                        r"/setup\?token=(?P<tok>[0-9a-f]{48})$")
_PRIVATE_RE = re.compile(r"^" + re.escape(PRIVATE_ORIGIN) + r"/setup\?token=[0-9a-f]{48}$")
_BASE_RE = re.compile(rf"^https://{_HOST}(?::[0-9]{{1,5}})?$")


class SetupLinkError(Exception):
    def __init__(self, code: str, detail: str = "", **extra):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.extra = extra


# ---------------------------------------------------------------------------
# the template (the relay renders this same function server-side)
# ---------------------------------------------------------------------------

def valid_base(base: str) -> bool:
    return isinstance(base, str) and len(base) <= 260 and bool(_BASE_RE.match(base))


def valid_link(kind: str, link: str) -> bool:
    if not isinstance(link, str) or len(link) > 400:
        return False
    if kind == "direct":
        m = _DIRECT_RE.match(link)
        return bool(m) and len(m.group("host")) <= 253 and (
            m.group("port") is None or 1 <= int(m.group("port")) <= 65535)
    if kind == "private":
        return bool(_PRIVATE_RE.match(link))
    return False


def render(kind: str, link: str) -> tuple[str, str, str]:
    """(subject, text, html): the ONLY message this feature sends. Refuses
    anything but a well-formed setup link of the given kind."""
    if not valid_link(kind, link):
        raise SetupLinkError("bad_link")
    a = _html.escape(link, quote=True)
    foot_t = ("You'll also need the setup code that was shown in your terminal when "
              "the install finished. If you lost it, run sudo neo-setup code on the "
              "server.\n\n"
              "This link works once and expires in 24 hours. For a new one, run "
              "sudo neo-setup resend on the server.\n\n"
              "If you did not install Neo, ignore this email.\n")
    foot_h = ("<p>You'll also need the setup code that was shown in your terminal when "
              "the install finished. If you lost it, run <code>sudo neo-setup code</code> "
              "on the server.</p>"
              "<p>This link works once and expires in 24 hours. For a new one, run "
              "<code>sudo neo-setup resend</code> on the server.</p>"
              "<p style=\"color:#6b7280;font-size:12px\">If you did not install Neo, "
              "ignore this email.</p>")
    if kind == "direct":
        text = ("Neo is installed on your server. Finish setting it up here:\n\n"
                f"{link}\n\n" + foot_t)
        html = ("<p>Neo is installed on your server. Finish setting it up here:</p>"
                f"<p><a href=\"{a}\">Finish setting up Neo</a></p>" + foot_h)
        return SUBJECT, text, html
    text = ("Neo is installed on your server, but the server is not reachable from "
            "the internet, so it could not get a web address of its own. Reach it "
            "one of these ways:\n\n"
            "1. Tailscale: on the server, run sudo tailscale up and then "
            "sudo tailscale serve --bg http://127.0.0.1:80. Open the link below with "
            "your tailnet address in place of localhost:8080.\n"
            "2. SSH tunnel: on your computer, run "
            "ssh -L 8080:127.0.0.1:80 <you>@<your server> and keep it open.\n"
            "3. Your own domain: point it at the server, then rerun the installer "
            "with --domain <your domain>. You will get a new link.\n\n"
            f"Then open:\n{link}\n\n" + foot_t)
    html = ("<p>Neo is installed on your server, but the server is not reachable from "
            "the internet, so it could not get a web address of its own. Reach it one "
            "of these ways:</p><ol>"
            "<li><b>Tailscale:</b> on the server, run <code>sudo tailscale up</code> and "
            "then <code>sudo tailscale serve --bg http://127.0.0.1:80</code>. Open the "
            "link below with your tailnet address in place of localhost:8080.</li>"
            "<li><b>SSH tunnel:</b> on your computer, run "
            "<code>ssh -L 8080:127.0.0.1:80 &lt;you&gt;@&lt;your server&gt;</code> "
            "and keep it open.</li>"
            "<li><b>Your own domain:</b> point it at the server, then rerun the "
            "installer with <code>--domain &lt;your domain&gt;</code>. You will get a "
            "new link.</li></ol>"
            f"<p>Then open: <a href=\"{a}\">{a}</a></p>" + foot_h)
    return SUBJECT, text, html


# ---------------------------------------------------------------------------
# files
# ---------------------------------------------------------------------------

def token_file() -> Path:
    explicit = os.environ.get("NEO_SETUP_TOKEN_FILE")
    if explicit:
        return Path(explicit)
    from neo.core import paths
    return paths.data() / "setup-token.sha256"


def meta_path(tf: Path) -> Path:
    return Path(tf).parent / "setup-link.json"


def request_path(tf: Path) -> Path:
    """Dropped by the web app (user neo), consumed by the root path unit."""
    return Path(tf).parent / "setup-link-resend.request"


def prefill_path(tf: Path) -> Path:
    explicit = os.environ.get("NEO_SETUP_PREFILL_FILE")
    if explicit:
        return Path(explicit)
    return Path(tf).parent / "setup-prefill.json"


def _write(path: Path, data: str, *, mode: int = 0o640, like: Optional[Path] = None) -> None:
    """Atomic write; the group follows ``like`` (or the directory) so the web
    app (group neo) can read what root writes."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(data)
            f.flush()
            # Through the descriptor: the service user owns this folder and
            # could put a link where the temp file was.
            if os.geteuid() == 0:
                try:
                    ref = like if (like is not None and like.exists()) else path.parent
                    os.fchown(f.fileno(), 0, ref.stat().st_gid)
                except OSError:
                    pass
            os.fchmod(f.fileno(), mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def read_token_sha(tf: Path) -> str:
    try:
        d = safe_files.plain_text(tf).strip().lower()
    except OSError:
        return ""
    return d if _SHA_RE.match(d) else ""


def read_meta(tf: Path) -> Optional[dict]:
    """None when there is no meta (a legacy, pre-email install: no expiry).
    Raises SetupLinkError when it exists but cannot be read or is malformed:
    callers FAIL CLOSED on that."""
    p = meta_path(tf)
    try:
        raw = safe_files.plain_text(p)
    except FileNotFoundError:
        return None
    except OSError:
        raise SetupLinkError("meta_unreadable") from None
    try:
        m = json.loads(raw)
    except ValueError:
        raise SetupLinkError("meta_malformed") from None
    if (not isinstance(m, dict) or not _SHA_RE.match(str(m.get("token_sha") or ""))
            or not isinstance(m.get("expires_at"), int) or isinstance(m.get("expires_at"), bool)
            or m.get("via") not in VIAS or m.get("kind") not in KINDS):
        raise SetupLinkError("meta_malformed")
    if ("code_mac" in m or "code_salt" in m) and not (
            _SHA_RE.match(str(m.get("code_mac") or ""))
            and _HEX32_RE.match(str(m.get("code_salt") or ""))):
        raise SetupLinkError("meta_malformed")
    return m


def admin_email(tf: Path) -> str:
    """The address pinned at install (the installer's prefill)."""
    try:
        raw = json.loads(safe_files.plain_text(prefill_path(tf)))
    except (OSError, ValueError):
        return ""
    e = raw.get("admin_email") if isinstance(raw, dict) else None
    if not isinstance(e, str):
        return ""
    e = e.strip().lower()
    from neo.core import setup_code
    return e if setup_code.valid_email(e) and e.count("@") == 1 else ""


# ---------------------------------------------------------------------------
# checks (the web app)
# ---------------------------------------------------------------------------

def token_state(tf: Path, raw: Optional[str], *, now: Optional[int] = None) -> str:
    """"ok" | "expired" | "bad" for a presented raw token.

    "expired" is only ever answered to someone holding the REAL token, so it
    discloses nothing; it lets the page offer "email me a new link". Meta
    present but unreadable, or naming a different token: "bad" (fail closed).
    """
    raw = (raw or "").strip()
    if not raw or len(raw) > 512:
        return "bad"
    want = read_token_sha(tf)
    if not want:
        return "bad"
    got = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(got, want):
        return "bad"
    try:
        m = read_meta(tf)
    except SetupLinkError:
        return "bad"
    if m is None:
        return "ok"
    if not hmac.compare_digest(str(m["token_sha"]), want):
        return "bad"
    now = int(now if now is not None else time.time())
    return "ok" if now < m["expires_at"] else "expired"


def split_required(tf: Path) -> bool:
    """True when the CURRENT token's link left the box by email, so its other
    half is the terminal's setup code (and the emailed-code step is off).
    Any doubt (no meta, unreadable, another token) is False: the emailed code
    then stays, so a doubt never removes a factor."""
    want = read_token_sha(tf)
    if not want:
        return False
    try:
        m = read_meta(tf)
    except SetupLinkError:
        return False
    return bool(m) and m.get("via") == "email" and hmac.compare_digest(str(m["token_sha"]), want)


# The name the first email-install release used; same rule.
delivered_by_email = split_required


# ---------------------------------------------------------------------------
# the setup code (the terminal half)
# ---------------------------------------------------------------------------

def new_code() -> str:
    """``K7QM-4MX``: CODE_LEN symbols from CODE_ALPHABET, from ``secrets``."""
    c = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
    return f"{c[:4]}-{c[4:]}"


def normalize_code(typed: Optional[str]) -> Optional[str]:
    """Upper-case, drop spaces and hyphens; None unless it is CODE_LEN symbols
    of the alphabet. Nothing is "corrected" (an O stays wrong)."""
    if not isinstance(typed, str) or len(typed) > 40:
        return None
    t = re.sub(r"[\s-]+", "", typed).upper()
    if len(t) != CODE_LEN or any(ch not in CODE_ALPHABET for ch in t):
        return None
    return t


def _code_mac(salt_hex: str, norm: str) -> str:
    return hmac.new(bytes.fromhex(salt_hex), norm.encode("ascii"), hashlib.sha256).hexdigest()


def _code_fields(code: str) -> dict:
    salt = secrets.token_hex(16)
    return {"code_salt": salt, "code_mac": _code_mac(salt, normalize_code(code) or "")}


def _bound_meta(tf: Path) -> dict:
    """The meta of an open, emailed link for the CURRENT token, with a code.
    Raises SetupLinkError: ``no_open_link`` | ``bad_token`` | ``code_missing``."""
    want = read_token_sha(tf)
    if not want:
        raise SetupLinkError("no_open_link")
    m = read_meta(tf)                       # raises meta_unreadable / meta_malformed
    if m is None or not hmac.compare_digest(str(m["token_sha"]), want) or m.get("via") != "email":
        raise SetupLinkError("bad_token")
    if not m.get("code_mac"):
        raise SetupLinkError(
            "code_missing", "This setup link was issued before setup codes existed. "
                            "On the server, run sudo neo-setup resend for a new link and code.")
    return m


def _state_path(tf: Path, name: str) -> Path:
    return Path(tf).parent / name


def _read_state(path: Path) -> Optional[dict]:
    try:
        raw = safe_files.plain_text(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise SetupLinkError("state_unreadable") from None
    try:
        d = json.loads(raw)
    except ValueError:
        raise SetupLinkError("state_unreadable") from None
    if not isinstance(d, dict):
        raise SetupLinkError("state_unreadable")
    return d


def _attempts(tf: Path, code_id: str) -> tuple[int, bool]:
    """(wrong tries, burned) for THIS code. Counted per code, not per link: a
    web resend re-binds the same code to a new link and keeps its count."""
    st = _read_state(_state_path(tf, ATTEMPTS_FILE))
    if not st or not hmac.compare_digest(str(st.get("code_id") or ""), code_id):
        return 0, False
    n = st.get("attempts")
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise SetupLinkError("state_unreadable")
    return n, bool(st.get("burned")) or n >= CODE_MAX_ATTEMPTS


BURNED_DETAIL = ("Too many wrong setup codes. This link no longer works. On the server, "
                 "run sudo neo-setup resend for a new link and code.")


def code_state(tf: Path) -> str:
    """"ok" | "missing" | "burned" for the current link's code. Raises
    SetupLinkError on unreadable state (callers fail closed)."""
    try:
        m = _bound_meta(tf)
    except SetupLinkError as e:
        if e.code == "code_missing":
            return "missing"
        raise
    return "burned" if _attempts(tf, m["code_salt"])[1] else "ok"


def verify_code(tf: Path, typed: Optional[str], *, now: Optional[int] = None) -> str:
    """Check the terminal's setup code against the CURRENT link. Returns a
    fresh opaque proof (stored as sha256, PROOF_TTL_SECS, bound to this token
    and this code). Raises SetupLinkError: ``code_missing`` | ``code_burned``
    | ``wrong_code`` (``attempts_left``) | ``state_unreadable`` | ``bad_token``.

    The caller has already checked the raw token (``token_state == "ok"``)."""
    now = int(now if now is not None else time.time())
    lock = _state_path(tf, ".setup-code.lock")
    fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)      # concurrent guesses each count
        m = _bound_meta(tf)
        cid = m["code_salt"]
        n, burned = _attempts(tf, cid)
        if burned:
            raise SetupLinkError("code_burned", BURNED_DETAIL)
        norm = normalize_code(typed)
        ok = norm is not None and hmac.compare_digest(_code_mac(cid, norm), str(m["code_mac"]))
        if not ok:
            n += 1
            burned = n >= CODE_MAX_ATTEMPTS
            _write(_state_path(tf, ATTEMPTS_FILE),
                   json.dumps({"code_id": cid, "attempts": n, "burned": burned}), mode=0o600)
            if burned:
                raise SetupLinkError("code_burned", BURNED_DETAIL)
            raise SetupLinkError("wrong_code", "That setup code is not right.",
                                 attempts_left=CODE_MAX_ATTEMPTS - n)
        proof = secrets.token_urlsafe(32)
        _write(_state_path(tf, PROOF_FILE), json.dumps({
            "token_sha": m["token_sha"], "code_id": cid,
            "proof_sha": hashlib.sha256(proof.encode()).hexdigest(),
            "expires_at": now + PROOF_TTL_SECS}), mode=0o600)
        return proof
    finally:
        os.close(fd)


def check_proof(tf: Path, proof: Optional[str], *, now: Optional[int] = None) -> bool:
    """True only for a live proof minted for the CURRENT token AND its current
    code (``neo-setup code`` or a fresh link voids older proofs). Any doubt,
    including unreadable state, is False."""
    proof = str(proof or "")
    if not proof or len(proof) > 200:
        return False
    now = int(now if now is not None else time.time())
    try:
        m = _bound_meta(tf)
        if _attempts(tf, m["code_salt"])[1]:
            return False
        p = _read_state(_state_path(tf, PROOF_FILE))
    except SetupLinkError:
        return False
    if not p or not isinstance(p.get("expires_at"), int) or p["expires_at"] <= now:
        return False
    got = hashlib.sha256(proof.encode()).hexdigest()
    return (hmac.compare_digest(got, str(p.get("proof_sha") or ""))
            and hmac.compare_digest(str(p.get("token_sha") or ""), str(m["token_sha"]))
            and hmac.compare_digest(str(p.get("code_id") or ""), str(m["code_salt"])))


def clear_code_state(tf: Path) -> None:
    """Setup completed: drop the attempt counter, proof and lock."""
    for name in (ATTEMPTS_FILE, PROOF_FILE, ".setup-code.lock"):
        try:
            _state_path(tf, name).unlink()
        except OSError:
            pass


def request_resend(tf: Path, raw: str, *, now: Optional[int] = None) -> None:
    """The setup page's "email me a new link" (runs as the web user). Needs
    the real token (expired is fine); writes a request the root unit acts on.
    The new link only ever goes to the pinned address, and carries the SAME
    setup code (the web cannot show a new one to the terminal). Refused when
    the code is burned or missing: that needs root (``neo-setup resend``)."""
    if token_state(tf, raw, now=now) not in ("ok", "expired"):
        raise SetupLinkError("bad_token")
    # The new link re-uses this link's setup code, so there must be a live one.
    # A printed link has none to re-use (a new one could only be printed in the
    # journal), so it, too, needs root at the terminal.
    if not split_required(tf):
        raise SetupLinkError("needs_root", "On the server, run sudo neo-setup resend.")
    cs = code_state(tf)
    if cs == "burned":
        raise SetupLinkError("code_burned", BURNED_DETAIL)
    if cs == "missing":
        raise SetupLinkError("code_missing", "On the server, run sudo neo-setup resend "
                                             "for a new link and code.")
    req = {"token_sha": read_token_sha(tf), "at": int(now if now is not None else time.time())}
    _write(request_path(tf), json.dumps(req), mode=0o640)


# ---------------------------------------------------------------------------
# mint + deliver (root)
# ---------------------------------------------------------------------------

def link_for(kind: str, base: str, raw: str) -> str:
    if kind == "direct":
        return f"{base.rstrip('/')}/setup?token={raw}"
    return f"{PRIVATE_ORIGIN}/setup?token={raw}"


def mint_link(tf: Path, *, kind: str, base: str, via: str, now: Optional[int] = None,
              sends: Optional[list] = None, keep_code: bool = False) -> tuple[str, Optional[str]]:
    """A fresh token; replaces the previous one (the old link dies).

    Returns ``(raw_token, setup_code)``. An emailed link (``via="email"``)
    gets a NEW setup code, returned here once and stored only as an HMAC,
    unless ``keep_code``: then the previous link's code is re-bound to the new
    token and ``None`` comes back (the operator already holds it). A printed
    link has no setup code (its other factor is the emailed code)."""
    if kind not in KINDS or via not in VIAS:
        raise SetupLinkError("bad_kind")
    if kind == "direct" and not valid_base(base):
        raise SetupLinkError("bad_base", "a direct link needs an https:// host name")
    now = int(now if now is not None else time.time())
    tf = Path(tf)
    code: Optional[str] = None
    code_fields: dict = {}
    if via == "email":
        if keep_code:
            old = _bound_meta(tf)           # raises code_missing / bad_token: fail closed
            code_fields = {"code_salt": old["code_salt"], "code_mac": old["code_mac"]}
        else:
            code = new_code()
            code_fields = _code_fields(code)
    raw = secrets.token_hex(24)
    sha = hashlib.sha256(raw.encode()).hexdigest()
    meta = {"token_sha": sha, "expires_at": now + LINK_TTL_SECS, "via": via, "kind": kind,
            "base": base if kind == "direct" else "", "minted_at": now,
            "sends": list(sends or []), **code_fields}
    # Meta first: a crash between the two leaves the OLD token naming no meta
    # (fail closed), never a new token with no expiry.
    _write(meta_path(tf), json.dumps(meta, sort_keys=True), like=tf)
    _write(tf, sha + "\n", like=tf)
    if code is not None:
        # A new code starts with a clean counter and voids any old proof.
        for name in (ATTEMPTS_FILE, PROOF_FILE):
            try:
                _state_path(tf, name).unlink()
            except OSError:
                pass
    return raw, code


def mint(tf: Path, *, kind: str, base: str, via: str, now: Optional[int] = None,
         sends: Optional[list] = None) -> str:
    """``mint_link`` for callers that only want the token (its code, if any,
    is discarded: run ``issue_code`` for one you can show)."""
    return mint_link(tf, kind=kind, base=base, via=via, now=now, sends=sends)[0]


def issue_code(tf: Path) -> str:
    """``neo-setup code``: a fresh setup code for the CURRENT emailed link (a
    lost code, or a link minted before codes existed). The old code, its
    attempt count and any proof made with it stop working. Refused once the
    code is burned (the link is dead; ``neo-setup resend``). Root only, on the
    box; the code is returned for the terminal and stored only as an HMAC."""
    want = read_token_sha(tf)
    if not want:
        raise SetupLinkError("no_open_link")
    m = read_meta(tf)
    if m is None:
        raise SetupLinkError("legacy_link")
    if not hmac.compare_digest(str(m["token_sha"]), want):
        raise SetupLinkError("bad_token")
    if m.get("via") != "email":
        raise SetupLinkError("printed_link")
    if m.get("code_salt") and _attempts(tf, m["code_salt"])[1]:
        # Burned means the LINK is dead too: whoever guessed ten times holds
        # it. A new code on the same link would hand them ten more tries.
        raise SetupLinkError("code_burned", BURNED_DETAIL)
    code = new_code()
    m.update(_code_fields(code))
    _write(meta_path(tf), json.dumps(m, sort_keys=True), like=tf)
    for name in (ATTEMPTS_FILE, PROOF_FILE):
        try:
            _state_path(tf, name).unlink()
        except OSError:
            pass
    return code


def method() -> Optional[str]:
    from neo.core import setup_mail
    return setup_mail.method()


def send_relay(to: str, kind: str, link: str, *, client=None) -> None:
    from neo.core import setup_mail
    from neo.core.neo_feed_client import FeedClient, FeedClientError
    cl = client or FeedClient()
    if not setup_mail.relay_enrolled(cl):
        raise setup_mail.MailDeliveryError("relay_not_enrolled")
    body = json.dumps({"to": to, "kind": kind, "link": link}).encode()
    try:
        cl._call(cl._signed("POST", cl._url(RELAY_PATH), body))
    except FeedClientError as e:
        if e.status == 429:
            raise setup_mail.MailDeliveryError("relay_rate_limited") from None
        if e.status == 403:
            raise setup_mail.MailDeliveryError(
                "relay_refused", "the publisher only mails the address this box enrolled with") from None
        raise setup_mail.MailDeliveryError("relay_failed", str(e)[:200]) from None


def deliver(to: str, kind: str, link: str) -> str:
    """Mail the link; returns the method. Raises setup_mail.MailDeliveryError."""
    from neo.core import setup_mail
    subject, text, html = render(kind, link)
    m = method()
    if m == "smtp":
        try:
            setup_mail.send_smtp_message(to, subject, text, html, payload_ref="neo-setup-link")
        except RuntimeError as e:          # env_guard: VULCAN_ENV is not prod
            if isinstance(e, setup_mail.MailDeliveryError):
                raise
            raise setup_mail.MailDeliveryError(
                "send_blocked", "outbound mail is blocked on this box until "
                "VULCAN_ENV=prod is set in neo.env") from None
        return "smtp"
    if m == "relay":
        send_relay(to, kind, link)
        return "relay"
    raise setup_mail.MailDeliveryError("no_mail_delivery")


# One hint, both ways out (the install summary used to print this AND a
# second, different one): no mail needed, or set mail up. VULCAN_ENV=prod is
# only a condition of the second (env_guard blocks outbound mail elsewhere).
NO_DELIVERY_HELP = (
    "No mail is needed: run  sudo neo-setup link  to show the setup link here; the "
    "setup page then asks for a code you read on this server with  sudo neo-setup show-code.\n"
    "To email the link instead: set NEO_SMTP_URL and NEO_SMTP_FROM in " + str(_paths.env_file()) + " "
    "(outbound mail is only sent when VULCAN_ENV=prod), then run: sudo neo-setup resend")


def send(tf: Path, *, kind: str, base: str, now: Optional[int] = None,
         sends: Optional[list] = None, print_link: bool = False,
         keep_code: bool = False) -> tuple[str, str, Optional[str]]:
    """Mint + mail (or print). Returns (outcome, detail, setup_code):
    ("sent", method, code) or ("printed", link, None); raises SetupLinkError
    / MailDeliveryError. ``code`` is None when ``keep_code`` re-bound the old
    one. The code is never handed to ``deliver``: only the link travels."""
    to = admin_email(tf)
    if not to and not print_link:
        raise SetupLinkError("no_admin_email", "the installer pinned no admin email")
    raw, code = mint_link(tf, kind=kind, base=base, via="terminal" if print_link else "email",
                          now=now, sends=sends, keep_code=keep_code and not print_link)
    link = link_for(kind, base, raw)
    if print_link:
        return "printed", link, None
    how = deliver(to, kind, link)
    return "sent", how, code


# ---------------------------------------------------------------------------
# CLI: /usr/local/bin/neo-setup  (root)
# ---------------------------------------------------------------------------

def _resend_allowed(sends: list, now: int) -> bool:
    recent = [t for t in sends if isinstance(t, int) and now - t < WEB_RESEND_WINDOW]
    if len(recent) >= WEB_RESEND_LIMIT:
        return False
    return not recent or now - max(recent) >= WEB_RESEND_GAP


def _consume_request(tf: Path) -> Optional[dict]:
    p = request_path(tf)
    try:
        raw = safe_files.plain_text(p)
    except OSError:
        return None
    try:
        p.unlink()
    except OSError:
        pass
    try:
        req = json.loads(raw)
    except ValueError:
        return None
    return req if isinstance(req, dict) else None


def _nonroot_isolation_problem() -> str:
    """Why the non-root path (NEO_SETUP_ALLOW_NONROOT=1) must not run, or "".

    That path is for dev and test runs. A run whose NEO_DATA points at a scratch
    dir but which still inherits NEO_SETUP_TOKEN_FILE / NEO_SETUP_PREFILL_FILE
    from another server's environment would overwrite THAT server's setup files.
    So every file it would write must lie inside NEO_DATA. Paths
    are resolved first, so a symlink out of NEO_DATA does not count as inside.
    Root (a real install) never reaches this check."""
    from neo.core import paths
    data = os.path.realpath(paths.data())
    tf = token_file()
    named = (("NEO_SETUP_TOKEN_FILE", tf), ("NEO_SETUP_PREFILL_FILE", prefill_path(tf)),
             ("the setup-link.json beside the token file", meta_path(tf)))
    for name, p in named:
        real = os.path.realpath(p)
        if os.path.commonpath([data, real]) != data:
            return (f"neo-setup: refusing to run without root: {name} ({p}) is outside "
                    f"NEO_DATA ({paths.data()}). Unset it, or point it inside NEO_DATA, "
                    "so this run cannot overwrite another server's setup files.")
    return ""


def code_step_note() -> str:
    """What the setup page's code step will really do on THIS server. Never
    promises an email the server cannot send."""
    from neo.core import setup_code
    if not setup_code.required():
        return "The setup page asks for no code on this server."
    how = method()
    if how == "relay" or (how and os.environ.get("VULCAN_ENV") == "prod"):
        return "The setup page will ask for a code sent to the admin email."
    if how:                    # SMTP is set, but env_guard blocks every send
        return ("The setup page will ask for a code, but this server holds all outbound mail "
                "until VULCAN_ENV=prod is set in " + str(_paths.env_file()) + ".")
    if setup_code.console_allowed():
        return ("This server has no email set up, so no code is emailed: press the button on the "
                "setup page, then read the code here with  sudo neo-setup show-code")
    return ("The setup page needs an emailed code and this server cannot send email: set "
            "NEO_SMTP_URL and NEO_SMTP_FROM in " + str(_paths.env_file()) + " first.")


def printed_link_note() -> str:
    return "One-time setup link (expires in 24 hours). " + code_step_note()


def main(argv: Optional[list] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="neo-setup", description=(
        "Email the one-time Neo setup link to the administrator address pinned at install."))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send", help="mint the first link (the installer runs this)")
    s.add_argument("--kind", choices=KINDS, required=True)
    s.add_argument("--base", default="")
    s.add_argument("--print", dest="print_link", action="store_true",
                   help="show the link here instead of mailing it (the setup page then asks for a code)")
    r = sub.add_parser("resend", help="a fresh link (and a fresh setup code) to the same address")
    r.add_argument("--from-request", action="store_true", help=argparse.SUPPRESS)
    r.add_argument("--print", dest="print_link", action="store_true",
                   help="show the link here instead of mailing it (the setup page then asks for a code)")
    sub.add_parser("code", help="a fresh setup code for the link already emailed (a lost code)")
    sub.add_parser("link", help="show a fresh setup link here, no mail (same as resend --print)")
    sub.add_parser("show-code", help="the 6-digit code the setup page is waiting for, on a "
                   "server with no mail (press its button first)")
    a = ap.parse_args(argv)
    if a.cmd == "link":
        # The name a mail-less installer can point at: the operator runs it and
        # sees the link; the installer itself never prints one.
        a.cmd, a.from_request, a.print_link = "resend", False, True

    if os.geteuid() != 0 and os.environ.get("NEO_SETUP_ALLOW_NONROOT") != "1":
        print("neo-setup: run as root (sudo neo-setup ...)", file=sys.stderr)
        return 3
    if os.geteuid() != 0:
        problem = _nonroot_isolation_problem()
        if problem:
            print(problem, file=sys.stderr)
            return 3
    tf = token_file()
    now = int(time.time())
    if a.cmd == "code":
        return _cli_code(tf)
    if a.cmd == "show-code":
        return _cli_show_code(tf)
    sends: list = []
    if a.cmd == "send":
        kind, base = a.kind, (a.base or "").rstrip("/")
    else:
        if a.from_request:
            req = _consume_request(tf)
            want = read_token_sha(tf)
            if not req or not want or not hmac.compare_digest(str(req.get("token_sha") or ""), want):
                print("neo-setup: no valid resend request", file=sys.stderr)
                return 3
        if not read_token_sha(tf):
            print("neo-setup: setup is already complete (no setup link is open).", file=sys.stderr)
            return 3
        try:
            m = read_meta(tf)
        except SetupLinkError as e:
            print(f"neo-setup: {e.code}", file=sys.stderr)
            return 3
        if m is None:
            print("neo-setup: this install predates emailed setup links; rerun the installer.",
                  file=sys.stderr)
            return 3
        kind, base = m["kind"], m.get("base") or ""
        sends = [t for t in (m.get("sends") or []) if isinstance(t, int)]
        if a.from_request:
            if not _resend_allowed(sends, now):
                print("neo-setup: too many resend requests; try again later", file=sys.stderr)
                return 3
            # The web asked, and its output goes to the journal: the new link
            # must KEEP the operator's code, never mint one. A printed link
            # (no code to keep), or a burned or missing code, needs a human at
            # the terminal instead.
            try:
                cs = code_state(tf) if m.get("via") == "email" else "absent"
            except SetupLinkError as e:
                print(f"neo-setup: {e.code}", file=sys.stderr)
                return 3
            if cs != "ok":
                print(f"neo-setup: the setup code is {cs}; run sudo neo-setup resend",
                      file=sys.stderr)
                return 3
            sends.append(now)
    # Only a web request re-binds the old code; root at a terminal gets a new one.
    keep = bool(a.cmd == "resend" and a.from_request)
    to = admin_email(tf)
    try:
        outcome, detail, code = send(tf, kind=kind, base=base, now=now, sends=sends,
                                     print_link=a.print_link, keep_code=keep)
    except SetupLinkError as e:
        print(f"neo-setup: {e.code}{': ' + e.detail if e.detail else ''}", file=sys.stderr)
        return 3
    except Exception as e:  # noqa: BLE001 — MailDeliveryError and friends
        code = getattr(e, "code", type(e).__name__)
        detail = getattr(e, "detail", "")
        print(f"Could not email the setup link to {to} ({code}{': ' + detail if detail else ''}).")
        if code in ("no_mail_delivery", "send_blocked", "smtp_misconfigured", "relay_not_enrolled"):
            print(NO_DELIVERY_HELP)
        else:
            print("Try again later with: sudo neo-setup resend")
        return 2
    if outcome == "printed":
        print(printed_link_note())
        print(f"  {detail}")
        return 0
    if code:
        print(f"Check {to} to finish setup. You'll need this code: {code}")
    else:
        # --from-request (the journal): the code did not change and is never logged.
        print(f"Check {to} to finish setup. The setup code is unchanged.")
    return 0


def _cli_show_code(tf: Path) -> int:
    """Print the code the setup page is holding for a mail-less server."""
    from neo.core import setup_code
    tsha = read_token_sha(tf)
    if not tsha:
        print("neo-setup: setup is already complete (no setup link is open).", file=sys.stderr)
        return 3
    try:
        held = setup_code.read_console_code(Path(tf).parent, tsha)
    except setup_code.SetupCodeError as e:
        print(f"neo-setup: {e.code}{': ' + e.detail if e.detail else ''}", file=sys.stderr)
        return 3
    if not held:
        print("neo-setup: no code is waiting. On the setup page, press the button to get "
              "a code, then run this again (a code lasts 10 minutes).", file=sys.stderr)
        return 3
    left = max(0, int(float(held["expires_at"]) - time.time()) // 60)
    print(f"Setup page code for {setup_code.mask_email(held.get('email', ''))}: {held['code']}")
    print(f"It works once and expires in about {left} minute(s).")
    return 0


def _cli_code(tf: Path) -> int:
    try:
        code = issue_code(tf)
    except SetupLinkError as e:
        msg = {
            "no_open_link": "setup is already complete (no setup link is open).",
            "legacy_link": "this install predates emailed setup links; rerun the installer.",
            "printed_link": "this setup link was shown in a terminal; it needs no setup code. "
                            + code_step_note(),
            "code_burned": "too many wrong setup codes; this link is dead. Run: sudo neo-setup resend",
        }.get(e.code, e.code)
        print(f"neo-setup: {msg}", file=sys.stderr)
        return 3
    to = admin_email(tf)
    print(f"New setup code for the link sent to {to or 'the admin email'}: {code}")
    print("The old code no longer works.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
