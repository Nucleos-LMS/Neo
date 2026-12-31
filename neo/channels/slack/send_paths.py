"""Slack for a turn: what the service posts and reads on its behalf.

Runs in the Neo service only. The turn's side is ``slack_api.py``: inside a
turn its functions keep their names and results and call these.

* ``slack.post`` / ``slack.update`` / ``slack.delete`` go through the
  question in ``neo/core/service_send.py``. No question is asked for a new
  plain text in the person's own chat with Neo, which the service looks up itself.
* ``slack.api`` runs one of the read methods in ``READS``.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from slack_sdk.errors import SlackApiError

from neo.channels.slack import slack_api
from neo.core.env_guard import assert_can_send
from neo.core.service_send import (Caller, Held, NotSent, Prepared, ReadPath, Refused, SendPath,
                                   register, register_read)

ACCOUNT = "Neo's own Slack account"
MAX_TEXT = 40_000       # Slack cuts a longer text, so it would not send what was shown
MAX_DELETE = 200

#: Slack's words for "something broke on our side": it may have gone out.
_UNSURE = frozenset({"internal_error", "fatal_error", "service_unavailable", "request_timeout"})

#: What a turn may put in blocks. Nothing that can be pressed: a button made
#: by a turn could pass for one of Neo's own approval buttons.
_BLOCK_TYPES = frozenset({
    "header", "section", "divider", "context", "image", "rich_text", "rich_text_section",
    "rich_text_list", "rich_text_quote", "rich_text_preformatted", "plain_text", "mrkdwn",
    "text", "link", "emoji", "date", "color"})
# What those blocks are made of. Names show in the question, so a turn may not invent one.
_BLOCK_KEYS = frozenset({
    "type", "text", "block_id", "fields", "elements", "emoji", "verbatim", "image_url", "alt_text",
    "title", "style", "bold", "italic", "strike", "code", "indent", "offset", "border", "url", "name",
    "unicode", "skin_tone", "timestamp", "format", "fallback", "value", "level", "expand", "unsafe"})


def _super(caller: Caller) -> bool:
    from neo.core.workspace_guard import requester_is_super_admin
    return requester_is_super_admin(caller.requester, caller.store)


def _own(caller: Caller, args: dict) -> None:
    """A turn may name its own person as ``requester`` and nobody else."""
    who = args.get("requester")
    if who and str(who).strip().lower() != caller.requester:
        raise Refused("not_your_account", "a turn can only use its own person's Slack", 403)


def _as_person(caller: Caller) -> dict:
    """The Slack person behind the requester's own token. Checked with Slack,
    because SLACK_USER_TOKEN, when set, is one person's key for everybody."""
    ident = slack_api.user_token_identity(caller.requester) or {}
    if (ident.get("email") or "").strip().lower() != caller.requester or not ident.get("user_id"):
        raise Refused("connect_slack", "your own Slack is not connected", 403)
    return ident


# --- looking up who gets it ------------------------------------------------

def _bot(channel: str, method: str, **kwargs) -> Any:
    return slack_api._conversation_call(channel, None, method, {"channel": channel, **kwargs})


def _call(caller: Caller, as_user: bool, channel: str, method: str, **kwargs) -> Any:
    if as_user:
        return getattr(slack_api._user_client(caller.requester), method)(channel=channel, **kwargs)
    return _bot(channel, method, **kwargs)


def _person(uid: str) -> tuple[str, dict, bool]:
    """(what to show, Slack's record, is it a member of our own workspace)."""
    client = slack_api._client()
    u = client.users_info(user=uid).get("user") or {}
    p = u.get("profile") or {}
    home = client.auth_test().get("team_id")
    inside = bool(home) and u.get("team_id") == home and not (
        u.get("is_stranger") or u.get("is_restricted") or u.get("is_ultra_restricted")
        or u.get("is_bot") or u.get("deleted"))
    name = u.get("real_name") or p.get("real_name") or p.get("display_name") or u.get("name") or "unknown"
    label = f"{name} <{p.get('email') or 'no address'}> ({uid})"
    return (label if inside else f"{label}, a guest or outside your workspace"), u, inside


def _is_self(caller: Caller, uid: str) -> bool:
    _label, u, inside = _person(uid)
    email = str((u.get("profile") or {}).get("email") or "").strip().lower()
    return inside and email == caller.requester


