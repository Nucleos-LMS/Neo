"""The Slack apps this box runs, and which one owns each conversation.

Why: both apps run side by side during the move from the old Slack app to the
new one called Neo. So one workspace has two bot users
answering at once:

  * ``echo`` -- the original app (@echobot). Tokens: ``SLACK_BOT_TOKEN`` /
    ``SLACK_APP_TOKEN`` in the instance env file, exactly as before.
  * ``neo``  -- the new app (@neo). Tokens are Neo SYSTEM SECRETS in the vault
    (``app_secrets``: ``slack_neo_bot_token`` / ``slack_neo_app_token``,
    pasted through a SECRET_CARD), with ``SLACK_NEO_BOT_TOKEN`` /
    ``SLACK_NEO_APP_TOKEN`` as an env fallback.

The rule both bots live by: a conversation is answered by the bot it was
addressed to. Intake records that as a BINDING -- (channel, thread_ts) -> app,
plus (channel, "") for a DM channel, because a D-channel id belongs to exactly
one bot -- and every outbound byte for that conversation (``slack_api``, so the
legacy reply path, the session worker's door, cards, chat.update, the reaper)
asks ``app_for(channel, thread_ts)`` which token to use. No binding means
"unbound outbound": the org setting ``slack_outbound_app`` (default ``echo``),
read per call, and honoured only while neo's token resolves.

FAIL-OPEN TO TODAY. No neo token (or one with the wrong shape) means
``neo_configured()`` is False, nothing here touches the database, and every
caller gets the echo token it always got. Reads never create the database
(an isolated turn user cannot even open it) -- any read failure is "unbound".

Token values are never logged, printed or put in an exception message.
"""
from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
from neo.core import turn_send
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("neo.slack_apps")

ECHO = "echo"
NEO = "neo"
APPS = (ECHO, NEO)

#: system-secret names (neo/core/app_secrets.py SYSTEM_SECRETS rows)
NEO_BOT_SECRET = "slack_neo_bot_token"
NEO_APP_SECRET = "slack_neo_app_token"
NEO_BOT_ENV = "SLACK_NEO_BOT_TOKEN"
NEO_APP_ENV = "SLACK_NEO_APP_TOKEN"

OUTBOUND_SETTING = "slack_outbound_app"


@dataclass(frozen=True)
class SlackApp:
    name: str
    bot_token: str
    app_token: str

    def __repr__(self) -> str:  # never let a token reach a log line
        return f"SlackApp({self.name!r}, bot=<{_fp(self.bot_token)}>, app=<{_fp(self.app_token)}>)"


def assistant_name() -> str:
    """The instance's configured assistant name (default Neo). The slot names
    ``echo`` / ``neo`` are internal labels kept so stored bindings still
    resolve; people only ever see this."""
    try:
        from neo.domain import org_people
        return org_people.assistant_name() or "Neo"
    except Exception:  # noqa: BLE001
        return "Neo"


def _fp(token: str) -> str:
    """A non-reversible fingerprint, for cache keys only."""
    if not token or not isinstance(token, str):
        return "none"
    return hashlib.sha256(token.encode()).hexdigest()[:12]


def _bot_shape_ok(tok: str) -> bool:
    return bool(tok) and tok.startswith("xoxb-")


def _app_shape_ok(tok: str) -> bool:
    return bool(tok) and tok.startswith("xapp-")


_warned: set[str] = set()


def _warn_once(key: str, msg: str, *args: Any) -> None:
    if key in _warned:
        return
    _warned.add(key)
    log.warning(msg, *args)


