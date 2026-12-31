"""Shared by the mail, calendar and file send paths (``held_graph``,
``held_google``): whose account a request may use, reading a request's address
the same way the judge and the sender see it, and what the person is shown.
Runs in the service. See ``neo/core/service_send.py``.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import threading
import urllib.parse
from contextlib import contextmanager
from html.parser import HTMLParser
from typing import Any

from neo.core.service_send import File, NotSent, Refused

#: Taken by every draft change a turn asks for and by every send that reads a
#: draft back first, so a draft cannot change between the check and the send.
#: One lock for all mailboxes: a draft can be named in more than one way.
#: It covers this process only; the web service is one process.
_DRAFTS = threading.RLock()

#: An id that means one path segment to every server, however it decodes it.
PLAIN_ID = re.compile(r"[A-Za-z0-9_=\-]{1,600}")
MAX_ANSWER = 60_000_000


@contextmanager
def drafts_held(timeout: float = 100):
    if not _DRAFTS.acquire(timeout=timeout):
        raise NotSent("Another mail is being sent. Try again.")
    try:
        yield
    finally:
        _DRAFTS.release()


def switched_on(requester: str, a: Any) -> bool:
    """False for a connection somebody paused (its enable flag is gone). A turn
    cannot see the flag files, so the service has to look."""
    from neo.core import connections
    flags = [connections.flag_path(requester, a.slug)]
    if a.account is not None:
        flags.append(connections.flag_path(requester, a.slug, account=a.account))
    return any(f is None or f.exists() for f in flags)


def own_accounts(requester: str, protocols: tuple[str, ...]) -> list:
    """The person's OWN connections that speak one of ``protocols``."""
    from neo.domain import calendars, capabilities, mail
    out, seen = [], set()
    for mod in (mail, calendars):
        for a in capabilities.own_accounts(requester, mod.CAPABILITY, mod._declared_providers()):
            if a.protocol in protocols and a.key not in seen and switched_on(requester, a):
                seen.add(a.key)
                out.append(a)
    return out


def pick_account(requester: str, protocols: tuple[str, ...], wanted: Any):
    """One of the person's own accounts. ``wanted`` is a key, a slug, an
    address, or the name of the token file old code still passes."""
    from neo.domain import capabilities
    owns = own_accounts(requester, protocols)
    if not owns:
        raise Refused("not_connected", "this person has not connected such an account", 403)
    want = str(wanted or "").strip()
    got = capabilities.select(owns, want or None)
    if got is None:
        named = [a for a in owns if a.token_path and getattr(a.token_path, "name", "") == want]
        got = named[0] if len(named) == 1 else None
    if got is None:
        raise Refused("not_connected", "this person has no such account of their own", 403)
    return got


def same_person(named: Any, requester: str) -> bool:
    from neo.core.connections import canonical_user
    def one(who: str) -> str:
        return canonical_user(email=who) or who
    return one(str(named or "").strip().lower()) == one(requester)


def is_super(requester: str) -> bool:
    from neo.domain.org_people import is_super_admin_email
    return is_super_admin_email(requester)


def read_address(path: Any) -> tuple[list[str], list[tuple[str, str]]]:
    """(decoded segments, query pairs) of a relative address, or Refused.

    Decoded ONCE. Whatever could be read as another address by the server
    (dot segments, backslash, control characters, an empty segment) ends here."""
    raw = str(path or "")
    if not raw or len(raw) > 16_000 or "://" in raw or "#" in raw:
        raise Refused("bad_address", "the address must be a relative one")
    head, _, query = raw.partition("?")
    segs = [urllib.parse.unquote(s, errors="strict") if "%" in s else s
            for s in head.strip("/").split("/")]
    for s in segs:
        if (not s or s.strip() in (".", "..") or "\\" in s
                or any(ord(c) < 32 or ord(c) == 127 for c in s)):
            raise Refused("bad_address", "the address has a part that is not allowed")
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    if any(ord(c) < 32 or ord(c) == 127 for k, v in pairs for c in k + v):
        raise Refused("bad_address", "the address has a part that is not allowed")
    return segs, pairs


def write_address(segs: list[str], pairs: list[tuple[str, str]], safe: str = "()':,@!$=;*+") -> str:
    out = "/".join(urllib.parse.quote(s, safe=safe) for s in segs)
    return out + ("?" + urllib.parse.urlencode(pairs) if pairs else "")