def _member(caller: Caller, channel: str, info: dict) -> bool:
    try:
        me = (slack_api._client().users_lookupByEmail(email=caller.requester).get("user") or {}).get("id")
    except SlackApiError:
        return False
    if not me:
        return False
    if info.get("is_im"):
        return info.get("user") == me
    cursor = None
    while True:
        r = _bot(channel, "conversations_members", limit=200, **({"cursor": cursor} if cursor else {}))
        if me in (r.get("members") or []):
            return True
        cursor = (r.get("response_metadata") or {}).get("next_cursor") or None
        if not cursor:
            return False


def _info(caller: Caller, channel: str, as_user: bool = False, asking: bool = False) -> dict:
    """Slack's record of a conversation this person may know about. Neo sits
    in more conversations than its people do."""
    info = _call(caller, as_user, channel, "conversations_info").get("channel") or {}
    public = info.get("is_channel") and not info.get("is_private")
    # An administrator's turn reads channels, not other people's own chats.
    # Neo may still write there for them, after the question.
    admin = (asking or info.get("is_channel")) and _super(caller)
    if as_user or public or admin or _member(caller, channel, info):
        return info
    raise Refused("not_in_conversation", "you are not in that Slack conversation", 403)


def _where(caller: Caller, channel: str, as_user: bool) -> tuple[list[str], bool]:
    """(recipients to show, is it the person's own chat with Neo)."""
    info = _info(caller, channel, as_user, asking=True)
    if info.get("is_im"):
        uid = info.get("user") or ""
        return [_person(uid)[0]], not as_user and _is_self(caller, uid)
    if info.get("is_mpim"):
        r = _call(caller, as_user, channel, "conversations_members", limit=200)
        return [_person(u)[0] for u in r.get("members") or [] if u not in _self_ids()], False
    kind = "private channel" if info.get("is_private") else "channel"
    if info.get("is_ext_shared") or info.get("is_pending_ext_shared"):
        kind += " shared with another company"
    return [f"#{info.get('name') or 'unknown'} ({kind}, {channel})"], False


def _self_ids() -> set[str]:
    from neo.channels.slack import apps
    return apps.self_user_ids()


def _channel_id(caller: Caller, value: str, as_user: bool = False) -> str:
    cid = slack_api.resolve_channel(value)
    if cid and cid != value.strip():        # a name: do not tell which private ones exist
        try:
            _info(caller, cid, as_user)
        except Refused:
            cid = None
    if not cid:
        raise Refused("unresolved", f"no Slack conversation {value!r} that you and Neo can both see")
    return cid


# --- checking the request --------------------------------------------------

def _take(request: dict, allowed: dict[str, type]) -> dict:
    extra = set(request) - set(allowed)
    if extra:
        raise Refused("bad_call", f"not known here: {', '.join(sorted(map(str, extra)))}")
    out = {k: v for k, v in request.items() if v is not None}
    for k, v in out.items():
        if not isinstance(v, allowed[k]):
            raise Refused("bad_call", f"{k} has the wrong type")
    return out


def _check_blocks(value: Any) -> None:
    if isinstance(value, dict):
        kind = value.get("type")
        if (kind is not None and (not isinstance(kind, str) or kind not in _BLOCK_TYPES)) or "action_id" in value or "accessory" in value:
            raise Refused("bad_blocks", "blocks from a turn can hold text and images, nothing to press")
        if "slack_file" in value:       # only its number could be shown
            raise Refused("bad_blocks", "a picture needs an image_url, not a Slack file")
        if set(value) - _BLOCK_KEYS:
            raise Refused("bad_blocks", "blocks from a turn can hold only the usual text and image fields")
        for v in value.values():
            _check_blocks(v)
    elif isinstance(value, list):
        for v in value:
            _check_blocks(v)


def _text(value: str) -> str:
    if len(value) > MAX_TEXT:
        raise Refused("too_big", f"Slack takes at most {MAX_TEXT} characters")
    return value


def _strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [value] if isinstance(value, str) else []


def _never_shared(texts: list[str], recipients: list[str]) -> None:
    from neo.channels.share_judgment import classify_pending_share, load_rules
    if classify_pending_share("\n".join(texts), recipients, load_rules()) == "refuse":
        raise Refused("never_shared", "this matches the rules for what is never posted to others", 403)