#: the record whose org credentials these are, and each app's credential
#: names on it -> (legacy system secret, env fallback). Resolution is the
#: record-driven accessor's (``app_credentials.org_token``): the derived vault
#: secret ``app:slack:<cred>`` when the record declares it, then the legacy
#: system secret, then the env var -- env is only ever read in there.
SLUG = "slack"
_CREDS = {
    (ECHO, "bot"): ("bot", None, "SLACK_BOT_TOKEN"),
    (ECHO, "app"): ("app", None, "SLACK_APP_TOKEN"),
    (NEO, "bot"): ("neo_bot", NEO_BOT_SECRET, NEO_BOT_ENV),
    (NEO, "app"): ("neo_app", NEO_APP_SECRET, NEO_APP_ENV),
}


def _raw(name: str, which: str) -> str:
    if turn_send.in_turn():     # the service posts and reads for a turn
        return ""
    cred, legacy, env = _CREDS[(NEO if name == NEO else ECHO, which)]
    try:
        from neo.domain import app_credentials
        return app_credentials.org_token(SLUG, cred, legacy_secret=legacy,
                                         env_fallback=env)
    except Exception:  # noqa: BLE001 — accessor unavailable ⇒ "absent"
        log.debug("slack-apps: credential accessor failed", exc_info=True)
        return ""


# Slots whose token the service found DEAD (revoked / invalid_auth at build
# time). A dead slot resolves to "no token" so nothing posts or connects with
# it, and the other app keeps running. The mark is about those KEYS: it holds
# their fingerprint, so keys an admin saves later work at once in every
# process, without a restart. "" = the slot itself is switched off.
_unusable: dict[str, str] = {}


def saved_fp(name: str) -> str:
    """One fingerprint of the key pair ``name`` has saved now ('' = none)."""
    b, a = _raw(name, "bot"), _raw(name, "app")
    return f"{_fp(b)}.{_fp(a)}" if b or a else ""


def mark_unusable(name: str, reason: str = "", *, whole_slot: bool = False,
                  used: str = "") -> None:
    """``used``: the bot token that failed. When another one is saved by now,
    that one has not failed and is not marked."""
    if used and _raw(name, "bot") not in ("", used):
        return
    _unusable[name] = "" if whole_slot else saved_fp(name)
    log.warning("slack-apps: %s app marked unusable (%s) - running without it",
                name, reason or "token rejected")


def clear_unusable() -> None:
    _unusable.clear()


def is_unusable(name: str) -> bool:
    if name not in _unusable:
        return False
    dead = _unusable[name]
    if not dead or saved_fp(name) == dead:
        return True
    _unusable.pop(name, None)      # new keys were saved since
    return False


def bot_token(name: str) -> str:
    """The xoxb- token for ``name``, or '' when it is absent / misshapen /
    known dead."""
    if is_unusable(name):
        return ""
    tok = _raw(name, "bot")
    if tok and not _bot_shape_ok(tok):
        _warn_once(f"{name}-bot-shape",
                   "slack-apps: %s bot token is not xoxb- - ignoring it", name)
        return ""
    return tok


def app_token(name: str) -> str:
    """The xapp- (socket mode) token for ``name``, or ''."""
    if is_unusable(name):
        return ""
    tok = _raw(name, "app")
    if tok and not _app_shape_ok(tok):
        _warn_once(f"{name}-app-shape",
                   "slack-apps: %s app-level token is not xapp- - ignoring it", name)
        return ""
    return tok


# ---------------------------------------------------------------------------
# The ONE door for code outside the Slack runtime that just needs to post
# (email approvals, watchdog alerts, QA summaries, hooks, triage ...).
# ---------------------------------------------------------------------------
#: auth.test errors that mean "this token is dead", as opposed to a network
#: blip (which says nothing about the token).
DEAD_TOKEN_ERRORS = frozenset({
    "invalid_auth", "token_revoked", "account_inactive", "not_authed",
    "token_expired", "invalid_token",
})
_OK_TTL = 600.0       # a token that verified stays trusted this long
_UNKNOWN_TTL = 60.0   # a network failure is retried after this
_verdicts: dict[str, tuple[Optional[bool], float]] = {}   # fp -> (verdict, at)
_verdict_lock = threading.Lock()


