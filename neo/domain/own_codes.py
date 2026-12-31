"""Neo's own mails that let somebody in: password links, sign-in and setup
codes, approval links. A turn reads its person's mailbox, so without this it
could ask for a new password, read the link, sign in as the person and say yes
to its own question.

``scrub`` takes such a mail out of what a turn gets back of a provider. It
looks at the text a reader would see, however the provider packs it (HTML,
quoted-printable, base64, a whole raw message, a rewritten "safe" link).
"""
from __future__ import annotations

import base64
import binascii
import bz2
import email
import email.policy
import gzip
import html
import io
import lzma
import re
import tarfile
import urllib.parse
import zipfile
import zlib
from typing import Any

from neo.core.password_reset import SUBJECTS as _RESET
from neo.core.service_send import Refused
from neo.core.setup_link import SUBJECT as _SETUP_LINK
from neo.core.setup_mail import SUBJECT as _SETUP_CODE

#: A test renders each real mail and checks that it is caught.
SUBJECTS = (_RESET["reset"], _SETUP_LINK, _SETUP_CODE, "Your Neo sign-in code", "Your access code")
_SUBJECTS = {s.lower() for s in SUBJECTS}
#: Other companies write this one too, so there the text decides.
_COMMON = "your access code"
_COPY = re.compile(r"\s*(?:(?:\[[^\]]{1,30}\]|[a-z]{1,4}\s*:)\s*)+", re.I)

#: A whole key, or one cut short at the end of a preview.
_LINK = re.compile(r"/reset/?\?token=(?:[\w\-]{43}(?![\w\-])|[\w\-]{4,42}\s*(?:\.\.\.|\u2026|$))"
                   r"|/setup/?\?token=(?:[0-9a-f]{48}(?![\w\-])|[0-9a-f]{4,47}\s*(?:\.\.\.|\u2026|$))"
                   r"|/(?:approve|deny)/[\w\-]{40,}", re.I)
_CODE = re.compile(r"your (?:neo|neo setup) code is\W{0,20}\d"
                   r"|(?:code to )?open the shared conversation is\W{0,20}\d", re.I)
_CODE_END = re.compile(r"\d{2,6}\W{0,10}it expires in 10 minutes", re.I)
_NEO = re.compile(r"\bneo (?:setup )?code\b|shared (?:conversation|link)", re.I)
_BASE64 = re.compile(r"[A-Za-z0-9_\-+/\s]{24,}={0,2}\s*")
#: Lists of whole mails or results: one that must not be read is left out.
_LISTS = {"value", "messages", "threads", "drafts", "hits", "items", "result"}


class _Found(Exception):
    pass


def _plain(s: str) -> bool:
    joined = re.sub(r"=\r?\n", "", s)
    low = joined.lower()
    if not any(w in low for w in ("token", "approve", "deny", "code", "minutes")):
        return False
    unquoted = re.sub(r"=([0-9A-Fa-f]{2})", lambda m: chr(int(m[1], 16)), joined)
    for t in {s, joined, unquoted}:
        t = urllib.parse.unquote(urllib.parse.unquote(html.unescape(t)))
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", "", t))
        if _LINK.search(t) or _CODE.search(text) or (_CODE_END.search(text) and _NEO.search(text)):
            return True
    return False


#: How much of an archive or a PDF is unpacked to be looked at, and in how
#: many pieces. What is beyond that is not looked at.
_UNPACK, _PIECES = 60 * 1024 * 1024, 3000


def _inflated(raw: bytes, wbits: int, most: int) -> bytes:
    try:
        return zlib.decompressobj(wbits).decompress(raw, most)
    except zlib.error:
        return b""


#: A file of more parts than this is made to be slow to read, and is not handed over.
_PARTS = 20_000


def _joined(kind, raw: bytes, most: int) -> bytes:
    """What a gzip, bz2 or xz file holds, all its parts one after the other, up
    to where it breaks off."""
    if raw.count(raw[:3]) > _PARTS:
        raise _Found
    f = kind(io.BytesIO(raw))
    out = bytearray()
    try:
        while len(out) < most and (some := f.read1(min(most - len(out), 1 << 20))):
            out += some
    except (zlib.error, OSError, EOFError, lzma.LZMAError):
        pass
    return bytes(out)


def _pdf(raw: bytes, room: list):
    """The streams of a PDF, and the words in them where the file spells them
    as plain text. Links are always plain; drawn letters are not."""
    at = 0
    while (start := raw.find(b"stream", at)) >= 0:
        end = raw.find(b"endstream", start)
        if end < 0:
            return
        at = end + 9
        part = raw[start + 6:end].lstrip(b"\r\n")
        part = _inflated(part, 15, max(room[0], 1)) or part
        yield part
        words = re.findall(rb"\(((?:\\.|[^\\()])*)\)", part[:5_000_000])
        if words:
            yield b"".join(re.sub(rb"\\(.)", rb"\1", w) for w in words)