def _pings(texts: list[str]) -> list[tuple[str, str]]:
    whole = "\n".join(texts)
    names = [_person(u)[0] for u in dict.fromkeys(re.findall(r"<@([UW][A-Z0-9]+)", whole))]
    names += [f"a group ({x})" for x in dict.fromkeys(re.findall(r"<!(channel|here|everyone|subteam\^\w+)", whole))]
    return [("Notifies", ", ".join(names))] if names else []


def _message(caller: Caller, channel: str, ts: str, thread_ts: str | None = None,
             as_user: bool = False) -> dict:
    r = _call(caller, as_user, channel, "conversations_replies", ts=thread_ts or ts,
              oldest=ts, latest=ts, inclusive=True, limit=5)
    for m in r.get("messages") or []:
        if m.get("ts") == ts:
            return m
    raise Refused("no_such_message", "that Slack message was not found", 404)


def _pressable(value: Any) -> bool:
    if isinstance(value, dict):
        # "actions" is how older attachments list their buttons.
        return "action_id" in value or bool(value.get("actions")) or any(_pressable(v) for v in value.values())
    return isinstance(value, list) and any(_pressable(v) for v in value)


def _changeable(channel: str, ts: str, thread_ts: str | None) -> tuple[str, str]:
    """(what the message to change says, its fingerprint). One of Neo's cards
    with a button is never for a turn to change: the person decides on what it says."""
    return _says(_message(None, channel, ts, thread_ts))


def _says(m: dict) -> tuple[str, str]:
    if _pressable(m.get("blocks")) or _pressable(m.get("attachments")):
        raise Refused("a_card", "a message with buttons cannot be changed from a turn", 403)
    files = [{"id": f.get("id"), "name": f.get("name") or f.get("title")} for f in m.get("files") or []]
    whole = {"text": m.get("text"), "blocks": m.get("blocks"), "attachments": m.get("attachments"),
             "files": files}
    words = [m.get("text") or ""]
    for s in _words([m.get("blocks"), m.get("attachments")]):
        if not any(s in w for w in words):
            words.append(s)
    words += [f"[file] {f['name'] or f['id']}" for f in files]
    return ("\n".join(w for w in words if w) or "(no text)",
            hashlib.sha256(json.dumps(whole, sort_keys=True).encode()).hexdigest())


def _words(value: Any) -> list[str]:
    """What a person reads in blocks and attachments, without Slack's own field values."""
    if isinstance(value, dict):
        return [w for k, v in value.items()
                for w in ([v] if isinstance(v, str) and k in _READABLE else _words(v))]
    return [w for v in value for w in _words(v)] if isinstance(value, list) else []


_READABLE = ("text", "title", "alt_text", "image_url", "url", "fallback", "pretext", "value", "footer")


def _one(marks: list[str]) -> str:
    return hashlib.sha256("".join(marks).encode()).hexdigest()


