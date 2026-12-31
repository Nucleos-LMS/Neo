"""Who a Slack draft is addressed to, as a person reads it: Slack's half of
``neo.domain.app_targets`` (the memo, the destination precedence and the
never-raise contract are the shared half).

    UEXAMPLE01 -> {"label": "Alex Example", "kind": "user"}
    CEXAMPLE01 -> {"label": "qa",           "kind": "channel"}
    G…/D…      -> {"label": "<people>",     "kind": "group_dm"}  (via list_channels)
    #qa        -> {"label": "qa",           "kind": "channel"}
    a@b.com / a name -> {"label": as given, "kind": "user"}

Resolution goes through the same ``slack_api`` the send path uses, so the
name shown is the name the message will reach.
"""
from __future__ import annotations

import re
from typing import Optional

from neo.domain import app_targets

SLUG = "slack"

TTL = app_targets.TTL
_USER_RE = re.compile(r"^[UW][A-Z0-9]{7,}$")
_CONVO_RE = re.compile(r"^[CGD][A-Z0-9]{7,}$")
#: a raw ``<@U…>`` mention inside a message body (group 1 = the user id)
MENTION_RE = re.compile(r"<@([UW][A-Z0-9]{7,})(?:\|[^>]*)?>")

target_of = app_targets.target_of


def _slack_api():
    try:
        from neo.channels.slack import slack_api

        return slack_api
    except Exception:  # noqa: BLE001
        return None


def reset() -> None:
    app_targets.reset()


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


def resolve_target(raw: str) -> dict:
    """The app_targets hook: one raw Slack destination → label dict."""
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
                # junk ("mpdm-bot--alex--jordan-1"). Never show that.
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


_resolve = resolve_target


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


def mention_name(uid: str) -> Optional[str]:
    """The app_targets hook: a ``<@U…>`` id's display name, or None."""
    api = _slack_api()
    if not api:
        return None
    try:
        return api._display_name(uid)
    except Exception:  # noqa: BLE001
        return None


def label_for(meta: dict) -> Optional[dict]:
    """``{"label", "kind", "raw"}`` for a Slack draft's destination, or None
    when it has none. Memoised; never raises."""
    return app_targets.label_for(SLUG, meta)


def humanize_body(body: str) -> str:
    """Raw ``<@U…>`` tokens in a Slack draft BODY shown as ``@Display Name``
    — display-only; the stored draft keeps the raw token so the real send
    still pings. Never raises."""
    return app_targets.humanize_body(SLUG, body)