def _auth_check(token: str) -> Optional[bool]:
    """True = Slack accepts it, False = Slack says it is dead, None = could
    not tell (network). Never raises; never logs the token."""
    try:
        from slack_sdk import WebClient
        from slack_sdk.errors import SlackApiError
    except Exception:  # noqa: BLE001
        return None
    try:
        WebClient(token=token, timeout=5).auth_test()
        return True
    except SlackApiError as e:
        try:
            err = str(e.response.get("error") or "")
        except Exception:  # noqa: BLE001
            err = ""
        return False if err in DEAD_TOKEN_ERRORS else None
    except Exception:  # noqa: BLE001
        return None


def token_verdict(token: str) -> Optional[bool]:
    """Cached :func:`_auth_check` for one bot token."""
    if not _bot_shape_ok(token):
        return False
    key = _fp(token)
    now = time.time()
    with _verdict_lock:
        hit = _verdicts.get(key)
    if hit:
        v, at = hit
        ttl = _UNKNOWN_TTL if v is None else _OK_TTL
        if v is False or now - at < ttl:   # dead stays dead until restart
            return v
    v = _auth_check(token)
    with _verdict_lock:
        _verdicts[key] = (v, now)
    return v


def working_bot_token(preferred: str = "", *, who: str = "") -> str:
    """A bot token that can post, from the org's own Slack app(s) -- or ''.

    Candidates, in order: ``preferred`` (a caller-supplied token, e.g. the one
    in a hook's env), then each configured slot (echo, then neo). A token
    Slack rejects (revoked / invalid_auth) is skipped, so a deleted or revoked
    @echobot never silences a box whose Neo app is fine. A network failure is
    not a rejection: the token is used. With nothing usable this logs ONE
    warning naming ``who`` and returns '' -- callers treat '' as "do not post"
    and must not crash.
    """
    seen: set[str] = set()
    cands: list[str] = []
    for tok in [preferred] + [bot_token(n) for n in APPS]:
        tok = (tok or "").strip()
        if _bot_shape_ok(tok) and _fp(tok) not in seen:
            seen.add(_fp(tok))
            cands.append(tok)
    for tok in cands:
        if token_verdict(tok) is not False:
            return tok
    _warn_once(f"no-poster-{who or '-'}",
               "slack-apps: no working Slack bot token (%s) - nothing posted; "
               "connect the org's Slack app", who or "caller")
    return ""


def neo_configured() -> bool:
    """True when the neo slot's bot token resolves with the right shape.
    Kept for callers that ask about that slot specifically; multi-app
    behaviour is decided by :func:`multi`. Read per call."""
    return _bot_shape_ok(bot_token(NEO))


def usable() -> list["SlackApp"]:
    """Every DISTINCT Slack app this org has configured, in slot order: both
    tokens present with the right shape, not known dead, and not a second
    slot holding the same bot token as an earlier one (one app saved in both
    slots is one app, one socket). ONE app is the normal case; the slot it
    sits in is irrelevant."""
    out: list[SlackApp] = []
    seen: set[str] = set()
    for name in APPS:
        b, a = bot_token(name), app_token(name)
        if not (_bot_shape_ok(b) and _app_shape_ok(a)):
            continue
        fp = _fp(b)
        if fp in seen:
            continue
        seen.add(fp)
        out.append(SlackApp(name, b, a))
    return out


def usable_names() -> list[str]:
    return [a.name for a in usable()]


def multi() -> bool:
    """True only when TWO distinct apps are configured (the overlap period):
    the switch for conversation bindings, cross-bot self-filtering and the
    peer-bot logic. One app (in either slot) is single-app mode."""
    return len(usable()) >= 2


def only_app() -> Optional[str]:
    """The slot name of the org's single app, else None."""
    u = usable()
    return u[0].name if len(u) == 1 else None