def _each(channel: str, ts: list[str], thread_ts: str | None) -> dict[str, tuple[str, str] | Refused]:
    """``_changeable`` for many messages; a thread is read once, not once per message."""
    found: dict[str, dict] = {}
    if thread_ts and len(ts) > 1:
        cursor = None
        while True:
            r = _bot(channel, "conversations_replies", ts=thread_ts, limit=200,
                     **({"cursor": cursor} if cursor else {}))
            found.update({m["ts"]: m for m in r.get("messages") or [] if m.get("ts")})
            cursor = (r.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor or all(t in found for t in ts):
                break
    out: dict[str, tuple[str, str] | Refused] = {}
    for t in ts:
        try:
            out[t] = _says(found[t]) if t in found else _changeable(channel, t, thread_ts)
        except Refused as e:
            out[t] = e
    return out


def _still(c: dict, ts: list[str]) -> None:
    """These messages are still what the person was shown. Looking sends nothing."""
    try:
        now = _one([v[1] if isinstance(v, tuple) else str(v)
                    for v in _each(c["channel"], ts, c.get("thread_ts")).values()])
    except Exception as e:  # noqa: BLE001
        raise NotSent(f"The Slack message could not be checked again ({type(e).__name__}).") from None
    if now != c["before"]:
        raise NotSent("The Slack message changed after you were asked.")


def _may_send(channel: str | None = None) -> None:
    try:
        assert_can_send("slack", target=channel)
    except RuntimeError as e:
        raise Refused("sending_is_off", str(e), 403) from None


def _slack_says(fn):
    """Slack's answers while a request is being looked at, as a refusal."""
    def run(caller, request, *files):
        try:
            return fn(caller, request, *files)
        except SlackApiError as e:
            raise Refused("slack", f"Slack said: {slack_api._slack_error(e) or 'an error'}", 502) from None
        except RuntimeError as e:       # no token: says who has to connect what
            raise Refused("no_slack", str(e), 409) from None
    return run


# --- post ------------------------------------------------------------------

@_slack_says
def _prepare_post(caller: Caller, request: dict, files: list) -> Prepared:
    r = _take(request, {"channel": str, "to": str, "text": str, "thread_ts": str, "blocks": list,
                        "unfurl": bool, "as_user": bool, "requester": str})
    _own(caller, r)
    if files:
        raise Refused("bad_call", "files cannot be posted to Slack this way")
    text, blocks, as_user = _text(r.get("text") or ""), r.get("blocks") or [], bool(r.get("as_user"))
    _check_blocks(blocks)
    texts = [text, *_strings(blocks)]
    if not any(t.strip() for t in texts):
        raise Refused("bad_call", "there is no message")
    account, content = ACCOUNT, {"text": text}
    if as_user:
        ident = _as_person(caller)
        if not slack_api.can_send_as_user(caller.requester):
            raise Refused("connect_slack", "your own Slack is not connected with the right to post", 403)
        account = f"{ident.get('name')} <{ident['email']}>, your own Slack account"
        content["as_user"] = ident["user_id"]
    target = (r.get("channel") or "").strip()
    person = (r.get("to") or "").strip()
    if bool(target) == bool(person):
        raise Refused("bad_call", "give either a channel or a person")
    if slack_api._SLACK_ID_RE.match(target):
        target, person = "", target
    if person:
        uid = slack_api.resolve_user(person)
        if not uid:
            raise Refused("unresolved", f"could not find {person!r} on Slack")
        _may_send()
        to, own = [_person(uid)[0]], not as_user and _is_self(caller, uid)
        content["person"] = uid
    else:
        content["channel"] = _channel_id(caller, target, as_user)
        _may_send(content["channel"])
        to, own = _where(caller, content["channel"], as_user)
    show, context = [("Text for notifications" if blocks else "Message", text)], []
    if r.get("thread_ts"):
        if not content.get("channel"):
            raise Refused("bad_call", "a reply needs the channel of its thread")
        content["thread_ts"] = r["thread_ts"]
        parent = _message(caller, content["channel"], r["thread_ts"], as_user=as_user)
        context.append(("In reply to", parent.get("text") or "(no text)"))
    if blocks:
        content["blocks"] = blocks
    if not own:
        _never_shared(texts, to)
        context += _pings(texts)
    # Without a yes nothing may leave Slack either: a link preview or a
    # picture makes Slack open an address that the text can carry data in.
    no_yes = own and not blocks
    content["no_link_previews"] = no_yes or r.get("unfurl") is False
    return Prepared(account=account, recipients=to, content=content, show=show, context=context,
                    title="Post in Slack", no_yes_needed="the person's own chat with Neo" if no_yes else "")


def _definite(fn, *args, **kwargs):
    """Run one write. Slack's clear "no" means nothing went out."""
    try:
        return fn(*args, **kwargs)
    except SlackApiError as e:
        # A gateway's error page is not Slack's answer: the library hands it
        # over in the same place, as a sentence.
        code = slack_api._slack_error(e) or ""
        if re.fullmatch(r"[a-z][a-z0-9_]*", code) and code not in _UNSURE and (
                int(getattr(e.response, "status_code", None) or 200) < 500):
            raise NotSent(f"Slack refused it: {code}") from None
        raise


def _ready(channel: str | None = None) -> None:
    try:
        assert_can_send("slack", target=channel)
    except RuntimeError as e:
        raise NotSent(str(e)) from None


def _perform_post(held: Held) -> dict:
    c = held.content
    as_user, app, channel = bool(c.get("as_user")), None, c.get("channel")
    if as_user:
        ident = slack_api.user_token_identity(held.requester) or {}
        if ident.get("user_id") != c["as_user"]:
            raise NotSent("Your Slack sign-in is no longer the one that was shown.")
    if not channel:
        _ready()
        app = None if as_user else slack_api._app_for(None, None)
        try:
            channel = slack_api.open_dm(c["person"], as_user=as_user, requester=held.requester, app=app)
        except Exception as e:  # noqa: BLE001 - opening a chat sends nothing
            raise NotSent(f"The chat could not be opened ({type(e).__name__}).") from None
    _ready(channel)
    r = _definite(slack_api.post_message, channel, c["text"], c.get("thread_ts"), as_user=as_user,
                  requester=held.requester, blocks=c.get("blocks"),
                  unfurl=not c.get("no_link_previews"), app=app, once=True)
    return {"ok": True, "ts": r.get("ts"), "channel": r.get("channel") or channel}


# --- change and delete -----------------------------------------------------

@_slack_says
def _prepare_update(caller: Caller, request: dict, files: list) -> Prepared:
    r = _take(request, {"channel": str, "ts": str, "text": str, "blocks": list, "thread_ts": str})
    if files or not r.get("ts") or not (r.get("text") or r.get("blocks")):
        raise Refused("bad_call", "channel, ts and text are needed")
    text, blocks = _text(r.get("text") or ""), r.get("blocks") or []
    _check_blocks(blocks)
    channel = _channel_id(caller, r.get("channel") or "")
    _may_send(channel)
    to, own = _where(caller, channel, False)
    old, was = _changeable(channel, r["ts"], r.get("thread_ts"))
    texts = [text, *_strings(blocks)]
    if not own:
        _never_shared(texts, to)
    content = {"channel": channel, "ts": r["ts"], "text": text, "before": _one([was])}
    if r.get("thread_ts"):
        content["thread_ts"] = r["thread_ts"]
    if "blocks" in r:
        content["blocks"] = blocks
    return Prepared(account=ACCOUNT, recipients=to, content=content,
                    show=[("New text", text)], context=[("Now", old)] + ([] if own else _pings(texts)),
                    title="Change a Slack message")


def _perform_update(held: Held) -> dict:
    c = held.content
    _ready(c["channel"])
    _still(c, [c["ts"]])
    _definite(slack_api._conversation_call, c["channel"], c["ts"], "chat_update",
              {k: c[k] for k in ("channel", "ts", "text", "blocks") if k in c})
    return {"ok": True}


@_slack_says
def _prepare_delete(caller: Caller, request: dict, files: list) -> Prepared:
    r = _take(request, {"channel": str, "ts": list, "thread_ts": str})
    ts = r.get("ts") or []
    if files or not ts or len(ts) > MAX_DELETE or not all(isinstance(t, str) and t for t in ts):
        raise Refused("bad_call", f"channel and 1 to {MAX_DELETE} message times are needed")
    ts = list(dict.fromkeys(ts))
    channel = _channel_id(caller, r.get("channel") or "")
    _may_send(channel)
    to, _own_chat = _where(caller, channel, False)
    every = _each(channel, ts, r.get("thread_ts"))
    old = {t: v for t, v in every.items() if isinstance(v, tuple)}
    left = [(f"Not deleted: {t}", str(v)) for t, v in every.items() if isinstance(v, Refused)]
    if not old:
        raise next(v for v in every.values() if isinstance(v, Refused))
    ts = list(old)
    content = {"channel": channel, "ts": ts, "before": _one([old[t][1] for t in ts])}
    if r.get("thread_ts"):
        content["thread_ts"] = r["thread_ts"]
    return Prepared(account=ACCOUNT, recipients=to, show=[], title="Delete from Slack", content=content,
                    context=[(f"Delete {t}", old[t][0]) for t in ts] + left)


def _perform_delete(held: Held) -> dict:
    channel, gone, last = held.content["channel"], [], None
    _ready(channel)
    _still(held.content, held.content["ts"])
    for ts in held.content["ts"]:
        try:
            _definite(slack_api._conversation_call, channel, ts, "chat_delete",
                      {"channel": channel, "ts": ts})
            gone.append(ts)
        except NotSent as e:        # somebody else's message, or already gone
            last = e
    if not gone and last:
        raise last
    skipped = len(held.content["ts"]) - len(gone)
    return {"ok": True, "deleted": gone, "skipped": skipped,
            **({"note": f"{skipped} of {len(gone) + skipped} could not be deleted."} if skipped else {})}


# --- reads -----------------------------------------------------------------

_PAGE = ("cursor", "limit")
_SPAN = (*_PAGE, "oldest", "latest", "inclusive")
#: Method -> the arguments a turn may give. Nothing here writes, apart from
#: opening a chat with one person, which nobody is told about.
READS: dict[str, tuple[str, ...]] = {
    "auth_test": (),
    "conversations_history": ("channel", *_SPAN),
    "conversations_info": ("channel", "include_num_members"),
    "conversations_list": (*_PAGE, "types", "exclude_archived"),
    "conversations_members": ("channel", *_PAGE),
    "conversations_open": ("users",),
    "conversations_replies": ("channel", "ts", *_SPAN),
    "emoji_list": (),
    "files_info": ("file",),
    "pins_list": ("channel",),
    "reactions_get": ("channel", "timestamp", "full"),
    "search_messages": ("query", "count", "sort", "sort_dir", "page", "cursor"),
    "team_info": (),
    "usergroups_list": ("include_users",),
    "users_conversations": (*_PAGE, "types", "exclude_archived"),
    "users_info": ("user",),
    "users_list": _PAGE,
    "users_lookupByEmail": ("email",),
}


def _api(caller: Caller, args: dict) -> dict:
    r = _take(args, {"method": str, "kwargs": dict, "as_user": bool, "requester": str})
    _own(caller, r)
    method, kwargs, as_user = r.get("method") or "", dict(r.get("kwargs") or {}), bool(r.get("as_user"))
    if method not in READS:
        raise Refused("not_a_read", f"{method} is not a Slack read. To send, use slack_api.post_message, "
                                    "send_dm, update_message or delete_message", 403)
    if set(kwargs) - set(READS[method]):
        raise Refused("bad_call", f"{method} takes only: {', '.join(READS[method]) or 'nothing'}")
    kwargs = {k: v for k, v in kwargs.items() if v is not None}
    if method == "conversations_open":
        users = kwargs.get("users")
        kwargs["users"] = users = [users] if isinstance(users, str) else users
        if not (isinstance(users, list) and len(users) == 1
                and slack_api._SLACK_ID_RE.match(str(users[0]))):
            raise Refused("bad_call", "one person at a time")
    try:
        if as_user:
            _as_person(caller)
            out = getattr(slack_api._user_client(caller.requester), method)(**kwargs)
        elif "channel" in READS[method]:
            channel = str(kwargs.get("channel") or "")
            if not slack_api._is_conversation_id(channel):
                raise Refused("bad_call", "a conversation id is needed")
            _info(caller, channel)
            out = slack_api._conversation_call(channel, kwargs.get("ts"), method, kwargs)
        else:
            everything = _super(caller)
            if method in ("files_info", "users_conversations") and not everything:
                raise Refused("own_slack_only", "connect your own Slack for this", 403)
            if method == "files_info" and not _file_seen(caller, str(kwargs.get("file") or "")):
                raise Refused("not_in_conversation", "that file is not in a conversation you can read", 403)
            client = (slack_api._app_client(slack_api._app_for(None, None))
                      if method == "conversations_open" else slack_api._client())
            out = getattr(client, method)(**kwargs)
            if method in ("conversations_list", "users_conversations"):
                # Never who Neo has private chats with; private channels for an administrator.
                out = {**_plain(out), "channels": [
                    c for c in out.get("channels") or []
                    if not (c.get("is_im") or c.get("is_mpim"))
                    and (everything or (c.get("is_channel") and not c.get("is_private")))]}
    except SlackApiError as e:
        return {"slack_error": slack_api._slack_error(e) or "error"}
    except RuntimeError as e:       # no token: says who has to connect what
        raise Refused("no_slack", str(e), 409) from None
    return {"data": _plain(out)}


def _file_seen(caller: Caller, file: str) -> bool:
    """Is the file somewhere this person may read? Neo gets files in everyone's chats."""
    f = slack_api._client().files_info(file=file).get("file") or {}
    for c in [*(f.get("channels") or []), *(f.get("groups") or []), *(f.get("ims") or [])]:
        try:
            _info(caller, c)
            return True
        except (Refused, SlackApiError):
            continue
    return False


def _plain(resp: Any) -> dict:
    data = getattr(resp, "data", resp)
    if not isinstance(data, dict):
        raise Refused("slack", "Slack's answer could not be read", 502)
    return data


def _connected(caller: Caller, args: dict) -> dict:
    _own(caller, _take(args, {"requester": str}))
    return {"connected": slack_api.has_user_token(caller.requester),
            "scopes": sorted(slack_api._user_scopes(caller.requester))}


register(SendPath("slack.post", _prepare_post, _perform_post, "slack"))
register(SendPath("slack.update", _prepare_update, _perform_update, "slack"))
register(SendPath("slack.delete", _prepare_delete, _perform_delete, "slack"))
register_read(ReadPath("slack.api", _api))
register_read(ReadPath("slack.connected", _connected))
