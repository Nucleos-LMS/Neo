"""Connecting an app is a SESSION with states, not a link.

Today ``Connect`` is ``<a href={row.start_route}>`` — a navigation with no
state. That is the reason nothing can ever come back to you for a 2FA code:
there is no object to come back to. Plaid and similar services model the connect
attempt as a session that emits events, and the wizard renders whatever the
session is currently saying.

The protocol (the owner signed off on this ladder):

    picking_method -> gathering -> launching
                   -> needs_human(sign_in | 2fa | captcha | sso)
                   -> verifying
                   -> connected | failed(reason, next_method)

``needs_human`` is ONE state with a reason, deliberately: the streamed
sign-in, the 2FA interstitial and the CAPTCHA are the same beat — Neo drove
as far as it could and is handing control back — so they are one component
keyed off the reason, not three bespoke flows.

The transitions are not new behaviour. ``browser_session._run_session``
already passes through every one of them internally; it just never emitted
them as something a UI could render. This module is the place they land.

Sessions are in-memory and per-process on purpose: a connect attempt is
bounded by one browser window being open, it holds no credential (the
credential is written by the existing capture path), and a restart should
abandon it rather than resurrect a wizard pointing at a browser that is gone.
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("neo.web.connect_session")

# A connect attempt that nobody has touched for this long is abandoned. Long
# enough to go find your phone for a 2FA code, short enough that a forgotten
# tab doesn't pin a browser forever.
TTL_SECONDS = 30 * 60
MAX_SESSIONS = 200

STATES = (
    "picking_method",
    "gathering",
    "launching",
    "needs_human",
    "verifying",
    "connected",
    "failed",
)

# Why Neo stopped and handed back. The wizard renders one component and
# swaps the copy on this.
HUMAN_REASONS = ("sign_in", "2fa", "captcha", "sso")

TERMINAL = ("connected", "failed")


@dataclass
class ConnectSession:
    id: str
    app_id: str
    app_name: str
    user: str
    ladder: list[dict[str, Any]]
    method: dict[str, Any] | None = None
    runtime: str = "auto"
    state: str = "picking_method"
    reason: str | None = None          # needs_human reason / failure code
    message: str | None = None         # one plain sentence for the user
    stream_url: str | None = None      # where the live browser is rendered
    redirect_url: str | None = None    # oauth hand-off target
    account: str | None = None         # identity once connected
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    events: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.id,
            "app_id": self.app_id,
            "app_name": self.app_name,
            "state": self.state,
            "reason": self.reason,
            "message": self.message,
            "method": self.method,
            "runtime": self.runtime,
            "stream_url": self.stream_url,
            "redirect_url": self.redirect_url,
            "account": self.account,
            "ladder": self.ladder,
            "next_method": self.next_method(),
            "terminal": self.state in TERMINAL,
            "events": self.events[-24:],
            "updated": int(self.updated),
        }

    def next_method(self) -> dict[str, Any] | None:
        """The method Neo would fall back to if the current one fails.

        Fallback is automatic rather than a different tile on the page: the
        user asked to connect an app, not to pick an auth strategy.
        """
        if not self.method:
            return None
        cur = self.method.get("rank", -1)
        later = [
            m for m in self.ladder
            if m.get("status") == "available" and m.get("rank", 99) > cur
        ]
        return sorted(later, key=lambda m: m.get("rank", 99))[0] if later else None


_LOCK = threading.Lock()
_SESSIONS: dict[str, ConnectSession] = {}


def _reap_locked() -> None:
    now = time.time()
    dead = [k for k, s in _SESSIONS.items() if now - s.updated > TTL_SECONDS]
    for k in dead:
        _SESSIONS.pop(k, None)
    # Hard cap: drop the oldest rather than grow without bound if something
    # starts sessions in a loop.
    if len(_SESSIONS) > MAX_SESSIONS:
        for k, _ in sorted(_SESSIONS.items(), key=lambda kv: kv[1].updated)[
                :len(_SESSIONS) - MAX_SESSIONS]:
            _SESSIONS.pop(k, None)


def start(*, app_id: str, app_name: str, user: str,
          ladder: list[dict[str, Any]], method: dict[str, Any] | None,
          runtime: str = "auto") -> ConnectSession:
    sess = ConnectSession(
        id="cs_" + secrets.token_urlsafe(16),
        app_id=app_id, app_name=app_name, user=user,
        ladder=list(ladder), method=method, runtime=runtime,
    )
    sess.message = (
        f"Neo is choosing how to connect {app_name}."
        if method is None else
        f"Neo will connect {app_name} with {method.get('label')}."
    )
    # Every event has the SAME shape — a consumer that has to special-case
    # the first one is a consumer that will drop it.
    sess.events.append({"state": "picking_method", "reason": None,
                        "message": sess.message, "at": int(sess.created)})
    with _LOCK:
        _reap_locked()
        _SESSIONS[sess.id] = sess
    return sess


def get(session_id: str, *, user: str | None = None) -> ConnectSession | None:
    """Fetch a session. ``user`` enforces ownership — a connect session is one
    person's sign-in attempt and nobody else may read or drive it."""
    with _LOCK:
        _reap_locked()
        sess = _SESSIONS.get(session_id)
    if sess is None:
        return None
    if user is not None and (sess.user or "").lower() != (user or "").lower():
        return None
    return sess


