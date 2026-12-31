"""Who a draft is addressed to, as a person reads it — for any app.

The super admin, looking at a card whose "To" was a raw
conversation id: "groups/user listings in an app should be a federated common
shape". The model writes whatever the app handed it — a user id, a
conversation id, ``#qa``, an email — into ``channel`` / ``to``, and the card
printed it raw.

``label_for(slug, meta)`` → ``{"label", "kind", "raw"}`` (kind is ``user`` /
``channel`` / ``group_dm`` / ``unknown``). ``humanize_body(slug, body)``
swaps the app's raw in-body mention tokens for ``@Display Name``
(display-only: the stored draft keeps the raw token so the real send still
pings).

This half is the shared mechanism: the destination precedence, the per-process
memo (``TTL`` seconds — the thread view projects every card on every poll, and
a provider round-trip per render is the fan-out the freeze storm
was made of; a failed lookup is cached too) and the never-raise contract. The
app's capability module (``neo/core/app_plugins.py``) supplies:

  * ``resolve_target(raw) -> dict``   — how its ids read to a person;
  * ``MENTION_RE``                     — its in-body mention token (group 1 =
    the id);
  * ``mention_name(id) -> str``        — that id's display name, '' if none.

An app without them gets None / the body unchanged.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Optional

from neo.core import app_plugins, card_view

log = logging.getLogger("neo.app_targets")

TTL = 600.0

_memo: dict[tuple[str, str], tuple[float, dict]] = {}
_lock = threading.Lock()


def reset() -> None:
    with _lock:
        _memo.clear()


def target_of(meta: dict) -> str:
    """The raw destination the send path will use: ``channel`` wins, then
    ``to``/``user`` — ONE resolution shared with the card renderer and
    ``draft_send`` (``neo.core.card_view.target_of``)."""
    return card_view.target_of(meta)


def has_labels(slug: str) -> bool:
    return app_plugins.hook(slug, "resolve_target") is not None


def label_for(slug: str, meta: dict) -> Optional[dict]:
    """``{"label", "kind", "raw"}`` for a draft's destination on ``slug``, or
    None when it has none (or the app resolves no labels). Memoised; never
    raises."""
    resolve = app_plugins.hook(slug, "resolve_target")
    if resolve is None:
        return None
    raw = target_of(meta)
    if not raw:
        return None
    now = time.monotonic()
    key = (slug, raw)
    with _lock:
        hit = _memo.get(key)
        if hit and now - hit[0] < TTL:
            return dict(hit[1])
    try:
        out = resolve(raw)
    except Exception as e:  # noqa: BLE001
        log.debug("app_targets: %s %r unresolved: %s", slug, raw, e)
        out = {"label": raw, "kind": "unknown", "raw": raw}
    with _lock:
        _memo[key] = (now, out)
    return dict(out)


def _mention_label(slug: str, uid: str, name_of) -> str:
    key = (slug, f"mention:{uid}")
    now = time.monotonic()
    with _lock:
        hit = _memo.get(key)
        if hit and now - hit[0] < TTL:
            return hit[1]["label"]
    try:
        name = name_of(uid)
    except Exception:  # noqa: BLE001
        name = None
    label = name if name and name != uid else ""
    with _lock:
        _memo[key] = (now, {"label": label})
    return label


def humanize_body(slug: str, body: str) -> str:
    """``body`` with the app's raw mention tokens shown as ``@Display Name``
    (cached per id, per TTL window). Never raises; falls back to the raw
    text, token by token."""
    if not body:
        return body
    plug = app_plugins.plugin(slug)
    rx = getattr(plug, "MENTION_RE", None) if plug is not None else None
    name_of = app_plugins.hook(slug, "mention_name")
    if not isinstance(rx, re.Pattern) or name_of is None:
        return body
    try:
        def _sub(m: "re.Match[str]") -> str:
            label = _mention_label(slug, m.group(1), name_of)
            return f"@{label}" if label else m.group(0)

        return rx.sub(_sub, body)
    except Exception:  # noqa: BLE001
        return body
