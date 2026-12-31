# FROZEN by Slack S3: the pre-split module, verbatim from the
# deploy before it (the gate's lazy door import is re-pointed at the frozen door, and
# module paths follow the current layout). The parity tests run old vs new;
# never edit this to make one pass.
"""Who a Slack draft is addressed to, as a person reads it.

The super admin, looking at a card whose "To" said ``#UEXAMPLE01``: "Slack
not showing user names or group names … groups/user listings in an app
should be a federated common shape". The model writes whatever Slack handed
it — a user id, a conversation id, ``#qa``, an email — into ``channel`` /
``to``, and the card printed it raw with a ``#`` in front.

``label_for(meta)`` turns that into ``{"label", "kind", "raw"}``:

    UEXAMPLE01 -> {"label": "Alex Example", "kind": "user"}
    CEXAMPLE01 -> {"label": "qa",         "kind": "channel"}
    G…/D…        -> {"label": "<people>",   "kind": "group_dm"}   (via list_channels)
    #qa          -> {"label": "qa",         "kind": "channel"}
    a@b.com / a name -> {"label": as given, "kind": "user"}

Resolution goes through the same ``slack_api`` the send path uses, so the
name shown is the name the message will reach. Every lookup is memoised per
process (``TTL`` seconds): the thread view projects every card on every
poll, and a Slack round-trip per render is exactly the kind of fan-out the
freeze storm was made of. A failed lookup is cached too (as the
raw id, kind "unknown") so a dead id does not retry on every poll. Never
raises: the card falls back to the raw value, as before.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Optional

log = logging.getLogger("slack_target")

TTL = 600.0
_USER_RE = re.compile(r"^[UW][A-Z0-9]{7,}$")
_CONVO_RE = re.compile(r"^[CGD][A-Z0-9]{7,}$")
_BODY_MENTION_RE = re.compile(r"<@([UW][A-Z0-9]{7,})(?:\|[^>]*)?>")

_memo: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()


def _slack_api():
    try:
        from neo.channels.slack import slack_api  # noqa: WPS433 — the owned wrapper

        return slack_api
    except Exception:  # noqa: BLE001
        return None


def reset() -> None:
    with _lock:
        _memo.clear()


def target_of(meta: dict) -> str:
    """The raw destination the send path will use: ``channel`` wins, then
    ``to``/``user`` — the same precedence as ``draft_send._send_slack``."""
    if not isinstance(meta, dict):
        return ""
    for key in ("channel", "to", "user"):
        v = meta.get(key)
        if isinstance(v, list):
            v = v[0] if v else ""
        if isinstance(v, dict):
            v = v.get("email") or v.get("name") or ""
        v = str(v or "").strip()
        if v:
            return v
    return ""


def classify(raw: str) -> str:
    v = (raw or "").strip()
    if not v:
        return "unknown"
    if v.startswith("#"):
        return "channel"
    if _USER_RE.match(v):
        return "user"
    if _CONVO_RE.match(v):
        return "channel" if v[0] == "C" else "group_dm"
    return "user"  # an email or a name → a person, resolved on send


def _resolve(raw: str) -> dict:
    kind = classify(raw)
    v = raw.strip()
    if kind == "unknown":
        return {"label": "", "kind": kind, "raw": raw}
    if v.startswith("#"):
        return {"label": v.lstrip("#"), "kind": "channel", "raw": raw}
    api = _slack_api()
    if kind == "user" and _USER_RE.match(v):
        name = api._display_name(v) if api else v
        return {"label": name or v, "kind": "user" if name and name != v else "unknown", "raw": raw}
    if kind in ("channel", "group_dm") and _CONVO_RE.match(v):
        name: Optional[str] = None
        if api:
            if v[0] == "D":
                # A one-to-one DM: the conversation's `user` is the other party.
                who = _dm_partner(api, v)
                if who:
                    return {"label": who, "kind": "user", "raw": raw}
            try:
                name = api.channel_name(v)
            except Exception:  # noqa: BLE001
                name = None
            if name and name.startswith("mpdm-"):
                # A group DM carries a C… id too; its raw name is machine
                # junk ("mpdm-echobot--owner--…-1"). Never show that.
                kind, name = "group_dm", None
            if not name and kind == "group_dm":
                # list_channels labels a group DM by its people, the way the
                # destination picker does.
                try:
                    for row in api.list_channels():
                        if str(row.get("id") or "").upper() == v.upper():
                            name = row.get("name") or None
                            break
                except Exception:  # noqa: BLE001
                    name = None
                if not name:
                    return {"label": "Group DM", "kind": "group_dm", "raw": raw}
        return {"label": name or v, "kind": kind if name else "unknown", "raw": raw}
    # A bare name: a channel if Slack knows one by that name, else a person
    # (the send path tries the person first, then the channel — same order).
    if api and " " not in v and "@" not in v:
        try:
            if api.resolve_channel(v):
                return {"label": v.lstrip("#"), "kind": "channel", "raw": raw}
        except Exception:  # noqa: BLE001
            pass
    return {"label": v, "kind": "user", "raw": raw}


def _dm_partner(api, dm_id: str) -> Optional[str]:
    """The other person in a D… conversation, by name; None when the bot
    cannot see it."""
    try:
        info = (api._client().conversations_info(channel=dm_id) or {}).get("channel") or {}
        uid = str(info.get("user") or "")
        if uid and _USER_RE.match(uid):
            name = api._display_name(uid)
            return name if name and name != uid else None
    except Exception:  # noqa: BLE001
        return None
    return None


def label_for(meta: dict) -> Optional[dict]:
    """``{"label", "kind", "raw"}`` for a Slack draft's destination, or None
    when it has none. Memoised; never raises."""
    raw = target_of(meta)
    if not raw:
        return None
    now = time.monotonic()
    with _lock:
        hit = _memo.get(raw)
        if hit and now - hit[0] < TTL:
            return dict(hit[1])
    try:
        out = _resolve(raw)
    except Exception as e:  # noqa: BLE001
        log.debug("slack_target: %r unresolved: %s", raw, e)
        out = {"label": raw, "kind": "unknown", "raw": raw}
    with _lock:
        _memo[raw] = (now, out)
    return dict(out)


def _resolved_mention_name(uid: str) -> str:
    """The person's display name for a raw ``U…``/``W…`` id used INSIDE a
    draft body (as opposed to as the destination) — cached alongside the
    destination lookups so a body with several @mentions costs at most one
    Slack round-trip per id, per TTL window."""
    cache_key = f"mention:{uid}"
    now = time.monotonic()
    with _lock:
        hit = _memo.get(cache_key)
        if hit and now - hit[0] < TTL:
            return hit[1]["label"]
    api = _slack_api()
    name = None
    if api:
        try:
            name = api._display_name(uid)
        except Exception:  # noqa: BLE001
            name = None
    label = name if name and name != uid else ""
    with _lock:
        _memo[cache_key] = (now, {"label": label})
    return label


def humanize_body(body: str) -> str:
    """Replace raw ``<@U…>`` mention tokens inside a Slack draft BODY with
    ``@Display Name`` — the body-text counterpart to ``label_for`` above.

    A card whose destination had already been fixed still
    printed an @mention inside the message itself as the literal
    ``<@UEXAMPLE01>`` Slack sends/expects over the API: that syntax is
    correct for the ACTUAL send (Slack renders it as a ping) but meaningless
    to a human previewing the draft before approving it. Display-only —
    the stored draft keeps the raw token so the real send still pings the
    right person. Never raises; falls back to the raw text."""
    if not body:
        return body
    try:
        def _sub(m: "re.Match[str]") -> str:
            label = _resolved_mention_name(m.group(1))
            return f"@{label}" if label else m.group(0)

        return _BODY_MENTION_RE.sub(_sub, body)
    except Exception:  # noqa: BLE001
        return body
