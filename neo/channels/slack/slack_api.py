"""OWNED Slack send wrapper — bypasses the flaky claude.ai Slack MCP.

The Slack MCP is frequently absent inside the spawned subprocess (it depends
on the claude.ai connector being live in that session). When Neo needs to
actually deliver a Slack message/DM, it should use THIS module instead: a thin
wrapper over the bot's own ``SLACK_BOT_TOKEN`` (the same token ``bot.py`` uses
via ``App(token=os.environ["SLACK_BOT_TOKEN"])``), so it works regardless of
MCP availability.

Import-safe: nothing here touches the network or reads the token at import
time. The token is read lazily inside ``_client()`` on first send.

Typical use::

    from neo.channels.slack.slack_api import send_dm, post_message
    send_dm("Alex Example", "Running 5 late, sorry!")
    post_message(channel_id, "posted to the channel")

INSIDE A TURN there is no Slack key. The same functions work there: reads run
in the Neo service, and a post, edit or delete is shown to the person first
and sent by the service after their yes (``send_paths.py``). Until then they
raise ``turn_send.NotSentYet``; do not call again, the yes still sends it.
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import json
import logging
import os
import re
from pathlib import Path
from typing import Optional

from neo.core import turn_send
from neo.core.env_guard import assert_can_send

from slack_sdk import WebClient

log = logging.getLogger(__name__)


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# A Slack user id: U… (member) or W… (enterprise user). Already-resolved — don't
# re-resolve it via email/name (that scan can't match an id and fails the send).
_SLACK_ID_RE = re.compile(r"^[UW][A-Z0-9]{6,}$")


def _wc(token: str) -> WebClient:
    """WebClient that waits out ONE Slack 429 (Retry-After) instead of failing.

    Bot reads share a per-method budget with neo-slack.service's backup pollers;
    without this a turn's ``conversations.history`` simply failed with
    ``ratelimited`` and callers that swallow errors read it as "no access"
    (a scan of many channels got history from only a few).
    """
    client = WebClient(token=token)
    try:
        from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
        client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=1))
    except Exception:  # an SDK without http_retry: plain client, same as before
        pass
    return client


class _TurnClient:
    """What a turn holds in place of a WebClient: the same read methods, run by
    the service (``send_paths.READS``). It has no key and cannot write."""

    token = None

    def __init__(self, as_user: bool = False, requester: Optional[str] = None):
        self._who = {"as_user": as_user, "requester": requester}

    def __getattr__(self, method: str):
        if method.startswith("_"):
            raise AttributeError(method)

        def call(**kwargs):
            got = turn_send.read("slack.api", {"method": method, "kwargs": kwargs, **self._who})
            if "slack_error" in got:
                from slack_sdk.errors import SlackApiError
                raise SlackApiError(f"Slack said: {got['slack_error']}",
                                    {"ok": False, "error": got["slack_error"]})
            return got["data"]
        return call


#: This app's record slug. Every credential below resolves through the
#: GENERIC accessor (neo/domain/app_credentials.py) by this slug — the slack
#: app record (neo/domain/app_records/slack.json) says what the token blob
#: looks like, who may use it, and which org credentials the app runs on.
APP_SLUG = "slack"
#: The pre-vault homes of the tokens, kept as FALLBACK / test override. The
#: names live here (trusted code), never in the record.
BOT_TOKEN_ENV = "SLACK_BOT_TOKEN"
USER_TOKEN_ENV = "SLACK_USER_TOKEN"


def _app_credentials():
    from neo.domain import app_credentials  # noqa: WPS433 — lazy, import-safe
    return app_credentials


def bot_token() -> str:
    """The bot's own token (xoxb-), or ''. The record's ``bot`` org
    credential from the vault when one is set, else ``SLACK_BOT_TOKEN``.
    A turn has none."""
    if turn_send.in_turn():
        return ""
    apps = _apps()
    dead = bool(apps is not None and apps.is_unusable(apps.ECHO))
    try:
        tok = "" if dead else _app_credentials().org_token(
            APP_SLUG, "bot", env_fallback=BOT_TOKEN_ENV)
    except Exception:  # noqa: BLE001 — accessor unavailable: env, as always
        tok = "" if dead else (os.environ.get(BOT_TOKEN_ENV) or "").strip()
    if tok or apps is None:
        return tok
    # The org's one app may sit in the other slot (any single app works, no
    # fixed bot names): use whichever app token resolves.
    try:
        return apps.bot_token(apps.NEO)
    except Exception:  # noqa: BLE001
        return ""


def _client() -> WebClient:
    """Build a WebClient from the bot's own token.

    Resolves the token lazily (not at import) so importing this module never
    requires the env or the vault — keeps it test/import-safe.
    """
    if turn_send.in_turn():
        return _TurnClient()
    token = bot_token()
    if not token:
        raise RuntimeError(
            "SLACK_BOT_TOKEN is not set; cannot use the owned Slack wrapper. "
            "It lives in the instance env file (or the vault's "
            "system secret app:slack:bot)."
        )
    return _wc(token)


# --- Which Slack APP sends (two bot apps can overlap) ----------
#
# A conversation is answered by the bot it was addressed to. Intake records
# that as a binding (neo/channels/slack/apps.py); every send/edit/delete/read
# of a CONVERSATION below resolves its token from it. Echo-only boxes (no neo
# token) never consult the binding table and get exactly ``_client()``.

#: Slack errors meaning "this token is the wrong bot for that conversation":
#: a DM channel id belongs to one bot, a channel the other bot isn't in, a
#: message the other bot wrote. Retried ONCE on the other app.
_WRONG_APP_ERRORS = frozenset({
    "channel_not_found", "not_in_channel", "cant_update_message",
    "cant_delete_message", "message_not_found",
})


def _apps():
    try:
        from neo.channels.slack import apps  # type: ignore
        return apps
    except Exception:  # noqa: BLE001 — registry unavailable ⇒ echo-only
        return None


def _app_for(channel: Optional[str], thread_ts: Optional[str] = None,
             app: Optional[str] = None) -> Optional[str]:
    """The app name to send as, or None for "the env token, as always"."""
    apps = _apps()
    if apps is None:
        return None
    try:
        if not apps.usable():
            return None
        return app if app in apps.APPS else apps.app_for(channel, thread_ts)
    except Exception:  # noqa: BLE001
        return None


def _app_client(name: Optional[str]) -> WebClient:
    if not name or turn_send.in_turn():     # the service picks the app
        return _client()
    apps = _apps()
    if apps is not None and name == getattr(apps, "ECHO", None):
        # The default app's bot token IS this wrapper's own: one resolution
        # (vault, then env) rather than a second env-only read.
        return _client()
    tok = apps.bot_token(name) if apps else ""
    if not tok:
        return _client()
    return _wc(tok)


def _slack_error(exc: Exception) -> str:
    resp = getattr(exc, "response", None)
    try:
        return str((resp or {}).get("error") or "")
    except Exception:  # noqa: BLE001
        return ""


def _retire_dead_token(apps, token) -> bool:
    """Mark the slot whose bot token Slack rejected as unusable. True when a
    DIFFERENT working token now resolves (so a retry can succeed)."""
    if not token:
        return False
    hit = False
    for n in apps.APPS:
        if apps.bot_token(n) == token:
            apps.mark_unusable(n, "Slack rejected its bot token")
            hit = True
    if not hit:
        return False
    try:
        return bool(bot_token()) and bot_token() != token
    except Exception:  # noqa: BLE001
        return False


def _conversation_call(channel: str, thread_ts: Optional[str], method,
                       kwargs: Optional[dict] = None, *, app: Optional[str] = None):
    """Call ``WebClient.<method>(**kwargs)`` as the app that owns the
    conversation; on a wrong-bot error retry once as the other app.

    ``method`` is a WebClient method name, or a ``fn(client)`` — post_message
    passes one so its transmit stays a single literal site (the frozen
    transmit allowlist counts them, tools/transmit_allowlist.txt)."""
    def _do(client):
        if callable(method):
            return method(client)
        return getattr(client, method)(**(kwargs or {}))
    label = method if isinstance(method, str) else getattr(method, "__name__", "call")
    name = _app_for(channel, thread_ts, app)
    client = None
    try:
        client = _app_client(name)
        return _do(client)
    except Exception as e:  # noqa: BLE001
        apps = _apps()
        if (apps is not None and client is not None
                and _slack_error(e) in apps.DEAD_TOKEN_ERRORS
                and _retire_dead_token(apps, getattr(client, "token", None))):
            # The token Slack just rejected (a revoked EchoBot) is retired for
            # this process; try once with whatever app still works.
            try:
                return _do(_app_client(name))
            except Exception:  # noqa: BLE001
                log.warning("slack_api: %s failed on the org's remaining app too", label)
                raise
        other = apps.other_app(name) if (apps and name) else None
        if not other or _slack_error(e) not in _WRONG_APP_ERRORS:
            raise
        log.warning("slack_api: %s as %s got %s on %s — retrying as %s",
                    label, name, _slack_error(e), channel, other)
        return _do(_app_client(other))


def _looks_like_email(value: str) -> bool:
    return bool(_EMAIL_RE.match(value.strip()))


# --- USER token (xoxp-) — search + reading a person's own DMs/channels ------
#
# The bot token (xoxb-, above) can post + look up users but CANNOT call
# search.messages or read a human's private DMs — those are user-only APIs
# (they bounce with not_allowed_token_type on a bot token). User tokens are
# granted via the /auth/slack OAuth flow (neo/web/routes/slack.py).
#
# IDENTITY/GATING (Rule 2, flagship conversion): a Slack user token
# IS a specific human's identity, so it loads EXCLUSIVELY through the
# credential choke point ``connections.credentials_for(requester, "slack")``
# — each person's token lives in their own vault at
# ``users/<email>/slack_user_token.json``. The legacy shared flat file
# ``<creds_dir>/slack_user_token.json`` (``paths.creds_dir()``) is READ-NEVER
# (the slack registry row is per_user_only, and ``_forbid_flat_path`` below is
# the belt). A requester with no token of their own gets None — NEVER another
# person's token; callers surface a CONNECT_CARD for THAT person.

_LEGACY_FLAT_USER_TOKEN = "slack_user_token.json"
#: the action label the choke point records for a user-token API call
_USER_ACTION = "slack_user_api"


def _forbid_flat_path(path: Optional[Path]) -> Optional[Path]:
    """Impersonation belt: refuse the legacy shared flat token file even if
    path resolution ever hands it back. The shared xoxp is read-never.
    (The generic accessor applies the same belt to every per_user_only app.)"""
    return _app_credentials()._forbid_flat(APP_SLUG, path)


def _user_token_path(requester: Optional[str] = None) -> Optional[Path]:
    """Resolve REQUESTER's own Slack user-token file via the generic
    accessor (choke point + the record's personal/per_user_only rules).

    None requester = nobody (Phase I-1). Returns
    None when the person has no token of their own — never a fallback."""
    try:
        return _app_credentials().user_token_path(
            APP_SLUG, requester, action=_USER_ACTION)
    except Exception:  # noqa: BLE001 — resolution failure = no token
        return None


def _user_token(requester: Optional[str] = None) -> Optional[str]:
    """Return REQUESTER's Slack USER token (xoxp-), or None if unavailable.

    Resolution order:
      1. ``SLACK_USER_TOKEN`` env var (test / manual override).
      2. The requester's OWN vault file (``users/<email>/slack_user_token.json``)
         via ``app_credentials.user_token`` — flag-gated by their own
         ``slack_enabled.flag``. The legacy shared flat file is read-never,
         and another person's token is never returned.
    Never raises; returns None on any read/parse error so callers can fall
    back to "connect Slack in /integrations". A turn has none.
    """
    if turn_send.in_turn():
        return None
    try:
        return _app_credentials().user_token(
            APP_SLUG, requester, action=_USER_ACTION,
            env_override=USER_TOKEN_ENV)
    except Exception:  # noqa: BLE001
        return None


def has_user_token(requester: Optional[str] = None) -> bool:
    """True if REQUESTER's own Slack user token is available (env or vault)."""
    if turn_send.in_turn():
        return bool(turn_send.read("slack.connected", {"requester": requester})["connected"])
    return bool(_user_token(requester))


def _user_scopes(requester: Optional[str] = None) -> set[str]:
    """Return the scopes recorded for REQUESTER's connected Slack user token.

    Reads the scope string persisted by the OAuth flow (split on the
    record's separator). Returns an empty set when there's no token file or
    no recorded scopes (e.g. an env-injected test token) — callers should
    treat empty as "unknown, can't confirm ``chat:write``". Never raises."""
    try:
        if turn_send.in_turn():
            return set(turn_send.read("slack.connected", {"requester": requester})["scopes"])
        return _app_credentials().user_scopes(
            APP_SLUG, requester, action=_USER_ACTION)
    except Exception:  # noqa: BLE001
        return set()


def can_send_as_user(requester: Optional[str] = None) -> bool:
    """True only if REQUESTER's own user token is connected AND its grant
    includes ``chat:write`` — i.e. Neo can actually post a message AS that
    person. Callers can prompt for the (re-)auth rather than surfacing an
    opaque ``missing_scope`` at send time."""
    return has_user_token(requester) and "chat:write" in _user_scopes(requester)


def user_token_identity(requester: Optional[str] = None) -> Optional[dict]:
    """Return {'user_id', 'name', 'email'} for whoever REQUESTER's stored USER
    token actually belongs to, or None when no token / the lookup fails.

    Identity BELT: even with per-user vaults, a send-as-
    user caller must prove the loaded token IS the requester (auth.test) —
    a mis-migrated or mis-stamped vault file must fail loudly, never post as
    someone else. (Under the legacy flat slot this caught last-connector-wins,
    where a send-as card could post from the wrong account.)"""
    try:
        client = _user_client(requester)
    except RuntimeError:
        return None
    try:
        auth = client.auth_test()
        uid = auth.get("user_id")
        email = None
        if uid:
            info = client.users_info(user=uid)
            email = (info.get("user") or {}).get("profile", {}).get("email")
        return {"user_id": uid, "name": auth.get("user"), "email": email}
    except Exception:
        return None


def _user_client(requester: Optional[str] = None) -> WebClient:
    """Build a WebClient from REQUESTER's own Slack USER token.

    Raises a clear ``RuntimeError`` when the person has no token, so the
    caller can tell THEM to connect Slack in /integrations rather than
    surfacing an opaque ``not_allowed_token_type``. Never uses anyone
    else's token.
    """
    if turn_send.in_turn():
        return _TurnClient(as_user=True, requester=requester)
    token = _user_token(requester)
    if not token:
        who = f" for {requester}" if requester else ""
        # Error honesty: "no token" has two very different
        # causes. Re-resolve the grant to tell an infrastructure fault (a
        # vault the process can't read — deny_reason set) apart from a real
        # disconnect, instead of reporting both as "not connected".
        reason = None
        try:
            reason = _app_credentials().deny_reason(
                APP_SLUG, requester, action=_USER_ACTION)
        except Exception:  # noqa: BLE001 — diagnosis must not mask the error
            pass
        if reason:
            raise RuntimeError(
                f"Slack user token{who} could not be loaded: {reason}"
            )
        raise RuntimeError(
            f"No Slack user token available{who}. Connect Slack (with user "
            "scopes) at /integrations — the bot token can't search or read "
            "DMs, and Neo never uses another person's Slack identity. "
            "Agent: emit a CONNECT_CARD for slack (mode 'reconnect' if the "
            "person had it connected before) in THIS reply — don't send them "
            "hunting through Settings."
        )
    return _wc(token)


def search_messages(query: str, count: int = 20, sort: str = "timestamp",
                    *, requester: Optional[str] = None) -> list[dict]:
    """Search the token owner's Slack via search.messages (USER token required).

    Returns a list of normalized match dicts, newest first by default:
    ``{"text", "user", "username", "channel_id", "channel_name", "ts",
    "permalink"}``. ``query`` accepts Slack's search modifiers (e.g.
    ``"from:@jordan website"``, ``"in:#general example.com"``). Raises
    RuntimeError if no user token is available (caller should surface the
    connect-Slack hint)."""
    resp = _user_client(requester).search_messages(
        query=query, count=max(1, min(count, 100)), sort=sort,
    )
    matches = ((resp.get("messages") or {}).get("matches")) or []
    out: list[dict] = []
    for m in matches:
        chan = m.get("channel") or {}
        out.append({
            "text": m.get("text") or "",
            "user": m.get("user") or "",
            "username": m.get("username") or "",
            "channel_id": chan.get("id") or "",
            "channel_name": chan.get("name") or "",
            "ts": m.get("ts") or "",
            "permalink": m.get("permalink") or "",
        })
    return out


def fetch_dm_history(name_or_email: str, limit: int = 50,
                     *, requester: Optional[str] = None) -> list[dict]:
    """Read recent messages from the token owner's 1:1 DM with a person (USER token).

    Resolves the person, opens the DM channel, and returns its recent
    messages oldest-first as ``{"ts", "user", "text"}``. Needs the user
    token's ``im:history`` scope; raises RuntimeError if no user token."""
    user_id = resolve_user(name_or_email)
    if not user_id:
        raise ValueError(
            f"Could not resolve {name_or_email!r} to a Slack user."
        )
    client = _user_client(requester)
    opened = client.conversations_open(users=[user_id])
    channel_id = (opened.get("channel") or {}).get("id")
    if not channel_id:
        raise RuntimeError(f"could not open DM with {name_or_email!r}")
    resp = client.conversations_history(channel=channel_id, limit=max(1, min(limit, 200)))
    msgs = list(resp.get("messages", []) or [])
    msgs.reverse()  # Slack returns newest-first; hand back oldest-first
    return [
        {"ts": m.get("ts") or "", "user": m.get("user") or "", "text": m.get("text") or ""}
        for m in msgs
        if (m.get("text") or "").strip()
    ]


from neo.domain import org_people as _org_people  # noqa: E402
# Owner Slack ids (same env bot.py reads) — their messages attribute to the legacy author label
# so the owner still renders as themselves; everyone else gets their real name.
_OWNER_IDS = {
    u.strip()
    for u in ",".join(_org_people.slack_owner_user_ids()).split(",")
    if u.strip()
}
_DISPLAY_CACHE: dict[str, str] = {}


def resolve_display_author(user_id: str) -> str:
    """Map a Slack user id to a stored ``author`` value for a thread message.

    - Owner ids → ``the legacy author label`` (so the data owner still renders as themselves).
    - No id → ``"user-unknown"``, never ``the legacy author label``.
    - Anyone else → their real/display name (e.g. ``"Alex Example"``), so a
      teammate's messages are attributed to their real author, never to the
      owner. Falls back to the id on lookup
      failure. Cached per id."""
    if not user_id:
        # No id is no identity: never the owner literal, which turn_requester
        # reads as the primary user.
        from neo.core.workspace_guard import safe_channel_author
        return safe_channel_author("", "")
    if user_id in _OWNER_IDS:
        return LEGACY_PRIMARY_AUTHOR
    if user_id in _DISPLAY_CACHE:
        return _DISPLAY_CACHE[user_id]
    name = user_id
    try:
        prof = (_client().users_info(user=user_id).get("user") or {})
        p = prof.get("profile") or {}
        name = (
            prof.get("real_name") or p.get("display_name")
            or p.get("real_name") or user_id
        )
        _learn_aliases_from_profile(prof)  # auto-learn
    except Exception:  # noqa: BLE001 — best-effort; keep the id
        pass
    # A non-owner must never be stored as the legacy author label or an email-shaped name:
    # turn_requester reads those as the owner.
    from neo.core.workspace_guard import safe_channel_author
    name = safe_channel_author(name, user_id)
    _DISPLAY_CACHE[user_id] = name
    return name


_MENTION_NAME_CACHE: dict[str, str] = {}
_RAW_MENTION_RE = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")


def _mention_name(uid: str) -> Optional[str]:
    """``uid``'s human name for a mention (cached), or None when the lookup
    fails (the failure is not cached, so the next call retries)."""
    name = _MENTION_NAME_CACHE.get(uid)
    if name is None:
        name = uid
        try:
            prof = (_client().users_info(user=uid).get("user") or {})
            p = prof.get("profile") or {}
            name = (
                prof.get("real_name") or p.get("display_name")
                or p.get("real_name") or uid
            )
        except Exception:  # noqa: BLE001
            return None
        _MENTION_NAME_CACHE[uid] = name
    return name


def humanize_mentions(text: str) -> str:
    """Replace raw ``<@U…>`` tokens with ``@Display Name`` for human-facing
    mirrors (the web task thread rendered "Hi @U…" verbatim).
    Unlike resolve_display_author this never collapses
    the owner to the legacy author label; a mention should read as the person's real name.
    Falls back to the raw token on any lookup failure."""

    def _sub(m: "re.Match[str]") -> str:
        name = _mention_name(m.group(1))
        return m.group(0) if name is None else f"@{name}"

    try:
        return _RAW_MENTION_RE.sub(_sub, text or "")
    except Exception:  # noqa: BLE001
        return text


def identify_mentions(text: str) -> str:
    """Like :func:`humanize_mentions` but for the BRAIN, which must keep the
    exact identity the user gave: ``<@U0VIC>`` becomes
    ``@Vic Victim (U0VIC)`` — readable AND addressable. A display name alone
    made Slack cards target "Vic Victim" and re-resolve it at send time,
    where a duplicate name is a wrong recipient. Any lookup failure (or a
    name that is just the id) keeps the raw ``<@U…>`` token, never a bare
    name."""

    def _sub(m: "re.Match[str]") -> str:
        uid = m.group(1)
        name = _mention_name(uid)
        if not name or name == uid:
            return m.group(0)
        return f"@{name} ({uid})"

    try:
        return _RAW_MENTION_RE.sub(_sub, text or "")
    except Exception:  # noqa: BLE001
        return text


_EMAIL_CACHE: dict = {}


def _learn_aliases_from_profile(prof: dict) -> None:
    """AUTO-LEARN: whenever ``users_info`` hands us a
    human profile that carries an email, record their real_name/display_name
    as NAME-form aliases of that email (identity.record_alias — INSERT OR
    IGNORE, so nothing is ever overwritten). Future OUTBOUND resolution of
    the person's written name then works even when their Slack profile name
    differs (a profile can be just a first name). Never raises."""
    try:
        if not prof or prof.get("is_bot"):
            return
        p = prof.get("profile") or {}
        email = (p.get("email") or "").strip().lower()
        if not email:
            return
        from neo.core import identity  # lazy
        for n in {
            prof.get("real_name"), p.get("real_name"), p.get("display_name"),
            p.get("real_name_normalized"), p.get("display_name_normalized"),
        }:
            if n and n.strip() and "@" not in n:
                identity.record_alias(n, email, source="slack-profile-learned")
    except Exception:  # noqa: BLE001 — learning must never break a lookup
        pass


def user_email(user_id: str) -> Optional[str]:
    """Slack user id -> workspace email (cached; None for bots/missing)."""
    if not user_id:
        return None
    if user_id in _EMAIL_CACHE:
        return _EMAIL_CACHE[user_id]
    email = None
    try:
        prof = (_client().users_info(user=user_id).get("user") or {})
        if not prof.get("is_bot"):
            email = ((prof.get("profile") or {}).get("email") or "").strip().lower() or None
        _learn_aliases_from_profile(prof)
    except Exception:  # noqa: BLE001 — best-effort
        email = None
    _EMAIL_CACHE[user_id] = email
    return email


def _alias_lookup_uid(needle: str, client) -> Optional[str]:
    """Alias-based resolution step: ``needle`` (name or email, normalized to
    lowercase with whitespace collapsed) → user_aliases canonical email →
    ``users_lookupByEmail``. Returns a uid or None; never raises."""
    try:
        from neo.core import identity  # lazy
        canon = identity.db_alias(needle)
    except Exception:  # noqa: BLE001 — alias map is best-effort
        return None
    if not canon or canon.strip().lower() == (needle or "").strip().lower():
        return None
    try:
        resp = client.users_lookupByEmail(email=canon)
        return (resp.get("user") or {}).get("id")
    except Exception:  # noqa: BLE001 — canonical email not on Slack
        return None


def resolve_user(name_or_email: str) -> Optional[str]:
    """Resolve a person to their Slack user id.

    - If the input looks like an email, try ``users_lookupByEmail`` first.
    - Otherwise (or if the email lookup fails) page through ``users_list`` and
      match case-insensitively on ``real_name`` / ``display_name`` / ``name``.
    - If the name scan misses, try the string as a registered ALIAS
      (identity layer) → canonical email → email lookup.

    Returns the user id (e.g. ``"U12345"``) or ``None`` if not found.
    """
    needle = (name_or_email or "").strip()
    if not needle:
        return None

    # Already a Slack id — use it directly. A user id (U…/W…) is the answer as-is;
    # trying to "resolve" it via email/name lookup always failed and blocked the
    # send (the raw-user-id bug). Strip a leading '#'/'@' a caller may have added.
    bare = needle.lstrip("#@")
    if _SLACK_ID_RE.match(bare):
        return bare

    client = _client()

    if _looks_like_email(needle):
        try:
            resp = client.users_lookupByEmail(email=needle)
            user = resp.get("user") or {}
            uid = user.get("id")
            if uid:
                return uid
        except Exception:
            # Fall through to the name scan — the email may be a display alias
            # that isn't the Slack-registered address.
            pass

    target = needle.casefold()
    cursor: Optional[str] = None
    while True:
        resp = client.users_list(limit=200, cursor=cursor)
        for member in resp.get("members", []) or []:
            if member.get("deleted") or member.get("is_bot"):
                continue
            profile = member.get("profile") or {}
            candidates = (
                member.get("real_name"),
                member.get("name"),
                profile.get("real_name"),
                profile.get("display_name"),
                profile.get("display_name_normalized"),
                profile.get("real_name_normalized"),
            )
            for cand in candidates:
                if cand and cand.casefold() == target:
                    return member.get("id")
            # A full-name needle should also match a dotted/underscored
            # handle: profiles sometimes carry only a first name ("Alex")
            # while the username holds the full one ("winter.arden").
            handle = (member.get("name") or "").replace(".", " ").replace("_", " ").casefold()
            if handle and handle == target.replace(".", " ").replace("_", " "):
                return member.get("id")
        cursor = (resp.get("response_metadata") or {}).get("next_cursor") or None
        if not cursor:
            break

    # ALIAS step: the exact-name scan failed — try
    # the string as a registered alias (user_aliases: lowercase, whitespace
    # collapsed) → canonical email → email lookup. This is what resolves
    # "Alex Example" when their Slack profile is just "Alex", and old-address
    # inputs (an old-domain address) whose Slack-registered email is the org
    # login. Runs BEFORE the fuzzy first-name fallback because an alias is
    # explicit knowledge, not a guess.
    alias_uid = _alias_lookup_uid(needle, client)
    if alias_uid:
        return alias_uid

    # FIRST-NAME fallback: "alex" should find "Alex Example" (exact
    # full-name equality alone made every casual first-name mention fail).
    # Only when the first token matches EXACTLY ONE member — ambiguity (two
    # Alexes) stays unresolved rather than pinging the wrong person.
    hits: list[str] = []
    cursor = None
    while True:
        resp = client.users_list(limit=200, cursor=cursor)
        for member in resp.get("members", []) or []:
            if member.get("deleted") or member.get("is_bot"):
                continue
            profile = member.get("profile") or {}
            for cand in (member.get("real_name"), profile.get("real_name"),
                         profile.get("display_name")):
                first = re.match(r"[A-Za-z]+", cand or "")
                if first and first.group(0).casefold() == target:
                    if member.get("id") not in hits:
                        hits.append(member.get("id"))
                    break
        cursor = (resp.get("response_metadata") or {}).get("next_cursor") or None
        if not cursor:
            break
    return hits[0] if len(hits) == 1 else None


_CHANNEL_CACHE: dict[str, str] = {}

#: Any Slack CONVERSATION id — public/private channel (C), legacy private
#: group or MPIM (G), or a 1:1 DM (D). Distinct from ``_SLACK_ID_RE``, which
#: matches a USER id (U/W) and must never be used to test a conversation.
#:
#: CASE IS THE WHOLE TEST. Slack forces channel NAMES to lowercase, so an
#: already-uppercase token is unambiguously an id. Match this against the raw
#: string, NEVER an upper-cased one: "general".upper() is "GENERAL", which
#: satisfies the character class and would send a message to a channel id that
#: does not exist. Use ``_is_conversation_id``.
_CONVERSATION_ID_RE = re.compile(r"^[CGD][A-Z0-9]{7,}$")


def _is_conversation_id(value: str) -> bool:
    """True only for a raw, already-uppercase Slack conversation id."""
    v = (value or "").strip()
    return bool(_CONVERSATION_ID_RE.match(v)) and any(c.isdigit() for c in v[1:])

#: Conversation id -> human label, for the group DMs / DMs whose raw Slack
#: ``name`` is machine junk ("mpdm-bot--alex--sam.example--jo.example-1").
_CONVO_LABEL_CACHE: dict[str, str] = {}
_BOT_USER_ID: Optional[str] = None


def _self_user_id() -> Optional[str]:
    """This bot token's own user id, so it can be dropped from a group-DM
    label (Neo is in every one of them; naming it says nothing)."""
    global _BOT_USER_ID
    if _BOT_USER_ID is None:
        try:
            _BOT_USER_ID = (_client().auth_test() or {}).get("user_id") or ""
        except Exception:  # noqa: BLE001
            _BOT_USER_ID = ""
    return _BOT_USER_ID or None


def _display_name(user_id: str) -> str:
    """A Slack user id -> their real name, cached. Unlike
    ``resolve_display_author`` this never collapses the owner to the legacy author label — this
    is for LABELS a human reads, where "Alex Example" is the right answer."""
    if not user_id:
        return ""
    cached = _DISPLAY_CACHE.get(user_id)
    if cached and cached != LEGACY_PRIMARY_AUTHOR:
        return cached
    try:
        prof = (_client().users_info(user=user_id).get("user") or {})
    except Exception:  # noqa: BLE001
        return user_id
    p = prof.get("profile") or {}
    name = (prof.get("real_name") or p.get("display_name")
            or p.get("real_name") or prof.get("name") or user_id)
    _DISPLAY_CACHE.setdefault(user_id, name)
    return name


def _convo_label(conv: dict) -> str:
    """Human label for one conversation from ``conversations.list``.

    A channel is its own name. A group DM's Slack ``name`` is the machine
    string ``mpdm-bot--alex--sam.example--jo.example-1``, and a 1:1 DM has
    no name at all — both get the PEOPLE in them instead ("Sam Example, Jo
    Example"), which is what the Slack draft card has to show so the destination
    reads as a person rather than a raw ``C0…`` id."""
    cid = conv.get("id") or ""
    if not (conv.get("is_mpim") or conv.get("is_im")):
        return conv.get("name") or cid
    hit = _CONVO_LABEL_CACHE.get(cid)
    if hit:
        return hit
    me = _self_user_id()
    label = ""
    try:
        if conv.get("is_im"):
            uids = [conv.get("user") or ""]
        else:
            uids = (_client().conversations_members(channel=cid, limit=50)
                    .get("members") or [])
        names = [_display_name(u) for u in uids if u and u != me]
        label = ", ".join(n for n in names if n)
    except Exception as e:  # noqa: BLE001 - a label is never worth failing on
        log.warning("slack convo label %s: %s", cid, e)
    # Fall back to the raw name, then the id — never an empty destination.
    label = label or conv.get("name") or cid
    _CONVO_LABEL_CACHE[cid] = label
    return label


def list_channels(limit: int = 1000) -> list[dict]:
    """Every conversation a draft could target — public channels, the private
    ones the bot is in, AND the group DMs (MPIMs) it is in.
    ``[{id, name, kind, is_private, is_member, num_members}]`` sorted by name,
    channels first. Powers the Slack draft card's destination picker, and the
    id->name lookup that keeps the card from showing a raw ``C0…`` id.

    ``mpim`` is in the query on purpose: it used to ask for
    ``public_channel,private_channel`` only, so a draft aimed at a group DM
    resolved to NOTHING — the card printed the bare ``C0…`` id and the
    picker had nothing to offer, which read as a dead, uneditable field.
    ``im`` stays OUT: every 1:1 the bot has ever had is
    not a destination list, and a person target is written by name anyway.

    Best-effort: a Slack error returns what was collected so far rather than
    throwing, because the card falls back to the stored target."""
    client = _client()
    out: list[dict] = []
    seen: set[str] = set()
    cursor: Optional[str] = None
    try:
        while len(out) < limit:
            resp = client.conversations_list(
                types="public_channel,private_channel,mpim", limit=200,
                cursor=cursor, exclude_archived=True,
            )
            for ch in resp.get("channels", []) or []:
                cid = ch.get("id")
                if not cid or cid in seen:
                    continue
                is_mpim = bool(ch.get("is_mpim"))
                name = _convo_label(ch)
                if not name:
                    continue
                seen.add(cid)
                if not is_mpim:
                    # Warm the name->id cache we'd otherwise rebuild per
                    # lookup. Only real channels: a group DM's label is
                    # people, not a name anyone can address.
                    _CHANNEL_CACHE.setdefault(name.casefold(), cid)
                out.append({
                    "id": cid,
                    "name": name,
                    "kind": "group_dm" if is_mpim else "channel",
                    "is_private": bool(ch.get("is_private")),
                    "is_member": bool(ch.get("is_member")),
                    "num_members": ch.get("num_members"),
                })
            cursor = (resp.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor:
                break
    except Exception as e:  # noqa: BLE001 - partial list beats no picker
        log.warning("slack list_channels: %s", e)
    # Channels first, then group DMs; alphabetical inside each.
    out.sort(key=lambda c: (c["kind"] != "channel", c["name"].casefold()))
    return out


def channel_name(channel_id: str) -> Optional[str]:
    """'CEXAMPLE01' -> 'qa'. One conversations.info call; None if the bot
    cannot see it (so the caller shows the raw id rather than a wrong name)."""
    cid = (channel_id or "").strip().upper()
    if not cid:
        return None
    try:
        info = (_client().conversations_info(channel=cid) or {}).get("channel") or {}
    except Exception as e:  # noqa: BLE001
        log.warning("slack channel_name(%s): %s", cid, e)
        return None
    name = info.get("name") or None
    if name:
        _CHANNEL_CACHE.setdefault(name.casefold(), cid)
    return name


def resolve_channel(name: str) -> Optional[str]:
    """'#engineering' / 'engineering' / a raw ``C…`` id → conversation id.
    Exact name match over the conversations the bot can see (public + private
    channels it's in, plus group DMs). Cached per name.

    An id passed straight through is matched with ``_CONVERSATION_ID_RE``
    (C/G/D). It used to be checked against ``_SLACK_ID_RE``, which matches a
    USER id (U/W) — so a channel id never short-circuited, fell through to the
    name scan, matched nothing and came back None. That is what made the Slack
    card refuse to retarget to a group DM."""
    raw = (name or "").strip().lstrip("#")
    bare = raw.casefold()
    if not bare:
        return None
    if _is_conversation_id(raw):
        return raw
    if bare in _CHANNEL_CACHE:
        return _CHANNEL_CACHE[bare]
    client = _client()
    cursor: Optional[str] = None
    try:
        while True:
            resp = client.conversations_list(
                types="public_channel,private_channel", limit=200,
                cursor=cursor, exclude_archived=True,
            )
            for ch in resp.get("channels", []) or []:
                if (ch.get("name") or "").casefold() == bare:
                    _CHANNEL_CACHE[bare] = ch["id"]
                    return ch["id"]
            cursor = (resp.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor:
                return None
    except Exception:  # noqa: BLE001 — resolution is best-effort
        return None


_MENTION_TOKEN_RE = re.compile(r"(?<![\w.\-])@([A-Za-z][A-Za-z0-9._\-]{1,30})")


def resolve_mentions_in_text(text: str) -> str:
    """Upgrade plain '@name' tokens to real <@U…> pings where the name
    resolves to exactly one Slack user. Unresolvable tokens are left as
    typed — a plain '@quinn' string in Slack renders as dead text, so
    every upgrade is a strict improvement."""
    def _sub(m: "re.Match[str]") -> str:
        uid = resolve_user(m.group(1))
        return f"<@{uid}>" if uid else m.group(0)
    try:
        return _MENTION_TOKEN_RE.sub(_sub, text or "")
    except Exception:  # noqa: BLE001
        return text


def search_users(query: str, limit: int = 8) -> list[dict]:
    """Fuzzy people search for contact typeahead. Pages ``users_list`` and
    matches ``query`` as a case-insensitive SUBSTRING against name fields or
    email; returns ``[{name, email}]`` for members that HAVE an email (a pill
    needs one), capped at ``limit``. Best-effort — returns whatever it gathered
    on any error, and [] if the workspace token lacks the email scope."""
    needle = (query or "").strip().casefold()
    if len(needle) < 2:
        return []
    client = _client()
    out: list[dict] = []
    seen: set[str] = set()
    cursor: Optional[str] = None
    try:
        while True:
            resp = client.users_list(limit=200, cursor=cursor)
            for member in resp.get("members", []) or []:
                if member.get("deleted") or member.get("is_bot"):
                    continue
                profile = member.get("profile") or {}
                addr = (profile.get("email") or "").strip().lower()
                if not addr or addr in seen:
                    continue
                name = (member.get("real_name") or profile.get("display_name")
                        or profile.get("real_name") or member.get("name") or addr)
                if needle in f"{name} {addr}".casefold():
                    seen.add(addr)
                    out.append({"name": name, "email": addr})
                    if len(out) >= limit:
                        return out
            cursor = (resp.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor:
                break
    except Exception:
        return out  # best-effort
    return out


def open_dm(user_id: str, *, as_user: bool = False,
            requester: Optional[str] = None, app: Optional[str] = None) -> str:
    """Open (or fetch) a DM channel with ``user_id`` and return its channel id.

    Pass ``as_user=True`` to open the conversation with the requester's own USER token
    (so the DM is his 1:1 with the person) instead of the bot token. Requires a
    connected Slack user token with ``im:write``; raises via ``_user_client``
    if none is available.
    """
    if as_user:
        resp = _user_client(requester).conversations_open(users=[user_id])
    else:
        resp = _app_client(_app_for(None, None, app)).conversations_open(users=[user_id])
    channel = resp.get("channel") or {}
    channel_id = channel.get("id")
    if not channel_id:
        raise RuntimeError(f"conversations_open returned no channel for {user_id!r}")
    return channel_id


def post_message(channel: str, text: str, thread_ts: str | None = None,
                 *, as_user: bool = False, requester: Optional[str] = None,
                 blocks: list | None = None, unfurl: bool = True,
                 app: Optional[str] = None, once: bool = False):
    """Post ``text`` to ``channel`` (channel id or DM channel id).

    Pass ``thread_ts`` to reply inside an existing thread instead of starting a
    new top-level message. Pass ``as_user=True`` to send as the primary user via their USER
    token (``chat:write`` user scope) rather than as Neo via the bot token;
    this is what makes a DM land as the requester's own message. Requires a connected
    Slack user token with ``chat:write``; ``_user_client`` raises a clear error
    if none is available. Returns the raw ``chat_postMessage`` response (a
    SlackResponse), so callers can read ``["ts"]`` / ``["channel"]`` if needed.

    ``blocks`` renders Block Kit (an approval card's buttons); ``text`` stays
    the notification/fallback string Slack shows wherever blocks can't render.
    ``unfurl=False`` suppresses link previews — for machine posts.
    ``once=True`` never repeats the call after a broken connection, which can
    come after Slack has already posted it.
    """
    assert_can_send("slack", target=channel)
    if turn_send.in_turn():
        return turn_send.send("slack.post", {
            "channel": channel, "text": text, "thread_ts": thread_ts, "blocks": blocks,
            "unfurl": unfurl, "as_user": as_user, "requester": requester})
    kwargs: dict = {"channel": channel, "text": text}
    if thread_ts:
        kwargs["thread_ts"] = thread_ts
    if blocks:
        kwargs["blocks"] = blocks
    if not unfurl:
        kwargs["unfurl_links"] = False
        kwargs["unfurl_media"] = False
    def _post(client):
        if once:
            client.retry_handlers = [h for h in client.retry_handlers
                                     if "RateLimit" in type(h).__name__]
        return client.chat_postMessage(**kwargs)
    if as_user:
        return _post(_user_client(requester))
    # The bot that owns this conversation; ``app`` pins one.
    return _conversation_call(channel, thread_ts, _post, app=app)


def _asked(path: str, request: dict) -> Optional[dict]:
    """A turn's edit or delete: the result, or None when it was refused. No
    answer yet is raised, so that it is not taken for a failure and repeated."""
    try:
        return turn_send.send(path, request)
    except turn_send.NotSentYet as e:
        if e.status in ("pending", "sending", "unknown"):
            raise
        log.warning("slack_api: %s not done: %s", path, e)
        return None


def update_message(channel: str, ts: str, text: str,
                   *, blocks: list | None = None,
                   thread_ts: Optional[str] = None,
                   app: Optional[str] = None) -> bool:
    """Edit an existing message in place (chat.update) — used to turn a
    "working…" status placeholder into the final answer, and to settle an
    approval card once a human has tapped it (``blocks`` replaces the card's
    Block Kit, e.g. with the same body minus its Send button). Returns True
    on ok."""
    if turn_send.in_turn():
        return _asked("slack.update", {"channel": channel, "ts": ts, "text": text,
                                       "blocks": blocks, "thread_ts": thread_ts}) is not None
    try:
        kwargs: dict = {"channel": channel, "ts": ts, "text": text}
        if blocks is not None:
            kwargs["blocks"] = blocks
        r = _conversation_call(channel, thread_ts or ts, "chat_update", kwargs, app=app)
        return bool(r.get("ok"))
    except Exception:  # noqa: BLE001
        return False


def delete_message(channel: str, ts: str, *,
                   thread_ts: Optional[str] = None) -> bool:
    """Delete a single message (chat.delete). The bot token can delete the bot's
    OWN messages; a human's message needs an admin/user token, so that returns
    False (caller treats it as skipped). Returns True on ok."""
    if turn_send.in_turn():
        return _asked("slack.delete", {"channel": channel, "ts": [ts],
                                       "thread_ts": thread_ts}) is not None
    try:
        r = _conversation_call(channel, thread_ts or ts, "chat_delete",
                               {"channel": channel, "ts": ts})
        return bool(r.get("ok"))
    except Exception:  # noqa: BLE001
        return False


def delete_thread(channel: str, thread_ts: str) -> dict:
    """Delete every message Neo can in a Slack thread — the cascade when a
    connected thread is deleted elsewhere. Neo's own posts delete cleanly; a
    teammate's messages need an admin/user token we don't hold, so they're
    counted as `skipped` rather than failing the whole delete. Returns
    {deleted, skipped, of}."""
    msgs = fetch_thread(channel, thread_ts)
    if turn_send.in_turn():         # one question for the whole thread
        ids = [m["ts"] for m in msgs if m.get("ts")]
        done = _asked("slack.delete", {"channel": channel, "ts": ids, "thread_ts": thread_ts}) if ids else {}
        gone = len((done or {}).get("deleted") or [])
        return {"deleted": gone, "skipped": len(ids) - gone, "of": len(msgs)}
    deleted = skipped = 0
    for m in msgs:
        ts = m.get("ts")
        if not ts:
            continue
        if delete_message(channel, ts, thread_ts=thread_ts):
            deleted += 1
        else:
            skipped += 1
    return {"deleted": deleted, "skipped": skipped, "of": len(msgs)}


def fetch_thread(channel: str, thread_ts: str, limit: int = 200) -> list[dict]:
    """Return a Slack thread's replies as normalized dicts, oldest first:
    ``{"ts": str, "author": "echo"|<legacy label>, "text": str}``.

    Used by the reconciliation pass to backfill any Slack turns the live mirror
    missed. A message is attributed to ``echo`` when it carries a ``bot_id`` (or
    bot_message subtype) — i.e. EchoBot — else the legacy label. Returns [] on error so
    callers can treat reconciliation as best-effort.
    """
    try:
        resp = _conversation_call(
            channel, thread_ts, "conversations_replies",
            {"channel": channel, "ts": thread_ts, "limit": limit},
        )
    except Exception:
        return []
    out: list[dict] = []
    for m in resp.get("messages", []) or []:
        text = (m.get("text") or "").strip()
        if not text:
            continue
        is_bot = bool(m.get("bot_id")) or m.get("subtype") == "bot_message"
        # Attribute to the REAL human sender (not a blanket the legacy author label) so a
        # teammate's replies render as themselves in the web thread.
        author = "echo" if is_bot else resolve_display_author(m.get("user") or "")
        out.append({
            "ts": m.get("ts") or "",
            "author": author,
            "text": text,
        })
    return out


def send_dm(name_or_email: str, text: str, *, as_user: bool = False,
            requester: Optional[str] = None):
    """Resolve a person, open a DM, and post ``text`` to them.

    By default the DM goes out as Neo (bot token). Pass ``as_user=True`` to
    send it as the primary user's own DM via their connected Slack user token (needs the
    ``chat:write`` user scope) — the person sees a message from the requester, not from
    Neo. ``_user_client`` raises a clear "connect Slack" error if no user
    token is available.

    Raises a clear ``ValueError`` if the person can't be resolved to a Slack
    user — so the caller gets an actionable message instead of a None-deref.
    """
    assert_can_send("slack")
    if turn_send.in_turn():
        return turn_send.send("slack.post", {"to": name_or_email, "text": text,
                                             "as_user": as_user, "requester": requester})
    user_id = resolve_user(name_or_email)
    if not user_id:
        raise ValueError(
            f"Could not resolve {name_or_email!r} to a Slack user "
            "(tried email lookup + real_name/display_name/name scan)."
        )
    # One app for both halves: a DM channel id is per bot, so the DM opened
    # as X must be posted as X (unbound outbound — slack_outbound_app).
    app = None if as_user else _app_for(None, None)
    channel_id = open_dm(user_id, as_user=as_user, requester=requester, app=app)
    return post_message(channel_id, text, as_user=as_user, requester=requester,
                        app=app)