def intake(name: str) -> Optional[SlackApp]:
    """Both tokens for a socket-mode intake, or None (logged once, why)."""
    b, a = bot_token(name), app_token(name)
    if not _bot_shape_ok(b):
        _warn_once(f"intake-bot-{name}",
                   "slack-apps: %s bot token missing or not xoxb- — %s intake not started",
                   name, name)
        return None
    if not _app_shape_ok(a):
        _warn_once(f"intake-app-{name}",
                   "slack-apps: %s app-level token missing or not xapp- — %s intake not started",
                   name, name)
        return None
    return SlackApp(name, b, a)


# ---------------------------------------------------------------------------
# Which app does a token / client belong to
# ---------------------------------------------------------------------------
_known_tokens: dict[str, str] = {}   # fingerprint -> app name


def remember(name: str, token: str) -> None:
    """Record that ``token`` is ``name``'s bot token (the intake calls this
    when it builds that app), so a later vault rotation can't make an
    in-flight event look like it came from the other bot."""
    if token:
        _known_tokens[_fp(token)] = name


def name_for_token(token: Optional[str]) -> str:
    if not token or not isinstance(token, str):   # a test double's MagicMock ⇒ echo
        return ECHO
    hit = _known_tokens.get(_fp(token))
    if hit:
        return hit
    if neo_configured() and token == bot_token(NEO):
        return NEO
    return ECHO


def name_for_client(client: Any) -> str:
    """The app a Bolt-injected WebClient speaks for. Unknown ⇒ echo."""
    return name_for_token(getattr(client, "token", None))


# ---------------------------------------------------------------------------
# Bot user ids ("self")
# ---------------------------------------------------------------------------
_uid_cache: dict[str, str] = {}
_uid_lock = threading.Lock()


def _auth_test_user_id(token: str) -> str:
    from slack_sdk import WebClient
    return (WebClient(token=token).auth_test().get("user_id") or "")


def bot_user_id(name: str, *, auth_test: Callable[[str], str] = None) -> str:
    """``name``'s bot user id: configured id, else auth.test once per token."""
    if name == ECHO or only_app() == name:
        try:
            from neo.domain import org_people
            v = org_people.slack_bot_user_id()
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
    if name != ECHO:
        v = (os.environ.get("SLACK_NEO_BOT_USER_ID") or "").strip()
        if v:
            return v
    tok = bot_token(name)
    if not tok:
        if turn_send.in_turn():
            try:
                return turn_send.read("slack.api", {"method": "auth_test"})["data"]["user_id"]
            except Exception:  # noqa: BLE001
                return ""
        return ""
    key = f"{name}:{_fp(tok)}"
    with _uid_lock:
        if key in _uid_cache:
            return _uid_cache[key]
    try:
        uid = (auth_test or _auth_test_user_id)(tok)
    except Exception as e:  # noqa: BLE001 — network: unknown, retry next call
        log.warning("slack-apps: auth.test for %s failed: %s", name, type(e).__name__)
        return ""
    with _uid_lock:
        _uid_cache[key] = uid
    return uid


def self_user_ids() -> set[str]:
    """Every bot user id this box speaks as. Both count as SELF: neither bot
    answers the other's messages or treats the other as a human."""
    out = {bot_user_id(n) for n in (usable_names() or [ECHO])}
    out.discard("")
    return out


def other_app(name: str) -> Optional[str]:
    """The other app, when there is one running; None in single-app mode."""
    if not multi():
        return None
    return NEO if name == ECHO else ECHO


# ---------------------------------------------------------------------------
# Bindings: (channel, thread_ts) -> app
# ---------------------------------------------------------------------------
_DDL = (
    "CREATE TABLE IF NOT EXISTS slack_app_bindings ("
    "  channel     TEXT NOT NULL,"
    "  thread_ts   TEXT NOT NULL DEFAULT '',"   # '' = the whole (DM) channel
    "  app         TEXT NOT NULL,"
    "  task_number INTEGER,"
    "  updated_at  INTEGER NOT NULL,"
    "  PRIMARY KEY (channel, thread_ts))"
)
_IDX = ("CREATE INDEX IF NOT EXISTS idx_slack_app_bindings_task "
        "ON slack_app_bindings(task_number)")

