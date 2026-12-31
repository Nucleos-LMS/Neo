"""Per-provider degraded breaker for routes the UI polls.

Why (Exchange Online outage): Microsoft Graph answered
502/503/504 after 3-30 s per call behind a 60 s socket timeout. Every open
draft card polls three Graph-backed routes every 5 s, each route makes
several Graph calls, so one poll took 20-80 s, the cards stacked them up,
and on HTTP/1.1 those hung polls were every connection Safari had — the
message box reported "Send timed out" against a server answering in 20 ms.

The shape, so a Slack or Google client can adopt it later unchanged:

* a client enters *poll mode* for a request (short per-call timeout, and a
  provider+scope key);
* in poll mode the first transport failure (5xx, 408, 429, timeout, socket
  error) TRIPS the breaker for ``BREAKER_SECS``;
* while it is open, poll-mode calls raise :class:`ProviderDegraded` at once
  without touching the network, and the route answers 200 with
  ``degraded: "<provider>"`` plus what the store already knows;
* calls outside poll mode (a send, a PATCH, an attachment download) are
  untouched: a real action still gets the real error.

A 4xx other than 408/429 is an ANSWER about the resource (404 = a draft
consumed, 403 = a scope), never a provider failure, and keeps its meaning.
State is per process; the key is ``(provider, scope)`` where scope is the
requester's owner scope, so one tenant's outage never blanks another's view.
"""
from __future__ import annotations

import logging
import re
import time

log = logging.getLogger("neo.provider_breaker")

BREAKER_SECS = 60.0
POLL_TIMEOUT = 8.0

_STATE: dict[tuple[str, str], dict] = {}
_HTTP_CODE = re.compile(r"HTTP (\d{3})")


class ProviderDegraded(RuntimeError):
    """Raised by a poll-mode client instead of calling a provider whose
    breaker is open (or right after the call that tripped it)."""

    def __init__(self, provider: str, scope: str, reason: str):
        RuntimeError.__init__(self, f"{provider} degraded ({scope}): {reason}")
        self.provider = provider
        self.scope = scope
        self.reason = reason


def _key(provider: str, scope: str | None) -> tuple[str, str]:
    return (str(provider or "").strip().lower(),
            (str(scope or "").strip().lower() or "*"))


def status_is_transport_failure(status: int | None) -> bool:
    """An HTTP status that means the PROVIDER failed, not the resource."""
    try:
        s = int(status or 0)
    except (TypeError, ValueError):
        return False
    return s >= 500 or s in (408, 429)


def transport_failure(exc: BaseException) -> bool:
    """Classify an exception the way the status does: a message carrying
    ``HTTP <code>`` is judged by the code; anything else (timeouts, socket
    and DNS errors, connection resets) is the provider being unreachable."""
    m = _HTTP_CODE.search(str(exc))
    if m:
        return status_is_transport_failure(int(m.group(1)))
    return True


def is_open(provider: str, scope: str | None = "*", now: float | None = None) -> bool:
    k = _key(provider, scope)
    row = _STATE.get(k)
    if not row:
        return False
    if (now if now is not None else time.time()) >= float(row.get("until") or 0):
        _STATE.pop(k, None)
        return False
    return True


def trip(provider: str, scope: str | None, reason: BaseException | str,
         now: float | None = None) -> None:
    t = now if now is not None else time.time()
    k = _key(provider, scope)
    first = not is_open(provider, scope, t)
    _STATE[k] = {"until": t + BREAKER_SECS, "since": t,
                 "reason": str(reason)[:300]}
    if first:
        log.warning("provider breaker OPEN provider=%s scope=%s for %ss: %s",
                    k[0], k[1], int(BREAKER_SECS), str(reason)[:200])


def reset(provider: str | None = None, scope: str | None = None) -> None:
    if provider is None:
        _STATE.clear()
        return
    if scope is None:
        for k in [k for k in _STATE if k[0] == _key(provider, "*")[0]]:
            _STATE.pop(k, None)
        return
    _STATE.pop(_key(provider, scope), None)


def state(provider: str, scope: str | None = "*") -> dict | None:
    """The open row (``until``, ``since``, ``reason``) or None."""
    return dict(_STATE[_key(provider, scope)]) if is_open(provider, scope) else None


def check(provider: str, scope: str | None, exc_type=ProviderDegraded) -> None:
    """Raise ``exc_type(provider, scope, reason)`` while the breaker is open."""
    row = _STATE.get(_key(provider, scope))
    if row and is_open(provider, scope):
        raise exc_type(provider, _key(provider, scope)[1],
                       f"skipped, breaker open: {row.get('reason') or ''}")
