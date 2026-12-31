"""Is the From: on an inbound message AUTHENTIC?

The email channel maps the From: address to a Neo user and runs the turn as
that user. Until this module, the only gate was the sender's DOMAIN, and a
From: header is text anyone can type: an outsider mailing the assistant with
``From: <superadmin>@<org domain>`` got a turn as the super admin wherever the
org's DMARC was not ``p=reject`` (and the mail landed anyway).

The receiving MTA (Exchange Online, since this channel reads mail through
Graph) has already done the cryptography; this reads its verdict from the
message's ``internetMessageHeaders`` and accepts exactly three things:

1. ``X-MS-Exchange-Organization-AuthAs: Internal`` -- the message was
   SUBMITTED by an authenticated mailbox of this tenant (Exchange enforces
   Send As at submission). Live intra-org mail carries ``dmarc=none`` and no
   DKIM at all, so without this every internal request would be refused.
   Exchange's header firewall strips ``X-MS-Exchange-Organization-*`` from
   mail arriving from outside, so an external sender cannot forge it.
2. ``dmarc=pass`` in the TOPMOST ``Authentication-Results`` header.
3. ``dkim=pass`` with ``header.d`` aligned to the From: domain (equal, or
   one is a subdomain of the other -- DMARC relaxed alignment).

Only the topmost ``Authentication-Results`` counts: the receiving MTA
prepends its own, so any copy further down was supplied by the sender (or an
upstream hop we do not trust). ``ARC-Authentication-Results`` is ignored for
the same reason.

No headers (a code path that did not fetch them) -> NOT verified. There is no
switch that turns this off; ``NEO_EMAIL_AUTH_REQUIRE_DMARC=1`` only makes it
STRICTER (drops rule 3, an aligned DKIM pass without a DMARC pass).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Iterable

AUTH_AS = "x-ms-exchange-organization-authas"
AUTH_RESULTS = "authentication-results"


@dataclass(frozen=True)
class Verdict:
    verified: bool
    reason: str


def _headers(msg: dict[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for h in (msg or {}).get("internetMessageHeaders") or []:
        if isinstance(h, dict):
            out.append((str(h.get("name") or "").strip().lower(),
                        str(h.get("value") or "")))
    return out


def _aligned(d: str, from_dom: str) -> bool:
    d = d.strip().lower().rstrip(".")
    f = from_dom.strip().lower().rstrip(".")
    if not d or not f:
        return False
    return d == f or d.endswith("." + f) or f.endswith("." + d)


def _results(value: str, method: str) -> Iterable[tuple[str, str]]:
    """(result, header.d) pairs for ``method`` in one AR header value."""
    # Results are ';'-separated; comments "(...)" never carry a verdict.
    for part in re.sub(r"\([^)]*\)", " ", value).split(";"):
        m = re.search(rf"(?i)(?:^|\s){method}\s*=\s*([a-z]+)", part)
        if not m:
            continue
        d = re.search(r"(?i)header\.d\s*=\s*([A-Za-z0-9.\-]+)", part)
        yield m.group(1).lower(), (d.group(1) if d else "")


def verify_sender(msg: dict[str, Any], from_addr: str) -> Verdict:
    """Verdict on whether ``from_addr`` really sent ``msg`` (a Graph message
    dict fetched with ``internetMessageHeaders`` in its $select)."""
    from_dom = (from_addr or "").rsplit("@", 1)[-1].strip().lower()
    if "@" not in (from_addr or "") or not from_dom:
        return Verdict(False, "no sender address")
    hs = _headers(msg)
    if not hs:
        return Verdict(False, "no transport headers on the message")
    for name, value in hs:
        if name == AUTH_AS and value.strip().lower() == "internal":
            return Verdict(True, "authenticated internal submission")
    top = next((v for n, v in hs if n == AUTH_RESULTS), None)
    if top is None:
        return Verdict(False, "no Authentication-Results header")
    for res, _d in _results(top, "dmarc"):
        if res == "pass":
            return Verdict(True, "dmarc=pass")
    strict = (os.environ.get("NEO_EMAIL_AUTH_REQUIRE_DMARC") or "").strip() == "1"
    if not strict:
        for res, d in _results(top, "dkim"):
            if res == "pass" and _aligned(d, from_dom):
                return Verdict(True, f"dkim=pass aligned ({d.lower()})")
    return Verdict(False, "no DMARC pass or aligned DKIM pass")