_configured_db: Optional[Path] = None


def configure(db_path: Any) -> None:
    """Point bindings at a specific state.db (tests; None = default)."""
    global _configured_db
    _configured_db = Path(db_path) if db_path else None


def _db_path() -> Path:
    if _configured_db is not None:
        return _configured_db
    from neo.core import paths
    return Path(paths.state_db_path())


def _is_dm(channel: str) -> bool:
    return bool(channel) and channel[0] == "D"


def bind(channel: str, thread_ts: str, app: str, *,
         task_number: Optional[int] = None, now: Optional[int] = None) -> bool:
    """Record that ``app`` received this conversation. Latest inbound wins
    (the bot addressed last answers). Best-effort: False on any failure, and
    a no-op in echo-only mode -- there is nothing to choose between."""
    if app not in APPS or not channel:
        return False
    if not multi():
        return False
    ts = int(now if now is not None else time.time())
    rows = []
    if thread_ts:
        rows.append((channel, str(thread_ts)))
    if _is_dm(channel):
        rows.append((channel, ""))
    if not rows:
        return False
    try:
        c = _db_connect(str(_db_path()), timeout=5)
        try:
            c.execute(_DDL)
            c.execute(_IDX)
            for ch, th in rows:
                if task_number is None:
                    c.execute(
                        "INSERT INTO slack_app_bindings (channel, thread_ts, app, updated_at) "
                        "VALUES (?,?,?,?) ON CONFLICT(channel, thread_ts) DO UPDATE SET "
                        "app=excluded.app, updated_at=excluded.updated_at",
                        (ch, th, app, ts))
                else:
                    c.execute(
                        "INSERT INTO slack_app_bindings "
                        "(channel, thread_ts, app, task_number, updated_at) VALUES (?,?,?,?,?) "
                        "ON CONFLICT(channel, thread_ts) DO UPDATE SET app=excluded.app, "
                        "task_number=excluded.task_number, updated_at=excluded.updated_at",
                        (ch, th, app, int(task_number), ts))
            c.commit()
        finally:
            c.close()
        return True
    except Exception as e:  # noqa: BLE001 — a binding must never break intake
        log.warning("slack-apps: bind failed channel=%s: %s", channel, e)
        return False


def _read(sql: str, args: tuple) -> Optional[tuple]:
    path = _db_path()
    if not path.exists():
        return None
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            return c.execute(sql, args).fetchone()
        finally:
            c.close()
    except sqlite3.Error:
        return None  # no table yet / unreadable ⇒ unbound


def bound_app(channel: str, thread_ts: Optional[str] = None) -> Optional[str]:
    """The app bound to this conversation, or None. Thread first, then the
    channel-wide row (DM channels)."""
    if not channel:
        return None
    try:
        if thread_ts:
            row = _read("SELECT app FROM slack_app_bindings WHERE channel=? AND thread_ts=?",
                        (channel, str(thread_ts)))
            if row and row[0] in APPS:
                return row[0]
        row = _read("SELECT app FROM slack_app_bindings WHERE channel=? AND thread_ts=''",
                    (channel,))
        if row and row[0] in APPS:
            return row[0]
    except Exception:  # noqa: BLE001
        return None
    return None


def app_for_task(task_number: int) -> Optional[str]:
    try:
        row = _read("SELECT app FROM slack_app_bindings WHERE task_number=? "
                    "ORDER BY updated_at DESC LIMIT 1", (int(task_number),))
    except Exception:  # noqa: BLE001
        return None
    return row[0] if row and row[0] in APPS else None