def no_slash_inside(segs: list[str]) -> None:
    """For a write: no decoded part may hold a separator of its own."""
    if any("/" in s or "?" in s for s in segs):
        raise Refused("bad_address", "an id in the address holds a slash")


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table", "blockquote"):
            self.out.append("\n")
        for k, v in attrs:
            if v and k in ("href", "src", "background", "action"):
                self.out.append(f" <{v[:2000]}> " if not v.startswith("data:") else " <picture> ")

    def handle_data(self, data):
        self.out.append(data)


def html_text(html: str) -> str:
    """All text of a page with where its links lead, hidden parts included."""
    p = _Text()
    try:
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001 - the source itself is shown as well
        return html
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t\r\xa0]+", " ", "".join(p.out))).strip()


def lift_files(body: Any, files: list[File]) -> Any:
    """Take ``contentBytes`` out of a JSON body, so files are shown as files.
    ``put_files_back`` is the way back."""
    if isinstance(body, list):
        return [lift_files(x, files) for x in body]
    if not isinstance(body, dict):
        return body
    out = {}
    for k, v in body.items():
        if k == "contentBytes":
            if not isinstance(v, str):
                raise Refused("bad_files", "an attachment is not base64")
            try:
                data = base64.b64decode(v, validate=True)
            except (binascii.Error, ValueError):
                raise Refused("bad_files", "an attachment is not base64") from None
            files.append(File(str(body.get("name") or "attachment"), data))
            out[k] = {"file": len(files)}
        else:
            out[k] = lift_files(v, files)
    return out


def put_files_back(body: Any, files: list[File]) -> Any:
    if isinstance(body, list):
        return [put_files_back(x, files) for x in body]
    if not isinstance(body, dict):
        return body
    return {k: base64.b64encode(files[v["file"] - 1].data).decode()
            if k == "contentBytes" and isinstance(v, dict) else put_files_back(v, files)
            for k, v in body.items()}


_ADDRESS = re.compile(r"[^\s<>\"'()\[\],;:]+@[^\s<>\"'()\[\],;:]+\.[^\s<>\"'()\[\],;:]+")


def addresses_in(body: Any, skip: tuple[str, ...] = ("content", "contentBytes", "body")) -> list[str]:
    """Every mail address a JSON body names, outside its message texts."""
    out: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                if k not in skip or isinstance(x, dict):
                    walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, str):
            out.extend(_ADDRESS.findall(v))
    walk(body)
    return list(dict.fromkeys(out))


def file_preview(f: File) -> list[tuple[str, str]]:
    try:
        text = f.data.decode("utf-8")
    except UnicodeDecodeError:
        return []
    return [("Text of the file", text)] if text.strip() and len(text) < 100_000 else []


def answer(status: int, raw: bytes, clean=None, mail: bool = False) -> dict:
    """What the turn gets back of a provider's answer: status and body.
    ``mail``: it may hold mail, so Neo's own sign-in mails are left out."""
    from neo.domain import own_codes
    raw = raw or b""
    if len(raw) > MAX_ANSWER:
        raise Refused("too_big", "the answer is too large", 413)
    whole = None
    if (clean or mail) and raw.lstrip()[:1] in (b"{", b"["):
        try:
            whole = json.loads(raw)
        except ValueError:
            pass
    if whole is not None:
        whole = clean(whole) if clean else whole
        raw = json.dumps(own_codes.scrub(whole) if mail else whole).encode()
    elif mail and own_codes.holds(raw):
        raise own_codes.refused()
    return {"status": int(status), "b64": base64.b64encode(raw).decode()}


def written(status: int, raw: bytes, clean=None, mail: bool = False) -> dict:
    """A write's answer: refused by the provider means nothing went out."""
    if 400 <= status < 500 and status != 408:
        code = ""
        try:
            err = json.loads(raw).get("error") or {}
            code = str(err.get("code") or err.get("status") or "")[:80]
        except (ValueError, AttributeError):
            pass
        raise NotSent(f"HTTP {status} {code}".strip())
    if not 200 <= status < 300:
        raise RuntimeError("the provider did not confirm")
    try:
        return answer(status, raw, clean, mail)
    except Refused:
        return {"status": status, "b64": ""}      # it did go out
