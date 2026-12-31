"""Which directory may speak for an email address in a Microsoft sign-in.

With sign-in open to every directory ("common" and the like), a token is
genuine but its email is only what THAT directory's admin typed: anyone can
make a directory and put someone else's address in it. So the directory that
signed must be the one that owns the address's domain, which Microsoft
publishes per domain. A personal Microsoft account proves its address to
Microsoft, but only counts where no company directory owns the domain.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request

PERSONAL = "9188040d-6c67-4c5b-b112-36a304b66dad"      # every personal account signs with this
# Microsoft's own directories that hold the public mail domains (looked up
# 2026-12-29: outlook.com; hotmail/live/msn/gmail/yahoo.com).
_PUBLIC_MAIL_OWNERS = {PERSONAL, "f8cdef31-a31e-4b4a-93e4-5f571e91255a",
                       "9cd80435-793b-4f48-844b-6b3f37d1c1f3"}
_PUBLIC_MAIL = {"icloud.com", "me.com", "mac.com"}     # held by some other directory
_DOMAIN = re.compile(r"(?=.{4,253}\Z)[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
                     r"(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+\Z")
_ISSUER = re.compile(r"https://(?:login\.microsoftonline\.com|sts\.windows\.net)/"
                     r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:/v2\.0)?/?\Z", re.I)
_KEEP = 600
_seen: dict[str, tuple[float, str]] = {}
_lock = threading.Lock()


class Unknown(RuntimeError):
    """Microsoft could not be asked who owns the domain."""


def _ask(domain: str) -> tuple[int, str]:
    url = f"https://login.microsoftonline.com/{domain}/v2.0/.well-known/openid-configuration"
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            return r.status, r.read(65536).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(65536).decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        raise Unknown(type(e).__name__) from e


def owner_of(domain: str) -> str:
    """The id of the directory that owns ``domain``, or "" when none does.
    Raises Unknown when the answer is anything else."""
    now = time.monotonic()
    with _lock:
        hit = _seen.get(domain)
        if hit and now - hit[0] < _KEEP:
            return hit[1]
    status, body = _ask(domain)
    owner = None
    if status == 200:
        try:
            m = _ISSUER.match(str(json.loads(body).get("issuer") or ""))
        except (ValueError, AttributeError):
            m = None
        owner = m.group(1).lower() if m else None
    elif status == 400 and "AADSTS90002" in body:      # "tenant not found"
        owner = ""
    if owner is None:
        raise Unknown(f"status {status}")
    with _lock:
        if len(_seen) > 500:
            _seen.clear()
        _seen[domain] = (now, owner)
    return owner


def may_speak_for(tid: str, email: str) -> bool:
    """True when a sign-in from directory ``tid`` may claim ``email``."""
    tid = str(tid or "").strip().lower()
    name, at, domain = str(email or "").strip().lower().rpartition("@")
    if not tid or not at or not name or not _DOMAIN.match(domain):
        return False
    owner = owner_of(domain)
    if tid == PERSONAL:
        return not owner or owner in _PUBLIC_MAIL_OWNERS or domain in _PUBLIC_MAIL
    return bool(owner) and tid == owner
