"""ONE OUTBOUND DOOR per app: every byte Neo puts into an app's conversation
leaves through here, attributable to a host-verified human.

This is the provider-free half of the one-door rule (D2/S2). The provider half -- the function that actually puts a message on
the app's wire, and its size limit -- lives in the app's capability module
(``neo.domain.app_plugins.<slug>``, see ``neo/core/app_plugins.py``) and is
handed in as ``send``. Nothing here names a provider; everything that varies
per app is DERIVED from the slug:

  * ``transmit(channel=<slug>)`` -- the G4 choke point counts it per app;
  * the soak switch ``NEO_<SLUG>_TRANSMIT_ENFORCE``;
  * the log tag ``<slug>-transmit``.

``armed_by`` is the HOST-resolved human the send is attributable to (the
turn's requester for a reply, the tapping human for a card, the stored
requester for a recovery post). Nothing the MODEL emits may reach it.

SOAK MODE: while ``enforcing(slug)`` is off, a send that WOULD be refused is
logged at ERROR (``<slug>-transmit WOULD REFUSE``) and sent anyway. Once on,
refusals are real (``TransmitRefused``). ``unarmed="send"`` declares a caller
that must deliver even with no human on record (the recovery reaper); it is
logged at WARNING and never refused.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Iterator, Optional

from neo.core.config import env_get
from neo.core.transmit import TransmitRefused, host_armed_identity, transmit

log = logging.getLogger("neo.outbound")

_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")

#: A message <= this is sent as one post when the app sets no limit of its own.
DEFAULT_MAX_CHARS = 3500


def _slug(slug: str) -> str:
    if not isinstance(slug, str) or not _SLUG_RE.fullmatch(slug):
        raise ValueError(f"not an app slug: {slug!r}")
    return slug


def enforce_env(slug: str) -> str:
    """The env switch that turns ``slug``'s soak refusals into real ones."""
    return f"NEO_{_slug(slug).upper()}_TRANSMIT_ENFORCE"


def enforcing(slug: str) -> bool:
    """True once refusals are real. Read per call so a flip needs no restart."""
    return (env_get(enforce_env(slug)) or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def post(
    slug: str,
    *,
    send: Callable[[], Any],
    channel: str,
    armed_by: Optional[str],
    task_number: Optional[int] = None,
    payload_ref: Optional[str] = None,
    unarmed: str = "refuse",
) -> Any:
    """Run ``send`` (the app's own one-message sender, already bound to the
    message) through the arming rule. Returns whatever ``send`` returns.

    Raises :class:`TransmitRefused` when ``slug`` is enforcing and
    ``armed_by`` is not a host-armed identity; in soak mode it logs that
    refusal and sends anyway."""
    tag = f"{_slug(slug)}-transmit"
    ident = host_armed_identity(armed_by)
    if ident is None:
        if unarmed == "send":
            log.warning(
                "%s UNATTRIBUTED (allowed: %s): channel=%s task=%s "
                "payload=%r armed_by=%r",
                tag, unarmed, channel, task_number, payload_ref, armed_by,
            )
            return send()
        if not enforcing(slug):
            log.error(
                "%s WOULD REFUSE (soak mode — sending anyway): "
                "channel=%s task=%s payload=%r armed_by=%r. Set %s=1 to "
                "enforce once these stop appearing.",
                tag, channel, task_number, payload_ref, armed_by,
                enforce_env(slug),
            )
            return send()
    return transmit(
        channel=slug, armed_by=armed_by, send=send,
        recipients=[channel], payload_ref=payload_ref,
        task_number=task_number,
    )


def split_chunks(text: str, limit: int) -> Iterator[str]:
    """Split ``text`` into <= ``limit`` windows, each cut at its last newline
    when that newline is past the window's midpoint, so a long answer stays
    readable. Concatenating the chunks gives back ``text`` exactly."""
    pos = 0
    while pos < len(text):
        chunk = text[pos : pos + limit]
        if pos + limit < len(text):
            nl = chunk.rfind("\n")
            if nl > limit // 2:
                chunk = chunk[:nl]
        yield chunk
        pos += len(chunk)


def post_chunked(
    *, post_one: Callable[..., Any], text: str, limit: int = DEFAULT_MAX_CHARS,
    **kw: Any,
) -> Any:
    """``post_one(text=chunk, **kw)`` per chunk of ``text``. Returns the FIRST
    response (the one a caller records an id from). Empty text is a no-op,
    not an empty message."""
    if not text:
        return None
    first = None
    for chunk in split_chunks(text, limit):
        resp = post_one(text=chunk, **kw)
        if first is None:
            first = resp
    return first


def post_probe(slug: str, *, send: Callable[[], Any], channel: str,
               reason: str) -> Any:
    """A machine liveness marker -- NOT a message to a human, never model
    output or task content, so there is no identity to arm it with. It still
    leaves through the app's own sender (and so its env guard), and it is
    logged as what it is. Each app pins its own caller set."""
    log.info("%s probe: channel=%s reason=%s", f"{_slug(slug)}-transmit",
             channel, reason)
    return send()


__all__ = [
    "DEFAULT_MAX_CHARS",
    "TransmitRefused",
    "enforce_env",
    "enforcing",
    "post",
    "post_chunked",
    "post_probe",
    "split_chunks",
]