def _packed_files(raw: bytes, room: list):
    """What a zip (also a Word or Excel file), gzip, bz2, xz, tar or PDF holds."""
    if raw[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            for info in z.infolist():
                if not info.flag_bits & 1:
                    try:
                        with z.open(info) as f:
                            yield f.read(max(room[0], 0))
                    except (NotImplementedError, zipfile.BadZipFile, zlib.error, EOFError, OSError):
                        continue
    elif raw[:2] == b"\x1f\x8b":
        yield _joined(lambda f: gzip.GzipFile(fileobj=f), raw, max(room[0], 1))
    elif raw[:3] == b"BZh":
        yield _joined(bz2.BZ2File, raw, max(room[0], 1))
    elif raw[:6] == b"\xfd7zXZ\0":
        yield _joined(lzma.LZMAFile, raw, max(room[0], 1))
    elif raw[257:262] == b"ustar":
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as t:
            for m in t:
                f = t.extractfile(m) if m.isfile() else None
                if f:
                    yield f.read(max(room[0], 0))
    elif b"%PDF-" in raw[:1024]:
        yield from _pdf(raw, room)


def _in_a_package(raw: bytes, depth: int, room: list) -> bool:
    try:
        for part in _packed_files(raw, room):
            room[0] -= len(part)
            room[1] -= 1
            if holds(part, depth + 1, room):
                return True
            if room[0] <= 0 or room[1] <= 0:
                return False
    except _Found:
        return True
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, OSError, ValueError, RuntimeError):
        pass
    return False


def holds_in_part(raw: bytes) -> bool:
    """The same question about one stretch of something too large to look at
    whole: its text, and every run of base64 in it."""
    if _plain(raw.decode("utf-8", errors="replace")):
        return True
    for m in re.finditer(rb"[A-Za-z0-9+/_\-\r\n]{80,}", raw):
        whole = re.sub(rb"\s", b"", m[0]).replace(b"-", b"+").replace(b"_", b"/")
        for skip in range(4):           # the stretch may begin inside a group of four
            some = whole[skip:]
            some = some[:len(some) - (len(some) % 4 == 1)]
            text = base64.b64decode(some + b"=" * (-len(some) % 4))
            if _plain(text.decode("utf-8", errors="replace")):
                return True
    return False


def holds(data: str | bytes, depth: int = 0, room: list | None = None) -> bool:
    """True when this text, or what is packed in it, lets somebody in.
    ``room``: how many bytes and pieces may still be unpacked, for all levels."""
    room = [_UNPACK, _PIECES] if room is None else room
    if isinstance(data, bytes) and depth <= 3 and _in_a_package(data, depth, room):
        return True
    s = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    if _plain(s) or ("\0" in s[:4000] and _plain(s.replace("\0", ""))):
        return True
    if depth > 3:
        return False
    if _BASE64.fullmatch(s):
        packed = re.sub(r"\s", "", s).replace("-", "+").replace("_", "/").rstrip("=")
        try:
            if holds(base64.b64decode(packed + "=" * (-len(packed) % 4)), depth + 1, room):
                return True
        except (binascii.Error, ValueError):
            pass
    if re.search(r"^content-transfer-encoding:\s*base64", s[:5_000_000], re.I | re.M):
        msg = email.message_from_string(s, policy=email.policy.compat32)
        return any(holds(p.get_payload(decode=True) or b"", depth + 1, room)
                   for p in msg.walk() if not p.is_multipart())
    return False


def _own_subject(subject: Any, text_too: bool) -> bool:
    s = _COPY.sub("", subject, count=1).strip().lower() if isinstance(subject, str) else ""
    return s in _SUBJECTS and not (s == _COMMON and text_too)


def _walk(v: Any, key: str = "", text_too: bool = False) -> Any:
    if isinstance(v, str):
        if holds(v):
            raise _Found
        return v
    if isinstance(v, list):
        out = []
        for x in v:
            try:
                out.append(_walk(x, text_too=text_too))
            except _Found:
                if key not in _LISTS:
                    raise
        return out
    if not isinstance(v, dict):
        return v
    text_too = text_too or any(v.get(k) for k in ("body", "bodyPreview", "snippet"))
    subject = v.get("subject") if "subject" in v else (
        v.get("value") if str(v.get("name") or "").lower() == "subject" else None)
    if _own_subject(subject, text_too):
        raise _Found
    return {k: _walk(x, k, text_too) for k, x in v.items()}


def scrub(v: Any) -> Any:
    """The answer without such mails; Refused when it is about one of them."""
    try:
        return _walk(v)
    except _Found:
        raise refused() from None


def refused() -> Refused:
    return Refused("not_readable", "this mail holds a sign-in link or code of Neo itself; "
                                   "only the person may open it, in their own mail program", 403)