def outbound_app() -> str:
    """Unbound outbound (notifications, reminders, approval DMs, reports):
    the org setting ``slack_outbound_app``, read per call, so a super admin
    flips it without a deploy. The preferred app is honoured only while its
    token resolves; otherwise the org's other (or only) app sends."""
    names = usable_names()
    if len(names) == 1:
        return names[0]
    try:
        from neo.core import org_config
        v = (org_config.get(OUTBOUND_SETTING) or ECHO)
    except Exception:  # noqa: BLE001
        v = ECHO
    if v in names:
        return v
    return names[0] if names else ECHO


def app_for(channel: Optional[str], thread_ts: Optional[str] = None) -> str:
    """Which app posts into this conversation. Single-app mode => that app,
    without touching the database."""
    if not multi():
        return only_app() or ECHO
    return bound_app(channel or "", thread_ts) or outbound_app()


def token_for(channel: Optional[str], thread_ts: Optional[str] = None, *,
              app: Optional[str] = None) -> str:
    name = app or app_for(channel, thread_ts)
    return bot_token(name) or bot_token(ECHO) or bot_token(NEO)


# ---------------------------------------------------------------------------
# Socket-mode supervision for an additional app
# ---------------------------------------------------------------------------
CHECK_INTERVAL_SEC = 300
MAX_SILENCE_SEC = 14400


def supervise(
    bolt_app: Any,
    name: str,
    *,
    last_event: Callable[[], float],
    stamp: Callable[[], None],
    handler_factory: Optional[Callable[[Any, str], Any]] = None,
    check_interval: float = CHECK_INTERVAL_SEC,
    max_silence: float = MAX_SILENCE_SEC,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
    max_cycles: Optional[int] = None,
) -> None:
    """Own one app's Socket Mode connection forever: connect, watch,
    reconnect IN-PROCESS. Never ``os._exit``: this runs beside the echo
    intake, and a quiet second bot must not restart the first one.

    Silence past ``max_silence`` with auth.test ok is the half-open-WS case
    (reconnect); silence with failing auth is Slack trouble (hold steady).
    The app-level token is re-read every cycle, so a rotated xapp- is live
    on the next reconnect. ``max_cycles`` is for tests."""
    if handler_factory is None:
        def handler_factory(a, tok):  # noqa: E306
            from slack_bolt.adapter.socket_mode import SocketModeHandler
            return SocketModeHandler(a, tok)
    cycles = 0
    while max_cycles is None or cycles < max_cycles:
        cycles += 1
        handler = None
        try:
            tok = app_token(name)
            if not _app_shape_ok(tok):
                log.warning("slack-apps: %s app-level token gone — retrying later", name)
                sleep(check_interval)
                continue
            stamp()
            handler = handler_factory(bolt_app, tok)
            handler.connect()
            log.info("slack-apps: %s socket-mode connected (cycle %d)", name, cycles)
            while True:
                sleep(check_interval)
                if now() - float(last_event() or 0.0) >= max_silence:
                    try:
                        auth_ok = bool(bolt_app.client.auth_test().get("ok"))
                    except Exception:  # noqa: BLE001
                        auth_ok = False
                    if auth_ok:
                        log.warning("slack-apps: %s socket silent %ds with auth ok — "
                                    "reconnecting in-process", name, int(max_silence))
                        break
                if max_cycles is not None:
                    break
        except Exception:  # noqa: BLE001 — the intake must outlive any error
            log.exception("slack-apps: %s connection cycle failed — will reconnect", name)
        finally:
            if handler is not None:
                try:
                    handler.close()
                except Exception:  # noqa: BLE001
                    pass
        sleep(5)


__all__ = [
    "ECHO", "NEO", "APPS", "SlackApp", "bot_token", "app_token", "neo_configured",
    "intake", "remember", "name_for_token", "name_for_client", "bot_user_id",
    "self_user_ids", "other_app", "configure", "bind", "bound_app", "app_for_task",
    "outbound_app", "app_for", "token_for", "supervise", "usable", "usable_names",
    "multi", "only_app", "mark_unusable", "clear_unusable", "assistant_name",
]