def note(session_id: str, state: str, *, reason: str | None = None,
         message: str | None = None, stream_url: str | None = None,
         redirect_url: str | None = None, account: str | None = None,
         method: dict[str, Any] | None = None,
         runtime: str | None = None) -> ConnectSession | None:
    """Record a transition. Called from the browser session and the OAuth
    callback — i.e. from code that already KNOWS what just happened and
    previously had no way to say so."""
    if state not in STATES:
        raise ValueError(f"unknown connect state {state!r}")
    with _LOCK:
        sess = _SESSIONS.get(session_id)
        if sess is None:
            return None
        # A terminal session stays terminal: a late frame from a browser that
        # is still closing must not un-connect a connection that landed.
        if sess.state in TERMINAL and state not in TERMINAL:
            return sess
        sess.state = state
        sess.reason = reason
        if message is not None:
            sess.message = message
        if stream_url is not None:
            sess.stream_url = stream_url
        if redirect_url is not None:
            sess.redirect_url = redirect_url
        if account is not None:
            sess.account = account
        if method is not None:
            sess.method = method
        if runtime is not None:
            sess.runtime = runtime
        sess.updated = time.time()
        sess.events.append({
            "state": state, "reason": reason,
            "message": sess.message, "at": int(sess.updated),
        })
    return sess


def fall_back(session_id: str) -> ConnectSession | None:
    """Move to the next rung. Returns the session with the new method, or
    leaves it failed when the ladder is exhausted."""
    with _LOCK:
        sess = _SESSIONS.get(session_id)
        if sess is None:
            return None
        nxt = sess.next_method()
        if nxt is None:
            sess.state = "failed"
            sess.reason = "no_method"
            sess.message = (
                f"Neo tried every way it has into {sess.app_name} and none "
                "of them is open to you yet."
            )
        else:
            sess.method = nxt
            sess.state = "picking_method"
            sess.reason = None
            sess.stream_url = None
            sess.message = f"Trying {nxt.get('label')} instead."
        sess.updated = time.time()
        sess.events.append({"state": sess.state, "reason": sess.reason,
                            "message": sess.message, "at": int(sess.updated)})
    return sess


def drop(session_id: str) -> None:
    with _LOCK:
        _SESSIONS.pop(session_id, None)


def for_user(user: str) -> list[ConnectSession]:
    with _LOCK:
        _reap_locked()
        return [s for s in _SESSIONS.values()
                if (s.user or "").lower() == (user or "").lower()]
