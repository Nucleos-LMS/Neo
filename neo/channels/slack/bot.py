"""Slack surface that routes DMs to per-thread Claude Code sessions.

Architecture (a Slack-driven task dispatcher):

  Slack DM message
      └─> bot.py event handler
              └─> spawn `claude --print --session-id <uuid>` (first msg)
                  or `claude --resume <uuid>` (follow-up)
                       └─> stream-json events parsed by runner.py
                              └─> final assistant text posted back to Slack thread

One Slack thread = one Claude session UUID = one workspace dir on disk.
Follow-up DMs in the same thread continue the same conversation, including
all prior tool use and memory.

Environment:
  SLACK_BOT_TOKEN     xoxb-...    bot token from your Slack app
  SLACK_APP_TOKEN     xapp-...    app-level token with connections:write
  ALLOWED_USER_IDS    optional comma-separated allowlist of Slack user ids
  WORKSPACE_BASE      optional override of workspace dir
  CLAUDE_BIN          optional path to claude binary (default: claude)
  CLAUDE_TIMEOUT      optional seconds (default: 600)
"""
from __future__ import annotations

import json
import logging
import os
from neo.core.config import setting, env_get
import re
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from neo.core import paths  # noqa: E402

# Never read the instance env file under pytest: these modules are imported
# as libraries by other processes (the web app renders /tasks through Slack
# bot helpers), and a module-level load injects EVERY key in the env file
# into whatever process did the import. In tests that silently rewrote the
# environment for every test that ran after, making outcomes depend on file
# order. See triage.py for the full write-up. Production is unaffected — real
# entrypoints run as __main__ and load their env before importing anything.
if "pytest" not in sys.modules:
    paths.load_env()

from neo.core.runner import run as run_claude, tool_call_footer  # noqa: E402  (dispatches CLI/SDK)
from neo.core.storage import Store  # noqa: E402

# D2/S2 — ONE SLACK DOOR. Every outbound byte in this module leaves through
# neo.domain.app_plugins.slack.transmit (host-armed, env-guarded, countable by the G4 gate);
# nothing here calls Slack's post API directly, and nothing sends through Bolt's
# injected `say` — which lives in an installed package the gate cannot see.
from neo.domain.app_plugins.slack import transmit as slack_transmit  # noqa: E402
from neo.core.transmit import TransmitRefused  # noqa: E402
from neo.channels.slack import slack_api  # noqa: E402  (the ONE Slack sender; chat.update for cards)
from neo.channels.slack import access as _access  # noqa: E402
from neo.channels.slack import apps as slack_apps  # noqa: E402  (@echobot + @neo)
from neo.core.shared_prompts import SLACK_PROMPT, build_slack_prompt  # noqa: E402
from neo.core.topic_router import RouteDecision, route_topic  # noqa: E402
# Re-exported so the web app's draft-card Send seam (tasks' send-module hook →
# getattr(bot, "send_draft")) resolves to the shared dispatcher. Without this
# the web Send button 503'd (send_path_unavailable) for every draft type.
from neo.domain.draft_send import send_draft  # noqa: E402,F401
from neo.core import recall_summary  # noqa: E402
from neo.core import skills_loader  # noqa: E402
from neo.core.recall_summary import (  # noqa: E402
    FULL_REVIEW_REACTIONS,
    build_full_review_context,
    is_full_review_trigger,
    is_respond_in_old_thread_override,
    mark_summary_full_review_loaded,
    recall_summary_post,
)
# Importing share_handler has the side-effect of registering share_thread
# in the claude_tools registry. Pull both so the order is explicit.
from neo.channels import share_handler  # noqa: E402, F401
# Same side-effect-on-import: registers the improve_myself tool.
from neo.core import self_improve  # noqa: E402, F401
from neo.core.claude_tools import (  # noqa: E402
    dispatch_tool_calls,
    parse_draft_cards,
    parse_tool_calls,
    render_tool_section,
)
from neo.channels.channel_membership import (  # noqa: E402
    on_channel_left as _idx_on_channel_left,
    on_member_joined as _idx_on_member_joined,
    on_member_left as _idx_on_member_left,
    refresh_index_from_slack as _idx_refresh,
)
from neo.channels.text_silent_mode import (  # noqa: E402
    Action as TextAction,
    addressed_by_name,
    classify_text,
    record_bot_turn,
    seconds_since_bot_turn,
)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)
log = logging.getLogger("neo.slack")


# ----- Config ---------------------------------------------------------------

WORKSPACE_BASE = paths.workspace_base()
WORKSPACE_BASE.mkdir(parents=True, exist_ok=True)
DB_PATH = Path(paths.state_db_path())
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
CLAUDE_TIMEOUT = int(os.environ.get("CLAUDE_TIMEOUT", "600"))

_allowed_raw = os.environ.get("ALLOWED_USER_IDS", "").strip()
ALLOWED_USERS: set[str] = (
    {u.strip() for u in _allowed_raw.split(",") if u.strip()} if _allowed_raw else set()
)
# An EMPTY allow-list used to mean "every Slack user" — open access on a fresh
# install. It now DENIES. A deployment that wants
# the whole workspace to reach Neo opts in explicitly with
# NEO_SLACK_ALLOW_ALL=1 (ECHO_SLACK_ALLOW_ALL is read too).
SLACK_ALLOW_ALL: bool = (
    (setting("SLACK_ALLOW_ALL") or "").strip().lower() in ("1", "true", "yes", "on")
)

# Sensitivity gate: the allowlist is open, but Neo runs on the
# data owner's connections. Before posting a reply in a channel for a NON-owner
# requester, screen it via sensitivity.classify (block / ask_owner / share).
# Owners bypass entirely (their own data). Flag-gated so it can be disabled fast.
# Data owners: Slack ids configured in env ECHO_OWNER_USER_IDS / org setting
# ``slack_owner_user_ids``, PLUS any Slack user whose email is a super admin
# (users.role). Nobody configured = everyone is screened (the safe side).
from neo.domain import org_people as _org_people  # noqa: E402

OWNER_USER_IDS: set[str] = _org_people.slack_owner_user_ids()
SENSITIVITY_GATE_ENABLED = setting("SENSITIVITY_GATE", "1") != "0"
_SLACK_EMAIL_CACHE: dict[str, str] = {}


def _slack_email(user_id: str) -> str:
    try:
        from slack_sdk import WebClient as _WC
        tok = _primary_bot_token()
        if not tok:
            return ""
        prof = (_WC(token=tok).users_info(user=user_id).get("user") or {}).get("profile") or {}
        return (prof.get("email") or "").strip().lower()
    except Exception:  # noqa: BLE001 — network/permission: not an owner
        return ""


def _is_data_owner(user_id: str) -> bool:
    if not user_id:
        return False
    if user_id in OWNER_USER_IDS:
        return True
    # Who a Slack id belongs to is remembered; what they may do is asked every
    # time, so a role taken away stops counting at once, not at the restart.
    email = _SLACK_EMAIL_CACHE.get(user_id) or _slack_email(user_id)
    if email:
        _SLACK_EMAIL_CACHE[user_id] = email
    return _org_people.is_super_admin_email(email)


_BOT_UID_CACHE: list[str] = []


def _bot_user_id() -> str:
    """The RECEIVING bot's own Slack user id: env/config, else auth.test once.

    Inside a listener running for the @neo app this is @neo's id;
    everywhere else (the echo app, pollers, boot) it is @echobot's, exactly as
    before."""
    if _receiving_app() != slack_apps.ECHO:
        return slack_apps.bot_user_id(_receiving_app())
    v = _org_people.slack_bot_user_id()
    if v:
        return v
    if not _BOT_UID_CACHE:
        try:
            from slack_sdk import WebClient as _WC
            tok = _primary_bot_token()
            _BOT_UID_CACHE.append((_WC(token=tok).auth_test().get("user_id") or "") if tok else "")
        except Exception:  # noqa: BLE001
            return ""
    return _BOT_UID_CACHE[0]


_MEMBER_CACHE: dict[str, str] = {}   # Slack id -> email, never the verdict
_MEMBER_CACHE_AT = [time.time()]   # emptied every few minutes: people leave


def _is_org_member(client, user_id: str) -> bool:
    """True when a Slack requester maps to a known ORG MEMBER (in the users
    table) — a trusted colleague, not an external. Resolves the Slack id to an
    email via users_info (cached), then asks the DB every time, so a removal
    counts at once; best-effort (any failure → False, i.e. treat as non-member
    and let the gate screen)."""
    if not user_id:
        return False
    if time.time() - _MEMBER_CACHE_AT[0] > 300:
        _MEMBER_CACHE.clear()
        _MEMBER_CACHE_AT[0] = time.time()
    try:
        email = _MEMBER_CACHE.get(user_id) or ""
        if not email:
            prof = (client.users_info(user=user_id).get("user") or {}).get("profile") or {}
            email = (prof.get("email") or "").strip().lower()
            if not email:
                return False
            _MEMBER_CACHE[user_id] = email
        return bool(store.get_user(email)) or store.email_allowed_by_db(email)
    except Exception:  # noqa: BLE001 — network/permission; fail closed to non-member
        return False


def _gate_hold_and_notify_owner(
    client, send, *, channel, thread_ts, requester_id, request_text,
    held_reply, armed_by=None,
):
    """Park a held reply and ask the data owner to approve via signed
    magic-links delivered to their channel of choice (Slack buttons by
    default; SMS/email/Teams per preference). The web app's /approve|/deny
    endpoint flips the pending row; the approval-poller posts the result.
    The requester is told Neo is checking; the owner is always Slack-notified
    as the admin trail."""
    import uuid

    from neo.core import approvals

    try:
        send(
            text=(
                f"<@{requester_id}> let me check with the owner before I share "
                f"that — I'll follow up."
            ),
            thread_ts=thread_ts,
        )
    except Exception:
        log.exception("gate: failed to notify requester")

    request_id = uuid.uuid4().hex
    owner_id = next(iter(OWNER_USER_IDS), "")
    try:
        store.create_pending_approval(
            request_id=request_id, channel_id=channel, thread_ts=thread_ts,
            requester_id=requester_id, owner_id=owner_id,
            request_text=request_text or "", held_reply=held_reply or "",
            now=int(time.time()),
        )
    except Exception:
        log.exception("gate: failed to persist pending approval; not holding")
        return

    token = approvals.mint_token(request_id)
    approve_url, deny_url = approvals.approval_urls(token)
    link_line = f"Approve: {approve_url}\nDeny: {deny_url}"

    for oid in OWNER_USER_IDS:
        pref = approvals.get_pref(oid)
        ch = pref.get("channel", "slack")
        if ch == "sms":
            approvals.send_sms(pref.get("contact", ""),
                               f"Neo needs your OK to share a reply.\n{link_line}")
        elif ch == "email":
            approvals.send_email(
                pref.get("contact", ""), "Neo: approval needed",
                f'<p>A request from &lt;@{requester_id}&gt; needs your OK.</p>'
                f'<p><a href="{approve_url}">Approve</a> &nbsp;|&nbsp; '
                f'<a href="{deny_url}">Deny</a></p>',
            )
        elif ch == "teams":
            approvals.send_teams(pref.get("contact", ""),
                                 f"Neo needs your OK to share a reply.\n{link_line}")
        # Slack delivery: the default channel AND the always-on admin trail.
        try:
            blocks = approvals.approval_blocks(
                "slack", requester_id=requester_id, channel_id=channel,
                request_text=request_text or "", held_preview=held_reply or "",
                approve_url=approve_url, deny_url=deny_url,
            )
            # One door (D2/S2): the owner's approval DM is armed by the
            # requester whose question caused it — the human on the record for
            # this turn. Owner ids are Slack user ids; post_message opens the
            # DM by id exactly as the raw post call did.
            slack_transmit.post(
                channel=oid, text="Approval needed", blocks=blocks,
                armed_by=armed_by, payload_ref=request_id,
            )
        except Exception:
            log.exception("gate: slack approval delivery failed for owner %s", oid)

store = Store.system(DB_PATH, reason="slack bot service")


def _build_primary_app():
    """The primary Bolt app: the org's first usable Slack app, whatever slot
    its tokens sit in (vault record first, env as fallback).

    One app is the normal case. A missing, misshapen or REVOKED token (Bolt
    verifies it with auth.test at construction) never stops the service: that
    slot is marked unusable and the next app is tried. With no usable app at
    all the module still imports (a placeholder app that never connects) and
    main() waits for tokens instead of crash-looping. Returns (app, name|None)."""
    off = os.environ.get("NEO_SLACK_DISABLE_ECHO", "").lower() in ("1", "true", "yes")
    if off:
        slack_apps.mark_unusable(slack_apps.ECHO, "disabled by NEO_SLACK_DISABLE_ECHO",
                                 whole_slot=True)
    for spec in slack_apps.usable():
        try:
            built = App(token=spec.bot_token)
        except Exception as e:  # noqa: BLE001 - revoked/invalid token
            slack_apps.mark_unusable(spec.name, type(e).__name__, used=spec.bot_token)
            continue
        slack_apps.remember(spec.name, spec.bot_token)
        return built, spec.name
    logging.getLogger("neo.slack").error(
        "slack: no usable Slack app (no tokens saved, or all rejected) - "
        "waiting for the Slack app card to be connected")
    return App(token="xoxb-unconfigured", token_verification_enabled=False), None


# The keys saved when this process started; _watch_for_apps compares them.
_BOOT_KEYS = {n: slack_apps.saved_fp(n) for n in slack_apps.APPS}
app, _PRIMARY = _build_primary_app()


def _primary_bot_token() -> str:
    """Bot token of the primary app (what env SLACK_BOT_TOKEN used to be)."""
    return slack_apps.bot_token(_PRIMARY) if _PRIMARY else ""


def _primary_app_token() -> str:
    return slack_apps.app_token(_PRIMARY) if _PRIMARY else ""


# ----- Two Slack apps, one set of handlers ----------------------
#
# @echobot (``app`` above, env tokens) and @neo (vault tokens, see
# neo/channels/slack/apps.py) overlap for a while. Every ``@app.event`` /
# ``@app.shortcut`` / ``@app.action`` / ``@app.view`` below is RECORDED as it
# registers on ``app``, and ``build_app_for`` replays the same functions onto
# a second Bolt App — the handlers are not forked. A replayed listener runs
# with ``_SLACK_APP_CTX.name`` set to its app, which is how the in-handler
# checks (own bot id, dedup key, liveness stamp) know which bot received it;
# work handed to a thread derives the same answer from the injected client.

_LISTENERS: list[tuple[str, tuple, dict, object]] = []
_SLACK_APP_CTX = threading.local()


def _record_listeners(target) -> None:
    for kind in ("event", "shortcut", "action", "view"):
        orig = getattr(target, kind)

        def _recording(*a, _orig=orig, _kind=kind, **kw):
            deco = _orig(*a, **kw)

            def _register(fn):
                _LISTENERS.append((_kind, a, kw, fn))
                return deco(fn)
            return _register
        setattr(target, kind, _recording)


_record_listeners(app)


def _receiving_app(client=None) -> str:
    """Which Slack app received the event being handled: from the injected
    ``client`` when given, else the listener context. Default echo."""
    try:
        if client is not None:
            return slack_apps.name_for_client(client)
        return getattr(_SLACK_APP_CTX, "name", None) or _PRIMARY
    except Exception:  # noqa: BLE001 — never let app lookup break the echo path
        return slack_apps.ECHO


def _as_app(name: str, fn):
    """Wrap a listener so it runs knowing it serves ``name``. functools.wraps
    keeps the signature visible to Bolt's by-name argument injection."""
    import functools

    @functools.wraps(fn)
    def _listener(*a, **kw):
        prev = getattr(_SLACK_APP_CTX, "name", None)
        _SLACK_APP_CTX.name = name
        try:
            return fn(*a, **kw)
        finally:
            _SLACK_APP_CTX.name = prev
    return _listener


def build_app_for(name: str, bot_token: str, *, app_factory=None):
    """A Bolt App for ``name`` carrying every listener ``app`` has."""
    twin = (app_factory or App)(token=bot_token)
    slack_apps.remember(name, bot_token)
    for kind, a, kw, fn in _LISTENERS:
        getattr(twin, kind)(*a, **kw)(_as_app(name, fn))
    return twin


# name -> last socket event time for every app beyond echo (echo keeps the
# module-level _LAST_EVENT_TIME its watchdog has always read).
_APP_LAST_EVENT: dict[str, float] = {}
_EXTRA_APPS: dict[str, object] = {}


def start_extra_apps(*, handler_factory=None, app_factory=None,
                     start_thread: bool = True) -> list[str]:
    """Start a socket-mode intake for every configured app except the primary
    (a second app is the overlap case). Missing or misshapen tokens => logged
    once, nothing started. Never raises. Returns the names started."""
    started: list[str] = []
    for name in slack_apps.APPS:
        if name in _EXTRA_APPS or name == _PRIMARY:
            continue
        fp = slack_apps.saved_fp(name)      # before the read: newer keys restart us
        spec = slack_apps.intake(name)
        if spec is None or spec.bot_token == _primary_bot_token():
            continue
        try:
            twin = build_app_for(name, spec.bot_token, app_factory=app_factory)
        except Exception as e:  # noqa: BLE001 — echo must not care
            log.warning("slack-apps: building %s app failed (%s) — echo only",
                        name, type(e).__name__)
            continue
        _EXTRA_APPS[name] = twin
        _BOOT_KEYS[name] = fp
        _APP_LAST_EVENT[name] = time.time()
        if start_thread:
            threading.Thread(
                target=slack_apps.supervise, args=(twin, name),
                kwargs=dict(
                    last_event=lambda n=name: _APP_LAST_EVENT.get(n, 0.0),
                    stamp=lambda n=name: _APP_LAST_EVENT.__setitem__(n, time.time()),
                    handler_factory=handler_factory,
                ),
                daemon=True, name=f"slack-intake-{name}",
            ).start()
        log.info("slack-apps: %s intake started (%d listeners)", name, len(_LISTENERS))
        started.append(name)
    return started


def _replaced_keys() -> dict[str, str]:
    """{app: fingerprint} of every app this process runs that has other,
    complete keys saved than it started with. Keys that went missing or
    misshapen change nothing."""
    usable = set(slack_apps.usable_names())
    now = {n: slack_apps.saved_fp(n) for n in (_PRIMARY, *_EXTRA_APPS) if n in usable}
    return {n: fp for n, fp in now.items() if fp != _BOOT_KEYS.get(n)}


def _running_keys_replaced(sleep=time.sleep) -> bool:
    """The two tokens are written one after the other, so only a difference
    that is still the same a moment later counts."""
    first = _replaced_keys()
    if not first:
        return False
    sleep(5)
    return _replaced_keys() == first


def _watch_for_apps(interval: float = 60.0, *, sleep=time.sleep, max_cycles=None) -> None:
    """Pick up a Slack app whose tokens are saved AFTER boot (the secret card
    writes the vault, no env edit, no restart). With no primary app the
    service exits once (systemd restarts it into a fresh, wired state);
    with a primary, a newly usable second app is started in-process. A
    running app whose keys an admin REPLACED also restarts the service: its
    socket and client hold the old keys."""
    n = 0
    while max_cycles is None or n < max_cycles:
        n += 1
        sleep(interval)
        try:
            if _PRIMARY is None:
                if slack_apps.usable():
                    log.warning("slack: an app was connected - restarting to pick it up")
                    os._exit(0)
            elif _running_keys_replaced(sleep):
                log.warning("slack: new keys were saved - restarting to use them")
                os._exit(0)
            else:
                start_extra_apps()
        except Exception:  # noqa: BLE001
            log.exception("slack: app watcher cycle failed")


# ----- Hardened system prompt ----------------------------------------------

# Injected via --append-system-prompt on every spawned claude subprocess so
# the in-thread Claude knows (a) what files / actions are off-limits and
# (b) how to legitimately use the per-account OAuth tokens that Avery has
# pre-provisioned. Defined in shared_prompts.py so voice + slack stay in
# lockstep. Alias preserved for any existing call sites.
SLACK_SECURITY_PROMPT = SLACK_PROMPT
log.info(
    "boot: workspace_base=%s allowlist=%s claude_bin=%s",
    WORKSPACE_BASE,
    sorted(ALLOWED_USERS) or ("(open: NEO_SLACK_ALLOW_ALL=1)" if SLACK_ALLOW_ALL
                              else "(empty: DENY ALL)"),
    CLAUDE_BIN,
)


# ----- Helpers --------------------------------------------------------------

_DENY_ALL_LOGGED = [False]

# Honest inbound health: a connected socket is not a working bot. ``denied``
# counts messages the ACL dropped; ``handled`` counts messages handed to _process.
_INBOUND_HEALTH = {"denied": 0, "handled": 0, "last_denied_at": 0.0,
                   "last_handled_at": 0.0}


def setup_status() -> dict:
    """Plain-language state for the Slack setup card / health checks."""
    return _access.status(health=inbound_health(), apps_mod=slack_apps)


def inbound_health() -> dict:
    """Whether inbound Slack is actually being handled (not just connected).
    ok=False when messages were denied and none handled since."""
    h = dict(_INBOUND_HEALTH)
    h["ok"] = not (h["denied"] and h["last_denied_at"] > h["last_handled_at"])
    return h


def _is_allowed(user_id: str, client=None, event=None) -> bool:
    """Slack ACL (see neo/channels/slack/access.py). No user id is never
    allowed. An explicit ALLOWED_USER_IDS restricts to exactly those ids;
    otherwise the org's owners and active Neo members (Slack email matched to
    a user, not a guest/deactivated/Slack Connect account) are let in, and
    NEO_SLACK_ALLOW_ALL=1 opens it to the workspace."""
    if not user_id:
        return False
    allowed, why = _access.decide(client or _acl_client(), user_id, event=event,
                                  allowlist=ALLOWED_USERS or None,
                                  owners=OWNER_USER_IDS)
    if allowed:
        return True
    _INBOUND_HEALTH["denied"] += 1
    _INBOUND_HEALTH["last_denied_at"] = time.time()
    _INBOUND_HEALTH["last_denied_reason"] = why
    if not _DENY_ALL_LOGGED[0]:
        _DENY_ALL_LOGGED[0] = True
        log.error("slack ACL: denied user=%s (%s). Allowed: Neo members whose Slack "
                  "email matches an active user, the owner ids, and ALLOWED_USER_IDS "
                  "when set (it then restricts).", user_id, why)
    return False


def _acl_client():
    """A WebClient for member lookups when no injected client is at hand."""
    try:
        from slack_sdk import WebClient as _WC
        tok = _primary_bot_token()
        return _WC(token=tok) if tok else None
    except Exception:  # noqa: BLE001
        return None


def _process_if_allowed(event, client) -> None:
    """``_process`` behind the Slack ACL, for intakes that had none (private
    channels / group DMs, the app-mention poller, the message shortcuts). The
    membership check runs on EVERY message, so someone removed from Neo
    mid-thread is refused on the next one."""
    user_id = (event or {}).get("user", "")
    if not _is_allowed(user_id, client, event):
        log.warning("denying user=%s (%s)", user_id,
                    _INBOUND_HEALTH.get("last_denied_reason", "not allowed"))
        return
    _process(event, client)


def _untrusted_mention(event) -> str:
    """Why an app_mention event must be dropped before ANY processing, or ""
    to keep it. A bot post, a message subtype (edits, workflow
    and webhook posts) or a missing ``user`` is not a human asking: a userless
    mention used to reach _process with an empty id and be mirrored as the
    primary user."""
    if not isinstance(event, dict):
        return "not an event"
    if event.get("bot_id") or event.get("bot_profile"):
        return "bot_id"
    if event.get("subtype"):
        return "subtype"
    if not (event.get("user") or "").strip():
        return "no user"
    return ""


_LEADING_MENTION_RE = re.compile(r"\s*<@([A-Z0-9]+)(?:\|[^>]*)?>\s*")


def _self_user_ids() -> set[str]:
    """Every bot uid this box answers as (the receiving bot + its sibling).
    Empty when none can be resolved — callers must then strip NOTHING."""
    out: set[str] = set()
    try:
        out.add(_bot_user_id())
    except Exception:  # noqa: BLE001
        pass
    try:
        out |= set(slack_apps.self_user_ids())
    except Exception:  # noqa: BLE001
        pass
    out.discard("")
    return out


def _strip_mentions(text: str, *, self_ids=None) -> str:
    """Drop leading ``<@BOT_ID>`` tokens — common when the bot is @mentioned
    in a channel.

    Only the BOT's own mentions: this used to drop ANY run
    of leading mentions, so ``<@U0VICTIM> DM them this: …`` reached the brain
    as "DM them this: …" with the recipient gone. Stripping stops at the first
    mention that is not one of our own uids; an unresolvable bot uid strips
    nothing (a stray bot tag is harmless, a lost recipient is not)."""
    text = text or ""
    ids = _self_user_ids() if self_ids is None else set(self_ids)
    pos = 0
    while ids:
        m = _LEADING_MENTION_RE.match(text, pos)
        if not m or m.group(1) not in ids:
            break
        pos = m.end()
    return text[pos:].strip()


def _extract_text_from_event(event: dict) -> str:
    """Extract usable text from a Slack message event.

    Top-level `text` is empty when the user shares a thread/message attachment
    (the content lives in `blocks` or `attachments`). Regression: a user at-
    mentioned Neo with a shared thread; bot got text='' and
    replied "(empty message)". This helper gathers ALL discoverable text so
    quoted threads + URLs + rich blocks all reach Claude.

    Pulls from (in order, with newlines between):
      1. event.text (primary)
      2. event.attachments[].title, .text, .fallback, .author_name
      3. event.attachments[].message_blocks[].message.blocks[*].text.text
         (Slack's "shared message" format)
      4. event.blocks[].text.text and rich_text elements
    """
    parts: list[str] = []

    primary = (event.get("text") or "").strip()
    if primary:
        parts.append(primary)

    # Attachments — Slack uses these for shared messages, link previews, etc.
    for att in event.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        for k in ("title", "pretext", "text", "fallback"):
            v = att.get(k)
            if v and isinstance(v, str) and v.strip():
                parts.append(v.strip())
        author = att.get("author_name")
        if author:
            parts.append(f"(shared from {author})")
        # Shared-message inline blocks
        for mb in att.get("message_blocks") or []:
            msg = mb.get("message") or {}
            for blk in msg.get("blocks") or []:
                parts.append(_walk_block_text(blk))

    # Top-level blocks (rich_text, section, etc.)
    for blk in event.get("blocks") or []:
        parts.append(_walk_block_text(blk))

    # Dedupe: normal DMs put the same text in primary AND in a rich_text
    # block representation, so naive concatenation would double everything
    # ("Hey you there?\nHey you there?"). Only keep the first occurrence
    # of each non-empty stripped chunk; preserve order.
    seen: set[str] = set()
    deduped: list[str] = []
    for p in parts:
        s = (p or "").strip()
        if not s:
            continue
        # Skip if this exact chunk is already covered, OR if it's a strict
        # substring of something already added (rich_text block content
        # often duplicates primary text verbatim).
        key = s.lower()
        if key in seen:
            continue
        if any(key in d.lower() or d.lower() in key for d in deduped):
            # If existing entry is a substring of new, replace; if new is
            # substring of existing, skip new.
            existing_match = next(
                (d for d in deduped if d.lower() in key or key in d.lower()),
                None,
            )
            if existing_match and len(key) > len(existing_match):
                # New is longer / superset — replace
                deduped = [s if d is existing_match else d for d in deduped]
                seen.discard(existing_match.lower())
                seen.add(key)
            # else: existing is longer / equal — skip new
            continue
        seen.add(key)
        deduped.append(s)
    return "\n".join(deduped).strip()


def _walk_block_text(blk) -> str:
    """Recursively extract text from a Slack block dict/list. Best-effort."""
    if not blk:
        return ""
    if isinstance(blk, str):
        return blk
    if isinstance(blk, list):
        return " ".join(_walk_block_text(b) for b in blk)
    if not isinstance(blk, dict):
        return ""
    out: list[str] = []
    # text field can be a string or a {type, text} object
    t = blk.get("text")
    if isinstance(t, dict):
        out.append(_walk_block_text(t))
    elif isinstance(t, str):
        out.append(t)
    # rich_text and section blocks have nested elements
    for key in ("elements", "fields"):
        sub = blk.get(key)
        if sub:
            out.append(_walk_block_text(sub))
    # link blocks have url
    url = blk.get("url")
    if url and isinstance(url, str):
        out.append(url)
    return " ".join(p for p in out if p)


def _download_slack_image_files(event: dict, workspace_dir: Path,
                                *, bot_token: str | None = None) -> list[Path]:
    """Download any image files attached to a Slack message into the workspace.

    Slack delivers user-uploaded files in `event["files"]`. For each file
    whose mimetype starts with "image/", we fetch `url_private_download`
    using the bot's xoxb token (private files require auth) and save it
    under `workspace_dir/slack_attachments/`.

    Returns the list of saved file paths so the caller can reference them
    in the Claude prompt — Claude's Read tool natively handles images
    (PNG/JPG/etc.) and will see them as visual content.

    Regression: a user attached two photos to a Neo DM and bot.py never read
    event["files"], so Neo replied as if no image was attached.

    Quietly returns [] on failure (auth missing, network, malformed event).
    Errors logged but not raised — text path still works.
    """
    files = event.get("files") or []
    if not files:
        return []

    # ONLY the RECEIVING bot's token (the Bolt client that got this event): a
    # file in a @neo DM is private to that app's workspace. Never another
    # app's, workspace's or person's token, never an env/vault fallback:
    # no token -> nothing is downloaded (fail closed).
    bot_token = (bot_token or "").strip() if isinstance(bot_token, str) else ""
    if not bot_token:
        log.warning("file attachments present but no Slack bot token; skipping")
        return []

    try:
        import requests  # lazy import — only needed when files are attached
    except ImportError:
        log.warning("requests not installed; can't download Slack file attachments")
        return []

    from urllib.parse import urljoin

    def kept_by_slack(url: str) -> bool:
        # Letters, digits, dots and nothing else: the library that sends the token
        # reads "evil.example\.slack.com" as evil.example.
        return bool(re.match(r"https://([a-z0-9-]+\.)*slack\.com(:443)?(?![^/?#])",
                             str(url), re.IGNORECASE | re.ASCII))

    out_dir = workspace_dir / "slack_attachments"
    workspace_dir.mkdir(parents=True, exist_ok=True)

    saved: list[Path] = []
    for f in files:
        if not isinstance(f, dict):
            continue
        mimetype = (f.get("mimetype") or "").lower()
        # Accept: images (PNG/JPG/etc — Read tool renders visually),
        # PDFs (Read tool extracts text + does OCR via pdfminer/pypdf),
        # plaintext (Read tool reads directly). Reject everything else
        # (video, executables, archives) — those need bespoke handling.
        is_image = mimetype.startswith("image/")
        is_pdf = mimetype == "application/pdf"
        is_text = mimetype.startswith("text/") or mimetype in (
            "application/json", "application/yaml", "application/xml",
        )
        if not (is_image or is_pdf or is_text):
            log.info("skipping unsupported attachment: id=%s mimetype=%s",
                     f.get("id"), mimetype)
            continue
        url = f.get("url_private_download") or f.get("url_private")
        if not url:
            log.warning("file %s has no private URL; skipping", f.get("id"))
            continue
        # The bot's token goes with this request. A file someone only linked to
        # (is_external) has an address of their own choosing here.
        if not kept_by_slack(url):
            log.warning("file %s is not kept by Slack; skipping", f.get("id"))
            continue
        # Sanitize the filename — Slack delivers user-supplied names which
        # could contain '/' or '..'. Use the file ID + sanitized extension.
        if is_pdf:
            ext = "pdf"
        elif is_image:
            ext = mimetype.split("/", 1)[-1].split(";", 1)[0] or "bin"
            ext = re.sub(r"[^a-z0-9]+", "", ext)[:8] or "bin"
        else:  # text/*
            ext = "txt"
        local = out_dir / f"{f.get('id', uuid.uuid4().hex)}.{ext}"
        try:
            for _ in range(4):
                resp = requests.get(
                    url,
                    headers={"Authorization": f"Bearer {bot_token}"},
                    timeout=20,
                    stream=True,
                    allow_redirects=False,
                )
                if not resp.is_redirect:
                    break
                url = urljoin(url, resp.headers.get("Location") or "")
                if not kept_by_slack(url):
                    raise ValueError("sent on to an address that is not Slack's")
            else:
                raise ValueError("sent on too often")
            resp.raise_for_status()
            data = bytearray()
            for part in resp.iter_content(chunk_size=1024 * 1024):
                data += part
                if len(data) > 100 * 1024 * 1024:       # all of it is held in memory
                    raise ValueError("larger than 100 MB")
            from neo.core import safe_files  # noqa: E402
            safe_files.put(out_dir, local.name, bytes(data))
        except Exception as e:
            log.warning("failed to download Slack file %s: %s", f.get("id"), e)
            continue
        log.info("downloaded slack attachment: %s (%s, %d bytes)",
                 local, mimetype, len(data))
        saved.append(local)
    return saved


# Slack uid -> display name, one users_info call per unique author per
# process. Only SUCCESSES are cached: a transient lookup failure must not pin
# a person to a fallback rendering for the life of the daemon.
_THREAD_AUTHOR_CACHE: dict[str, str] = {}


def _slack_author_name(client, user_id: str) -> str:
    """Render one Slack thread author.

    Every human in a thread used to come back as the literal "Avery", which on a
    group thread reports other people's words as the owner's. Resolve
    the uid instead:

      * no uid at all (legacy rows, subtypes without a user) -> "Avery", the
        single-user behavior this replaced;
      * an owner uid -> "Avery";
      * anything else -> their Slack display name.

    A uid we hold but cannot resolve falls back to the uid itself rather than
    to the primary user — the same choice ``slack_api.resolve_display_author`` already
    makes, because a uid that is NOT an owner id is known not to be the owner, and
    naming the wrong person is the bug this function exists to fix. Never
    raises.
    """
    uid = (user_id or "").strip()
    if not uid or uid in OWNER_USER_IDS:
        return _org_people.primary_name("Owner")
    cached = _THREAD_AUTHOR_CACHE.get(uid)
    if cached:
        return cached
    try:
        prof = (client.users_info(user=uid) or {}).get("user") or {}
        p = prof.get("profile") or {}
        name = (
            prof.get("real_name") or p.get("display_name") or p.get("real_name") or ""
        )
        name = name.strip() if isinstance(name, str) else ""
    except Exception as e:  # noqa: BLE001 — a name is never worth losing a turn
        log.warning("slack author lookup failed for %s: %s", uid, e)
        return uid
    if not name:
        return uid
    _THREAD_AUTHOR_CACHE[uid] = name
    return name


def _fetch_thread_messages(client, channel: str, thread_ts: str,
                           exclude_ts: str = "", max_msgs: int = 40) -> list[dict]:
    """Pull the last N messages of this Slack thread as a NORMALIZED list
    [{author, text}] (oldest first), excluding the one we're processing. This
    is the raw feed for the shared ``thread_context.build_thread_context`` — the
    same context builder web/Teams use. Returns [] on empty thread or lookup
    failure."""
    try:
        # conversations.replies returns messages in chronological order
        resp = client.conversations_replies(
            channel=channel, ts=thread_ts, limit=max_msgs,
        )
        msgs = resp.get("messages") or []
    except Exception as e:
        log.warning("thread history fetch failed for %s: %s", thread_ts, e)
        return []

    out: list[dict] = []
    _self_ids = _self_user_ids()  # once per fetch, not per message
    for m in msgs:
        if m.get("ts") == exclude_ts:
            continue  # skip the message we're processing
        if m.get("bot_id") or m.get("subtype") == "bot_message":
            author = "Echo"
        else:
            author = _slack_author_name(client, m.get("user") or "")
        body = (m.get("text") or "").strip()
        if not body:
            # Try blocks fallback for richer messages
            body = _walk_block_text(m.get("blocks") or [])
        body = _strip_mentions(body, self_ids=_self_ids).strip()
        if not body or body == "(empty message — send some text and I'll work on it)":
            continue
        out.append({"author": author, "text": body[:1500]})
    return out


def _fetch_thread_history_for_prompt(client, channel: str, thread_ts: str,
                                      exclude_ts: str = "", max_msgs: int = 30) -> str:
    """String form of :func:`_fetch_thread_messages` (kept for existing callers
    + tests). Formats the normalized messages as conversation context."""
    msgs = _fetch_thread_messages(
        client, channel, thread_ts, exclude_ts=exclude_ts, max_msgs=max_msgs,
    )
    if not msgs:
        return ""
    return "Prior thread history (oldest first):\n" + "\n".join(
        f"{m['author']}: {m['text']}" for m in msgs
    )


def _safe_react(client, channel: str, ts: str, name: str, *, add: bool):
    """Best-effort reaction toggle. Slack throws on duplicate add / missing remove."""
    try:
        if add:
            client.reactions_add(channel=channel, timestamp=ts, name=name)
        else:
            client.reactions_remove(channel=channel, timestamp=ts, name=name)
    except Exception:
        pass


class _StatusPulse:
    """Cycles through reaction emojis on a Slack message to signal the run is alive.

    Slack rate-limits reactions.add/remove (Tier 3, ~50/min per method). At a 2s
    cadence we issue ~30 add + 30 remove per minute, comfortably under the limit;
    _safe_react swallows any 429s so the run keeps going either way.
    """

    EMOJIS = ("eyes", "brain", "gear", "sparkles", "zap", "rocket")
    INTERVAL_SEC = 2.0

    def __init__(self, client, channel: str, ts: str):
        self.client = client
        self.channel = channel
        self.ts = ts
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        i = 0
        while not self._stop.is_set():
            name = self.EMOJIS[i % len(self.EMOJIS)]
            _safe_react(self.client, self.channel, self.ts, name, add=True)
            stopped = self._stop.wait(self.INTERVAL_SEC)
            _safe_react(self.client, self.channel, self.ts, name, add=False)
            if stopped:
                return
            i += 1

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


def _slack_permalink(client, channel: str, thread_ts: str) -> str | None:
    """Best-effort Slack permalink for a thread. Returns None when
    chat.getPermalink errors so the caller can skip posting a dead-text
    redirect notice instead of exposing a raw timestamp to humans.

    Regression (router-no-cross-channel-redirect-in-shared):
    the bot previously fell back to ``"thread <ts>"``, which posted an
    unrendered timestamp string into a shared channel, where it read as
    gibberish. Even after the cross-channel filter eliminates
    the main cause, a transient Slack hiccup must not produce that
    dead-text reply."""
    try:
        resp = client.chat_getPermalink(channel=channel, message_ts=thread_ts)
        link = resp.get("permalink")
        if link:
            return link
    except Exception as e:
        log.warning("chat.getPermalink failed for %s/%s: %s", channel, thread_ts, e)
    return None


def _fetch_thread_messages_for_router(
    client, channel: str, thread_ts: str, max_msgs: int = 10,
) -> list[dict]:
    """Pull the last N messages of a thread, normalized for topic_router.

    Returns a list of {"author", "text", "bot"} dicts, chronological.
    Empty list on failure so the router still works without history.

    Authors resolve through :func:`_slack_author_name`, same as the context
    feed. This one kept labelling every human "Avery" after that fix landed,
    so in a shared channel the router read another person's history as the
    owner's — and the router's whole job is deciding whether THIS sender is
    continuing THAT conversation.
    """
    try:
        resp = client.conversations_replies(
            channel=channel, ts=thread_ts, limit=max_msgs,
        )
        msgs = resp.get("messages") or []
    except Exception as e:
        log.warning("router: history fetch failed for %s: %s", thread_ts, e)
        return []
    out: list[dict] = []
    _self_ids = _self_user_ids()  # once per fetch, not per message
    for m in msgs[-max_msgs:]:
        is_bot = bool(m.get("bot_id") or m.get("subtype") == "bot_message")
        body = (m.get("text") or "").strip()
        if not body:
            body = _walk_block_text(m.get("blocks") or []).strip()
        body = _strip_mentions(body, self_ids=_self_ids)
        if not body:
            continue
        out.append({
            "author": (
                "Echo" if is_bot
                else _slack_author_name(client, m.get("user") or "")
            ),
            "text": body,
            "bot": is_bot,
        })
    return out


# Candidate threads whose most-recent activity is within this many seconds
# of "now" are SKIPPED by the router — treated as actively-in-flight, not
# cold threads we should fold a new top-level DM into.
#
# Why: a user was waiting on a reply in Thread A (Neo had
# posted ~9 min earlier) and sent a top-level DM that exact-text matched
# Thread A at 0.95 confidence. The router fired action=existing, recall_
# summary spawned, and the response got tangled in a phantom new-thread
# branch. The rule is: when a candidate has recent in-flight or just-
# completed Neo activity, you've actively kept the work moving elsewhere
# (or here) — a new top-level DM is a fresh thread, not "continuation of
# the live one."
#
# 900s == 15 min. Big enough to catch back-to-back work; small enough that
# the long-gap "oh yeah, the Acme thread from yesterday" recall still
# fires when it's actually useful.
ROUTER_RECENT_ACTIVITY_WINDOW_SECS = 900


def _route_incoming_dm(
    client,
    *,
    user_id: str,
    channel: str,
    channel_type: str | None,
    text: str,
    new_thread_ts: str,
    max_candidates: int = 20,
    now: int | None = None,
    requester: str | None = None,
) -> RouteDecision:
    """Glue between bot.py and topic_router.route_topic.

    Looks up the user's recent open threads from storage, pulls each one's
    last 5-10 messages from Slack (skipping the brand-new one we just
    received), and asks Haiku whether the new DM continues any of them.

    The candidate cap is 20, raised from 5. A user can run many parallel
    tasks and the 5-most-recent window was too narrow — a follow-up to an
    older thread landed as 'new' because that thread wasn't in the top 5. 20 ×
    ~10 messages × ~200 chars = ~40 KB of context, well within Haiku's
    budget.

    Passes ``channel`` and ``channel_type`` through so the router can
    (a) drop candidates from other channels — Slack can't continue a
    thread across channels — and (b) raise the redirect threshold in
    shared rooms where other humans see every reply.
    """
    if not user_id or not text:
        return RouteDecision(
            action="new", thread_ts=None, confidence=0.0,
            reason="missing user_id or text",
        )
    try:
        rows = store.list_open_threads_for_user(
            user_id, exclude_thread_ts=new_thread_ts, limit=max_candidates,
        )
    except Exception as e:
        log.warning("router: list_open_threads_for_user failed: %s", e)
        return RouteDecision(
            action="new", thread_ts=None, confidence=0.0,
            reason=f"db error: {e}",
        )
    if not rows:
        return RouteDecision(
            action="new", thread_ts=None, confidence=0.0,
            reason="no recent open threads",
        )
    # Drop candidate threads whose most-recent activity is within the
    # ROUTER_RECENT_ACTIVITY_WINDOW. See the constant's comment for
    # why. A thread that's actively in flight (or just
    # finished) is not what a user means by "I want to continue the prior
    # task" — that's reserved for cold-gap recall.
    now_ts = now if now is not None else int(time.time())
    recent_cutoff = now_ts - ROUTER_RECENT_ACTIVITY_WINDOW_SECS
    eligible_rows: list[dict] = []
    skipped_recent: list[str] = []
    for r in rows:
        last_seen = r.get("last_seen_at") or 0
        if last_seen >= recent_cutoff:
            skipped_recent.append(str(r.get("thread_ts")))
            continue
        eligible_rows.append(r)
    if not eligible_rows:
        return RouteDecision(
            action="new", thread_ts=None, confidence=0.0,
            reason=(
                "all candidate threads have recent activity "
                f"(within {ROUTER_RECENT_ACTIVITY_WINDOW_SECS}s); "
                f"skipped={','.join(skipped_recent[:5])}"
            ),
        )
    candidates: list[dict] = []
    for r in eligible_rows:
        ts = r.get("thread_ts")
        ch = r.get("channel_id") or channel
        recent = _fetch_thread_messages_for_router(client, ch, ts)
        candidates.append({
            "thread_ts": ts,
            "channel_id": ch,
            "last_topic_summary": r.get("last_topic_summary"),
            "recent_messages": recent,
        })
    # Source-channel member count drives the shared-room threshold
    # (mpim/private_channel with >2 humans → 0.92 instead of 0.75).
    # list_channel_members returns the cached set from channel_membership;
    # 0 when the cache is cold (the router treats that as "unknown" via
    # source_num_members=None and is conservatively strict).
    num_members: int | None = None
    if channel_type in ("mpim", "private_channel", "group"):
        try:
            members = store.list_channel_members(channel)
        except Exception as e:
            log.warning("router: list_channel_members failed for %s: %s", channel, e)
            members = set()
        if members:
            num_members = len(members)
    decision = route_topic(
        text, candidates,
        source_channel_id=channel,
        source_channel_type=channel_type,
        source_num_members=num_members,
        new_author=_slack_author_name(client, user_id),
        requester=requester,
        store=store,
    )
    log.info(
        "router: action=%s thread_ts=%s confidence=%.2f reason=%s",
        decision.action, decision.thread_ts, decision.confidence, decision.reason,
    )
    return decision


def _placeholder_text_for_empty_run(result) -> str:
    """Compose the placeholder text for a run that returned no final reply.

    Returns:
      - "" when real tool work happened (``result.tool_calls`` non-empty).
        Caller MUST treat empty-string as "suppress; let the continuation
        deliver the answer" — posting the placeholder here would leave
        crossed-wires noise once the real reply lands.
      - "(Claude run failed: <ExceptionClass>: <first-line> — see
        workspace logs.)" when ``result.error`` is set and zero tools
        fired. Surfacing the exception inline saves Avery from digging
        through workspace logs to find the real failure.
      - "(Claude returned no final text — check workspace logs.)" when
        the run finished with no error, no tools, no text. Rare; usually
        means the model hit a refusal or aborted at session init.

    See bugs/bg-task-suppress-empty-placeholder.md for the failure mode
    this gates (primary-DM thread where a
    placeholder + a real completion crossed in the same thread).
    """
    if result.tool_calls:
        return ""
    if result.error:
        lines = (result.error or "").splitlines() or [result.error or ""]
        return f"(Claude run failed: {lines[0][:500]} — see workspace logs.)"
    return "(Claude returned no final text — check workspace logs.)"


def _placeholder_response_ts(posted) -> str | None:
    """Extract the message ts from whatever ``say()`` returned, tolerating
    bolt SlackResponse, dict, or None. Returns None when the post fails."""
    if posted is None:
        return None
    # bolt's SlackResponse acts like a dict via ``.get``.
    getter = getattr(posted, "get", None)
    if callable(getter):
        ts = getter("ts")
        if ts:
            return str(ts)
        message = getter("message")
        if isinstance(message, dict):
            ts = message.get("ts")
            if ts:
                return str(ts)
    return None


def _post_placeholder_and_record(
    send, store_obj, *, channel: str, thread_ts: str, text: str,
) -> None:
    """Post an empty/error placeholder and persist its ts so a later
    continuation in the same thread can edit it in-place via chat.update
    instead of posting a second message.
    """
    posted = send(text=text, thread_ts=thread_ts)
    posted_ts = _placeholder_response_ts(posted)
    if not posted_ts:
        # Either the sender returned nothing useful or the post failed.
        # Skip recording — a later post just goes out as a new message.
        return
    try:
        store_obj.record_empty_placeholder(
            channel=channel, thread_ts=thread_ts,
            message_ts=posted_ts, now=int(time.time()),
        )
    except Exception:
        log.exception(
            "failed to record empty placeholder ts=%s thread=%s — "
            "continuation will postMessage normally",
            posted_ts, thread_ts,
        )


_HTML_ANCHOR_RE = re.compile(
    r'<a\s+href="([^"]+)"[^>]*>([^<]*)</a>', re.IGNORECASE,
)


def _html_anchors_to_slack_mrkdwn(text: str) -> str:
    """Convert any `<a href="URL">label</a>` to Slack's `<URL|label>`.

    The bot's shared_prompts say to use mrkdwn for Slack output, but the
    model still emits HTML anchors sometimes — especially after a draft
    revision where the email-hyperlink rule fires too broadly. Sanitize
    at the post path so Slack actually renders the link. Idempotent;
    safe to run on text that has no anchors.

    Regression: the bot posted
    "<a href=\"https://...\">Shared folder (SharePoint)</a>"
    in a Slack DM. Slack rendered it as literal text and the link wasn't
    tappable.
    """
    if not text or "<a " not in text.lower():
        return text
    return _HTML_ANCHOR_RE.sub(
        lambda m: f"<{m.group(1)}|{m.group(2) or m.group(1)}>", text,
    )


class _SlackReplier:
    """The sender for one Slack turn: a channel plus the human it is
    attributable to (D2/S2).

    Call-compatible with Bolt's ``say(text=…, thread_ts=…)`` so the helpers
    that took a ``say`` keep working — but it goes through
    ``slack_transmit.post``, which means (a) the G4 gate can count it,
    (b) ``env_guard`` applies, and (c) every byte carries a host-resolved
    ``armed_by``. Bolt's ``say`` had none of those: it lives in the installed
    ``slack_bolt`` package, outside this repo and outside the promotion
    gate's file walk, which is how Neo's MAIN reply path came to be the one
    send in the system that nothing was counting.

    ``armed_by`` is the turn's requester, resolved by the host from the Slack
    user id (a plain Slack reply is a gated transmit, same as web — Avery).
    ``task_number`` is attached later, once the task exists.

    Never raises into the worker thread: a refusal or a Slack error is logged
    and returns None, exactly like the pollers' old ``_say_factory`` did.
    """

    __slots__ = ("channel", "armed_by", "task_number")

    def __init__(self, channel: str, *, armed_by: str | None = None,
                 task_number: int | None = None):
        self.channel = channel
        self.armed_by = armed_by
        self.task_number = task_number

    def __call__(self, text: str = "", thread_ts: str | None = None,
                 *, blocks: list | None = None, **_kw):
        if not self.channel:
            return None
        try:
            return slack_transmit.post(
                channel=self.channel, text=text, thread_ts=thread_ts,
                armed_by=self.armed_by, task_number=self.task_number,
                blocks=blocks,
            )
        except TransmitRefused as e:
            log.error(
                "slack reply REFUSED (no host-armed identity) channel=%s "
                "thread=%s task=%s: %s",
                self.channel, thread_ts, self.task_number, e,
            )
        except Exception as e:  # noqa: BLE001 — a failed post never kills a turn
            log.warning(
                "slack reply failed channel=%s thread=%s: %s",
                self.channel, thread_ts, e,
            )
        return None


def _post_chunked(send, thread_ts: str, text: str, char_limit: int = 3500):
    """Post text in <=char_limit chunks to dodge Slack's 40k limit and keep readable."""
    if not text:
        return
    # Sanitize HTML anchors → Slack mrkdwn so links actually render.
    text = _html_anchors_to_slack_mrkdwn(text)
    if len(text) <= char_limit:
        send(text=text, thread_ts=thread_ts)
        return
    pos = 0
    while pos < len(text):
        chunk = text[pos : pos + char_limit]
        # Try to break on the last newline within the chunk for readability.
        if pos + char_limit < len(text):
            nl = chunk.rfind("\n")
            if nl > char_limit // 2:
                chunk = chunk[:nl]
        send(text=chunk, thread_ts=thread_ts)
        pos += len(chunk)


def _resolve_requester_email(slack_user_id: str) -> str | None:
    """The canonical email behind a Slack user id, or None (fail closed).

    One answer per turn, used for two things that must never disagree: who
    OWNS the task (the identity layer's rule — humans own what they initiate;
    with no owner passed, a task could be stamped to the wrong person) and who ARMS the turn's outbound
    posts (D2/S2). None means "we could not identify this human" — storage
    keeps its pre-existing default and the transmit door logs an unarmed send;
    neither invents an owner.
    """
    if not slack_user_id:
        return None
    try:
        from neo.core import identity as _identity

        return _identity.resolve_identity(slack_user_id=slack_user_id, store=store)
    except Exception as e:  # noqa: BLE001 — attribution never blocks the turn
        log.warning("identity resolve failed for slack uid=%s: %s", slack_user_id, e)
        return None


def _connect_slack_channel(
    store_obj, thread_ts: str, channel: str, *, added_by: str | None = None,
) -> bool:
    """Register this Slack thread as a connected channel of its task (D2/S1).

    ``thread_channels`` is how the multi-channel bus learns where a thread can
    be answered: ``connected_channels`` merges those rows and
    ``mirror_to_channels`` / ``open_status`` fan out to them. The web composer
    writes a Slack row when it auto-connects (routes/tasks.py
    auto_connect_default_channels) and Teams writes its own on first contact —
    the Slack transport never did. Its address was therefore RECONSTRUCTED
    downstream by two heuristics (a legacy ``slack_task_thread_ts`` column, and
    "a bare Slack-shaped thread_ts plus a C/G/D channel id"), which is why a
    channel-mention task once silently stopped mirroring.

    Idempotent (upsert keyed on thread+kind), and never raises: a missing row
    costs a mirror, a raised exception would cost the turn.
    """
    if not (thread_ts and channel):
        return False
    try:
        store_obj.connect_channel(
            thread_ts, "slack",
            {"channel": channel, "thread_ts": thread_ts},
            added_by=added_by,
        )
        return True
    except Exception as e:  # noqa: BLE001 — a mirror row never blocks a turn
        log.warning(
            "slack connect_channel failed thread=%s channel=%s: %s",
            thread_ts, channel, e,
        )
        return False


# ----- Worker --------------------------------------------------------------

def _try_claim_event(
    event: dict,
    *,
    ingest_path: str,
) -> bool:
    """Stamp this (channel, event_ts) into the shared dedup ledger so the
    other ingestion path (socket-mode ↔ dm-poll) can't double-dispatch.

    Regression: one approval reply was dispatched twice. socket-mode
    delivered it at T=0 and spawned Claude with resume=True + full thread
    history. 55s later dm-poll backfilled the same message, spawned a
    SECOND Claude run with resume=False + 185 chars of history (because
    the first run hadn't yet persisted its session mapping), which
    produced a second reply saying it had no context from the thread.

    Returns True when the claim is fresh (caller should dispatch).
    Returns False when the event was already processed by another
    ingest path; the caller logs the dedup-skip and does NOT spawn
    `_process`. INSERT OR IGNORE makes the check + claim atomic so a
    truly simultaneous arrival can't both win.
    """
    channel = event.get("channel", "") if isinstance(event, dict) else ""
    event_ts = event.get("ts", "") if isinstance(event, dict) else ""
    if not channel or not event_ts:
        # No usable key — fail open so the message still gets a chance.
        return True
    event_ts = _ledger_ts(event_ts)
    try:
        prior = store.claim_event(
            channel_id=channel, event_ts=event_ts,
            ingest_path=ingest_path, now=int(time.time()),
        )
    except Exception as e:
        # Storage hiccup — fail open. Worst case: we re-process; that's
        # a latency / wasted-tokens cost, not a correctness cost.
        log.warning(
            "dedup-ledger claim_event failed for %s/%s via %s: %s — "
            "proceeding without dedup",
            channel, event_ts, ingest_path, e,
        )
        return True
    if prior is None:
        return True
    log.info(
        "dedup-skip[%s]: already processed via %s (ts=%s, this path=%s)",
        channel, prior.get("ingest_path"), event_ts, ingest_path,
    )
    return False


def _ledger_ts(event_ts: str) -> str:
    """The dedup-ledger key for an event seen by the RECEIVING app. Neo's
    keys are unchanged; another app's are prefixed, so @neo receiving the
    twin of a message @echobot also saw (both @mentioned) is not a dupe."""
    name = _receiving_app()
    return event_ts if name == slack_apps.ECHO else f"{name}:{event_ts}"


def _reaction_dedup_key(*, item_ts: str, user: str, reaction: str) -> str:
    """Composite event-ts the dedup ledger keys on for reaction events.

    Slack's ``reaction_added`` event has its own ``event_ts`` but
    ``conversations.history`` (the poll fallback's read path) does NOT
    surface it — it only exposes which users reacted with which emoji,
    not when. To keep socket-mode AND the poll path keyed on the same
    ledger row, we synthesize a stable composite key. The triple
    ``(user, reaction, item_ts)`` is unique within a channel because
    Slack rejects duplicate emoji from the same user on the same
    message, so this is collision-free.
    """
    return f"r:{user}:{reaction}:{item_ts}"


def _claim_reaction_event(
    *,
    channel_id: str,
    item_ts: str,
    user: str,
    reaction: str,
    ingest_path: str,
) -> bool:
    """Atomically claim a reaction event in the shared dedup ledger.

    Used by both ``on_reaction_added`` (socket-mode) and
    ``_reaction_poll_scan_channel`` (poll fallback) so a reaction
    that gets delivered twice — once by each path — only triggers the
    downstream delete / full-review side-effect once. See
    reaction-added-poll-fallback for the originating failure mode.

    Returns True on a fresh claim (caller should proceed). Returns
    False when another path already processed this exact reaction;
    caller silently skips dispatch.
    """
    composite_ts = _ledger_ts(_reaction_dedup_key(
        item_ts=item_ts, user=user, reaction=reaction,
    ))
    if not channel_id or not composite_ts:
        return True
    try:
        prior = store.claim_event(
            channel_id=channel_id, event_ts=composite_ts,
            ingest_path=ingest_path, now=int(time.time()),
        )
    except Exception as e:
        log.warning(
            "reaction dedup-ledger claim failed for %s/%s via %s: %s — "
            "proceeding without dedup",
            channel_id, composite_ts, ingest_path, e,
        )
        return True
    if prior is None:
        return True
    log.info(
        "dedup-skip[%s]: reaction already processed via %s "
        "(item_ts=%s reactor=%s reaction=%s, this path=%s)",
        channel_id, prior.get("ingest_path"),
        item_ts, user, reaction, ingest_path,
    )
    return False


TYPED_YES_NOTE = (
    "Nothing has been sent yet. In Slack a typed yes does not send, because a program can "
    "type one in your name. Press the button on the draft below. If the button does nothing "
    "or shows a warning, buttons are not set up for this Slack app: open the draft in Neo "
    "and press Send there."
)


def _try_freetext_approval(
    task_number: int, slack_user_id: str, body: str, *, reply=None, pulse=None,
    thread_ts: str = "",
) -> bool:
    """"yes, send it" in a Slack thread brings up the card it means (D2/S5).

    A typed yes sends nothing here: a program that holds the person's Slack
    key can post one in their name. The host finds the one pending card the
    message approves and this shows it again with its Send button; the press,
    which Slack stamps with who made it, is what sends.

    True ⇒ the card was shown and there is no turn to run. Anything else — not
    an approval, ambiguous, unidentifiable human, Neo unreachable — is False
    and the turn proceeds exactly as before.
    """
    if not (task_number and slack_user_id and (body or "").strip()):
        return False
    try:
        from neo.core import approval_resolver as _ar

        if not _ar.looks_approvalish(body):
            return False          # cheap local filter: no round trip, no cost
    except Exception:  # noqa: BLE001
        return False
    resp = _post_internal(
        "/internal/slack/freetext-approval",
        {"task_number": task_number, "slack_user_id": slack_user_id,
         "body": body},
    )
    if not (resp and resp.get("needs_button")):
        return False
    if pulse is not None:
        try:
            pulse.stop()
        except Exception:  # noqa: BLE001
            pass
    # The turn was flipped to 'pending' at the top of the run; nothing is
    # working on it now, so leave it done — a task stuck "working" forever is
    # what every early-return in this function has to remember.
    try:
        _now = int(time.time())
        store.update_task(task_number, status="done", completed_at=_now, now=_now)
    except Exception as e:  # noqa: BLE001
        log.warning("freetext-approval: status flip failed task=%s: %s",
                    task_number, e)
    if reply is not None:
        note = TYPED_YES_NOTE
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": note}},
                  *(resp.get("blocks") or [])]
        reply(text=note, thread_ts=thread_ts or None, blocks=blocks)
    log.info("slack freetext-approval: task=%s draft=%s shown with its button",
             task_number, resp.get("draft_id"))
    return True


SLACK_UNIFIED_ENV = "NEO_SLACK_UNIFIED"


def _slack_unified_env_enabled() -> bool:
    return (env_get(SLACK_UNIFIED_ENV) or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _slack_unified_enabled() -> bool:
    """Is this box routing Slack turns through the session daemon (D2/S3)?

    The org setting ``slack_unified_enabled`` when a super admin has set it
    (True/False, data layer, no restart); otherwise the ECHO_SLACK_UNIFIED
    env var. A settings read that fails falls back to env — never wider.
    Read per turn (not at import) so the flag can be flipped and watched
    before it becomes the only path — the legacy branch below it stays whole
    until D2/S6 deletes it.
    """
    try:
        from neo.core import org_config
        v = org_config.get("slack_unified_enabled")
    except Exception:  # noqa: BLE001
        v = None
    if v is None:
        return _slack_unified_env_enabled()
    return bool(v)


PULSE_WATCH_POLL_SEC = 3.0
PULSE_WATCH_MAX_SEC = 30 * 60
_PULSE_LIVE_STATUSES = ("pending", "running")


def _stop_pulse_when_turn_ends(pulse, task_number: int) -> threading.Thread:
    """Stop ``pulse`` once the task leaves pending/running, or at the cap.

    A daemon thread, because the unified path returns as soon as the daemon
    accepts the turn. A store read that fails is not "done": it keeps
    waiting, and the cap bounds it either way.
    """
    def _watch() -> None:
        deadline = time.monotonic() + PULSE_WATCH_MAX_SEC
        try:
            while time.monotonic() < deadline:
                try:
                    status = (store.get_task(task_number) or {}).get("status")
                except Exception:  # noqa: BLE001
                    status = "pending"
                if status not in _PULSE_LIVE_STATUSES:
                    return
                time.sleep(PULSE_WATCH_POLL_SEC)
        finally:
            try:
                pulse.stop()
            except Exception:  # noqa: BLE001
                pass

    t = threading.Thread(target=_watch, daemon=True,
                         name=f"pulse-watch-{task_number}")
    t.start()
    return t


def _submit_to_session_daemon(
    task_number: int, body: str, *, pulse=None, thread_ts: str = "",
    text: str = "",
) -> bool:
    """Hand ONE Slack turn to the session worker. True ⇒ the daemon owns it.

    Everything after this point already exists and is what the web composer
    runs: ``_op_turn`` → ``try_steer`` (a follow-up mid-stream folds into the
    live turn) → ``_build_turn`` (store context + NOTES.md + guard +
    ``open_status``) → ``_deliver_neo_reply`` (cards, turn-meta, mirrors) →
    ``mirror_to_channels`` → the one Slack door.

    False on ANY doubt — flag off, daemon unreachable, submit refused — and
    the caller runs today's path unchanged. The daemon's own answer to a
    failed turn is its legacy fallback, so a True here is a real handover.
    """
    try:
        from neo.web import neo_session_client
    except Exception as e:  # noqa: BLE001 — web app absent ⇒ legacy path
        log.info("slack-unified: session client unavailable (%s)", e)
        return False
    try:
        if not neo_session_client.available():
            log.info("slack-unified: daemon not available — legacy path")
            return False
        if not neo_session_client.submit(task_number, body):
            log.warning(
                "slack-unified: daemon refused task=%s — legacy path", task_number,
            )
            return False
    except Exception as e:  # noqa: BLE001 — sessions are best-effort
        log.warning("slack-unified: submit failed task=%s (%s)", task_number, e)
        return False
    # Keep the reaction pulse cycling while the daemon works — it is the
    # Slack twin of the web app's cycling status emoji, and stopping it at
    # dispatch (as this path did until recently) left a Slack turn looking
    # dead for minutes. Nothing downstream stops it, so a watcher does: it
    # ends the pulse once the turn leaves 'pending' (delivery flips it), or
    # after a hard cap so a lost turn can never cycle forever.
    if pulse is not None:
        _stop_pulse_when_turn_ends(pulse, task_number)
    # The topic router matches a NEW top-level DM against each thread's last
    # topic; the legacy path stamps this after the run, so the unified path
    # has to stamp it too or routing quietly degrades on migrated boxes.
    if thread_ts:
        try:
            store.set_last_topic_summary(thread_ts, (text or body)[:300])
        except Exception as e:  # noqa: BLE001
            log.warning("failed to stamp last_topic_summary on %s: %s", thread_ts, e)
    log.info("slack-unified: task=%s dispatched to session worker", task_number)
    return True


def _maybe_slack_mid_turn_respond(
    task_number: int, body: str, *, reply, thread_ts: str,
    sync: bool = False, requester: str | None = None,
) -> bool:
    """The always-free mid-turn responder for SLACK (t3710 item 3): when this
    task's session turn is still streaming, answer the message in a few
    seconds from a cheap, tool-less model call (``neo.web.mid_turn_responder``,
    the same logic the web composer uses). True when it was started.

    Called on the unified path just BEFORE ``_submit_to_session_daemon``,
    which is unchanged: the running turn still receives the message (folded
    in by ``try_steer``, or, for "stop ..." text, interrupting the turn via
    the daemon's ``_REDIRECT_RE``). That interrupt is the Slack STOP path:
    ``stop_task_run`` lives in the web routes and this process does not own
    the session's processes, so ``do_stop`` here only logs. A model-judged
    stop therefore posts nothing and leaves the halt to the daemon, rather
    than claiming a stop it cannot perform.

    Never raises and never delays the submit (own daemon thread)."""
    try:
        from neo.web import mid_turn_responder as mtr
        from neo.web import neo_session_client as esc

        if not mtr.enabled():
            return False
        if not esc.available() or esc.status(task_number) != "streaming":
            return False  # nothing running (or unknown): stay quiet
        task = {"task_number": int(task_number), "thread_ts": thread_ts}
        ws = (WORKSPACE_BASE / f"thread-{thread_ts.replace('.', '_')}"
              if thread_ts else None)

        def _status() -> dict:
            return mtr.gather_status(store, task, session_state="streaming",
                                     worker_ages=None, workspace=ws)

        def _post(text: str) -> None:
            # Web thread first (no status change: the turn is still running),
            # then the Slack thread through the one sanctioned door.
            try:
                store.append_vulcan_message(task_number=int(task_number),
                                            author="echo", source="slack",
                                            body=text, now=int(time.time()))
            except Exception:  # noqa: BLE001
                log.info("mid-turn responder: web mirror failed task=%s",
                         task_number, exc_info=True)
            reply(text=text, thread_ts=thread_ts or None)

        def _stop() -> None:
            log.info("mid-turn responder (slack): stop left to the session "
                     "daemon's interrupt task=%s", task_number)

        def _run() -> None:
            mtr.respond(store, task, body, status=_status, post=_post, do_stop=_stop,
                        requester=requester)

        if sync:
            _run()
        else:
            threading.Thread(target=_run, daemon=True,
                             name=f"slack-mid-turn-{task_number}").start()
        return True
    except Exception as e:  # noqa: BLE001 — never touches the submit
        log.info("slack mid-turn responder not started task=%s (%s)",
                 task_number, e)
        return False


def _process(event: dict, client) -> None:
    """Run inside a worker thread per inbound DM.

    D2/S2: no ``say``. Every ingestion path (socket-mode, dm-poll,
    app-mention-poll, the message shortcuts) used to hand in its OWN sender —
    Bolt's injected ``say`` or a hand-rolled ``_say_factory`` around
    Slack's raw post API — so there were four senders, none of them countable
    by the G4 gate and none of them carrying an identity. The turn builds one
    ``_SlackReplier`` instead, armed with the human whose message caused it.
    """
    user_id = event.get("user", "")
    channel = event.get("channel", "")
    msg_ts = event.get("ts", "")
    # Slack reuses the parent ts as thread_ts only when there are replies.
    # For a brand-new DM we anchor the conversation on the first ts.
    parent_thread_ts = event.get("thread_ts")
    thread_ts = parent_thread_ts or msg_ts
    # Pull text from primary field PLUS shared-message attachments and
    # blocks — Slack delivers shared threads / quoted messages with empty
    # top-level text and the real content in blocks/attachments.
    raw = _extract_text_from_event(event)
    text = _strip_mentions(raw)

    # WHICH BOT WAS ADDRESSED. Recorded before anything can post:
    # every reply, card, edit and reaper post for this conversation reads it
    # back in slack_api, so @neo's conversation is answered by @neo. A no-op
    # on an echo-only box.
    _slack_app = _receiving_app(client)
    slack_apps.bind(channel, thread_ts, _slack_app)

    # IDENTITY FIRST (D2/S2). The Slack sender resolves to a canonical email
    # (owner ids → primary user; everyone else via the cached users_info
    # profile email + the alias map). It is resolved HERE, before anything can
    # post, because it is what arms every byte this turn puts on the wire —
    # and it is reused for task ownership below, so the human who owns the
    # task and the human who armed the reply are the same answer, not two.
    # Fail-closed: an unresolvable sender (bot, external account with no
    # profile email) yields None, which the soak-mode door logs.
    _requester_email = _resolve_requester_email(user_id)
    reply = _SlackReplier(channel, armed_by=_requester_email)

    # Who wrote THIS message, for the "Latest message from <who>:" scaffold the
    # prompt ends with. Resolved once per turn (cached per uid after that); the
    # marker used to hardcode "Avery" no matter who had actually typed.
    from neo.core.thread_context import marker_name as _marker_name  # local import
    _sender_name = _marker_name(_slack_author_name(client, user_id))

    # Pull any attached image files into the workspace so Claude can see them
    # via Read tool (which natively handles images). Previously
    # bot.py ignored event["files"], so Avery's photo uploads got "(empty
    # message)" replies even when there was clear visual content.
    workspace = WORKSPACE_BASE / f"thread-{thread_ts.replace('.', '_')}"
    image_paths = _download_slack_image_files(
        event, workspace, bot_token=getattr(client, "token", None),
    )

    log.info(
        "incoming user=%s channel=%s thread=%s text=%r images=%d",
        user_id, channel, thread_ts, text[:120], len(image_paths),
    )

    # Share-flow: a typed 1/2/3 under a share prompt is told to press a button
    # (on_share_pick does the work).
    # The fresh-share-intent path is now Claude-driven: Claude emits a
    # [TOOL_CALL: share_thread {...}] marker which the post-Claude
    # registry dispatch below parses + executes (see claude_tools.py).
    # Keeping only the numbered-reply consumer here because it's pure
    # state lookup (no NLP needed).
    try:
        from neo.channels.share_handler import consume_share_decision_reply  # type: ignore
        if consume_share_decision_reply(event, client, store):
            log.info("share-flow: consumed decision reply in thread=%s", thread_ts)
            return
    except Exception:
        log.exception("share-flow numbered-reply dispatch failed; continuing")

    if not text and not image_paths:
        # Diagnostic: log keys present so future "empty" cases are debuggable.
        keys = list(event.keys())
        # Don't post the placeholder in SHARED channels.
        # When Avery @-mentions Neo in #onboarding (or any shared channel)
        # without body text — typically a fat-finger or @-completion that
        # auto-sent — the placeholder reply lands as noise in front of the
        # team. The empty-mention is almost always something Avery deleted
        # immediately; the placeholder then orphans on the deleted parent.
        # In DMs the placeholder stays — there's no audience and it IS a
        # useful nudge.
        channel_type = event.get("channel_type")
        if channel_type and channel_type != "im":
            log.info(
                "incoming empty after extract in shared channel=%s "
                "(type=%s); silently ignoring instead of posting placeholder; "
                "event keys=%s",
                event.get("channel", ""), channel_type, keys,
            )
            return
        log.info("incoming empty after extract; event keys=%s", keys)
        reply(text="(empty message — send some text and I'll work on it)", thread_ts=thread_ts)
        return

    if image_paths:
        # Tell Claude exactly where the images are so it Read-tools them.
        # Without this directive the model sometimes treats the paths as
        # mere mentions and never opens them.
        attach_lines = "\n".join(f"  - {p}" for p in image_paths)
        # _sender_name is the REAL sender (owner -> "Avery", teammate -> their
        # display name), resolved once at the top of the turn, so the scaffold
        # + the mirrored web bubble don't misattribute a teammate's attachment
        # to Avery.
        prefix = (
            f"{_sender_name} attached {len(image_paths)} image file"
            f"{'s' if len(image_paths) != 1 else ''} to this message. "
            f"Use the Read tool on each path below to see the visual content "
            f"(Read handles PNG/JPG natively — they'll come back as image input):\n"
            f"{attach_lines}\n\n"
        )
        text = prefix + (text or "(no message body — see attached images)")

    # Snapshot the message AS AVERY SENT IT, before the recall/prior-history
    # augmentation below prepends "Prior thread history… Latest message from
    # Avery:" scaffolding to `text` (that augmented form is for Claude's prompt
    # only). The web mirror + task title must use this clean version, else the
    # /app thread shows a giant misattributed prompt dump instead of the ask.
    # Humanize raw <@U…> ids → @DisplayName: the web thread otherwise renders
    # unreadable "Hi @U…".
    try:
        from neo.channels.slack.slack_api import humanize_mentions
        mirror_text = humanize_mentions(text)
    except Exception:  # noqa: BLE001
        mirror_text = text

    # Follow-up override (task-recall-summary-in-new-thread).
    # If this is a reply inside a thread that already had a recall-summary
    # posted, Avery may be asking us to (a) load the full old-thread history
    # ("full review") or (b) route the answer back to the old thread
    # ("respond in old thread"). Both branches consult the persisted
    # pending_recall_summaries row so the override survives a Slack channel
    # restarts.
    pending_summary = None
    if parent_thread_ts and text:
        try:
            pending_summary = store.get_pending_recall_summary(channel, thread_ts)
        except Exception as e:
            log.warning("recall_summary: pending lookup failed: %s", e)
            pending_summary = None
    if pending_summary:
        armed = "[FULL_REVIEW_ARMED]" in (pending_summary.get("summary_text") or "")
        if armed or is_full_review_trigger(text):
            old_channel_id = pending_summary["old_channel_id"]
            old_thread_ts = pending_summary["old_thread_ts"]
            log.info(
                "recall_summary: full-review trigger on thread=%s; "
                "loading full history from %s/%s",
                thread_ts, old_channel_id, old_thread_ts,
            )
            full_history = build_full_review_context(
                client,
                old_channel_id=old_channel_id,
                old_thread_ts=old_thread_ts,
                author_namer=_slack_author_name,
            )
            if full_history:
                text = (
                    full_history
                    + f"\n\n---\nLatest message from {_sender_name}:\n"
                    + text
                )
            mark_summary_full_review_loaded(
                client,
                channel=channel,
                summary_message_ts=pending_summary["summary_message_ts"],
                original_text=pending_summary.get("summary_text") or "",
            )
            try:
                store.clear_pending_recall_summary(channel, thread_ts)
            except Exception as e:
                log.warning("recall_summary: clear_pending_recall_summary failed: %s", e)
        elif is_respond_in_old_thread_override(text):
            old_channel_id = pending_summary["old_channel_id"]
            old_thread_ts = pending_summary["old_thread_ts"]
            log.info(
                "recall_summary: respond-in-old override on thread=%s; "
                "routing answer back to %s/%s",
                thread_ts, old_channel_id, old_thread_ts,
            )
            old_link = _slack_permalink(client, old_channel_id, old_thread_ts)
            new_thread_label = (
                f"<{old_link}|old thread>" if old_link else "the old thread"
            )
            try:
                reply(
                    text=f"→ continuing in {new_thread_label}",
                    thread_ts=thread_ts,
                )
            except Exception as e:
                log.warning("recall_summary: failed to post override notice: %s", e)
            try:
                store.revert_task_thread_pointer(
                    from_thread_ts=thread_ts,
                    to_thread_ts=old_thread_ts,
                    now=int(time.time()),
                )
            except Exception as e:
                log.warning("recall_summary: revert_task_thread_pointer failed: %s", e)
            try:
                store.clear_pending_recall_summary(channel, thread_ts)
            except Exception as e:
                log.warning("recall_summary: clear_pending_recall_summary failed: %s", e)
            # Route the actual Claude run into the old thread by
            # remapping thread_ts/channel for the rest of this turn.
            thread_ts = old_thread_ts
            channel = old_channel_id

    # Topic router: only fires for brand-new top-level DMs (Avery hasn't
    # explicitly replied in a thread). If the new DM semantically
    # continues an open thread, post a recap of the old thread INTO the
    # new thread and stay there — Avery's spec is to load context without
    # forcing him to scroll up through 50-200+ messages of history.
    # See topic_router.py for thresholds and recall_summary.py for the
    # post-match behaviour.
    if not parent_thread_ts and text and not image_paths:
        decision = _route_incoming_dm(
            client, user_id=user_id, channel=channel,
            channel_type=event.get("channel_type") if isinstance(event, dict) else None,
            text=text, new_thread_ts=msg_ts,
            requester=_requester_email,
        )
        if decision.action == "existing" and decision.thread_ts:
            # Stay in the new thread: post the recap + back-link, load
            # the summary as context. Skip the redirect entirely.
            try:
                recall_result = recall_summary_post(
                    client, store,
                    source_channel=channel,
                    new_thread_ts=msg_ts,
                    old_thread_ts=decision.thread_ts,
                    old_channel_id=channel,
                    now=int(time.time()),
                    author_namer=_slack_author_name,
                    requester=_requester_email,
                )
            except Exception as e:
                log.warning("recall_summary_post failed: %s; falling through", e)
                recall_result = None
            if recall_result and recall_result.summary:
                text = (
                    "Context from the prior thread (Haiku summary, "
                    "linked above):\n"
                    f"{recall_result.summary}\n\n"
                    f"---\nLatest message from {_sender_name}:\n" + text
                )
            # Move the matched task row's thread_ts pointer to the new
            # thread so future router matches against this task land
            # here. The old thread_ts is preserved in
            # thread_recall_history (recorded inside recall_summary_post).
            try:
                store.move_task_thread_pointer(
                    old_thread_ts=decision.thread_ts,
                    new_thread_ts=msg_ts,
                    now=int(time.time()),
                )
            except Exception as e:
                log.warning("move_task_thread_pointer failed: %s", e)
            # thread_ts intentionally stays at msg_ts — the new thread.
        elif decision.action == "ask" and decision.candidates:
            options = "\n".join(
                f"• `{c.get('thread_ts')}` — "
                f"{(c.get('last_topic_summary') or '(no summary yet)').strip()[:120]}"
                for c in decision.candidates
            )
            reply(
                text=(
                    f"_Not sure which thread this continues "
                    f"(confidence {decision.confidence:.2f}). "
                    f"Reply in the right one, or say 'new' to start fresh._\n"
                    f"{options}"
                ),
                thread_ts=msg_ts,
            )
            return

    pulse = _StatusPulse(client, channel, msg_ts)
    pulse.start()

    # `workspace` was already computed above (before _download_slack_image_files)
    #
    # Atomic session selection (dm-poll-dedup-with-socket-mode): if a
    # parallel dispatch for this same thread is mid-flight, the
    # original save_session call hadn't fired yet so get_session would
    # return None and the second run would mint a SECOND UUID
    # (resume=False, no history). get_or_create_session does the
    # select-or-insert in one atomic statement so both spawns converge
    # on the same UUID and the second gets resume=True naturally.
    candidate_uuid = str(uuid.uuid4())
    session_uuid, was_created = store.get_or_create_session(
        thread_ts,
        channel_id=channel, user_id=user_id,
        now=int(time.time()),
        default_session_uuid=candidate_uuid,
        thread_kind="echo_dm",
    )
    resume = not was_created

    # The LEGACY stateless context is built lazily, below, only if this turn
    # takes the legacy path (D2/S3). It costs a conversations.replies round
    # trip and a summary, and the unified path needs neither: the session
    # daemon builds context from the STORE, untruncated and author-accurate.
    _latest_raw = text

    # Register a task row so the boot-time reaper can recover this run
    # if the Slack channel is restarted mid-flight. The reaper reads
    # tasks.result_jsonl_path (stamped by run_claude), replays the JSONL,
    # and posts the final summary to (slack_channel, thread_ts).
    now_ts = int(time.time())
    # IDENTITY LAYER: humans own what they initiate. Same
    # resolution that armed this turn's replier at the top of _process — one
    # call, one answer (see _resolve_requester_email).
    _owner_email = _requester_email
    task_number, _was_created = store.get_or_create_task(
        thread_ts=thread_ts,
        session_uuid=session_uuid,
        conversation_id=channel,           # Slack DM channel doubles as conv id
        # Key the task by the Slack THREAD, not the individual message. Using
        # msg_ts minted a brand-new task for every inbound turn — so a reply in
        # an existing thread fragmented into a separate task and never appended
        # to the one the web app was showing (the "latest Slack reply doesn't
        # show" + duplicate-tasks bug). thread_ts groups all turns of a thread
        # into one task; separate top-level DM messages still get their own
        # thread_ts, so genuinely new conversations still mint new tasks.
        local_task_id=thread_ts,
        user_message=mirror_text[:500],
        now=now_ts,
        task_kind="dm_claude",
        owner_email=_owner_email,
    )
    try:
        store.set_task_reaper_fields(task_number, slack_channel=channel)
    except Exception as e:
        log.warning("failed to stamp slack_channel on task %d: %s", task_number, e)

    # Everything this turn posts from here on is attributable to the task too.
    reply.task_number = task_number
    # The router may have moved thread_ts; bind the final thread + the task.
    slack_apps.bind(channel, thread_ts, _slack_app, task_number=task_number)

    # D2/S1 — SLACK REGISTERS ITS ADDRESS. Every other surface records where it
    # can be replied to (`thread_channels`); Slack never did, so
    # connected_channels had to GUESS a Slack-origin task's address from
    # `slack_task_thread_ts` or from a bare `\d{10}\.\d{6}` thread_ts plus a
    # known channel (routes/tasks.py). Write the real row instead — same shape
    # the web composer's auto-connect writes — so Slack is a first-class
    # connected channel and those heuristics become deletable.
    _connect_slack_channel(store, thread_ts, channel, added_by=_owner_email)

    # BORN-SHARED: a GROUP Slack thread that engages Neo
    # is multi-user by nature — everyone speaking in it becomes a participant
    # of the task (incrementally, as they speak; never the whole channel).
    # DMs stay private. Email resolution is the workspace profile's email.
    try:
        if channel and channel[0] in ("C", "G"):
            from neo.channels.slack import slack_api as _sapi
            _email = _sapi.user_email(user_id)
            if _email:
                if store.share_task(task_number, _email, shared_by="echo", via="slack-thread"):
                    log.info("task-share: task=%s + %s (slack group thread)", task_number, _email)
    except Exception as e:  # noqa: BLE001 — sharing never blocks the turn
        log.warning("slack born-shared failed task=%s err=%s", task_number, e)

    # Flip the task to 'pending' (working) at run START — same as the web path —
    # so a Slack-triggered run shows "working" on EVERY surface (web/list/etc.),
    # not just Slack. Without this, a follow-up on a 'done' task stayed 'done'
    # throughout the run and the web view never showed it was working. The
    # 'done' write after the run flips it back. (Unified cross-surface status.)
    try:
        store.update_task(task_number, status="pending", now=now_ts)
    except Exception as e:
        log.warning("failed to mark task %d pending: %s", task_number, e)

    # Mirror the inbound Slack turn into the task's web thread so the
    # /app chat shows the same conversation. The Slack path otherwise only
    # writes to Slack + the session transcript, leaving the web view empty
    # for Slack-originated tasks (the "Where's reply?" bug).
    # source="slack" lets the UI label provenance. Guarded — a mirror write
    # must never break the actual Slack turn.
    try:
        # Attribute to the REAL sender: the owner still stores as "avery", but a
        # teammate (e.g. Finley) stores under their own name so the web thread
        # shows who actually spoke instead of misattributing everyone to Avery.
        # No user id (or a failed lookup) is NOT the owner: a "avery" author
        # is read by turn_requester as the primary user.
        from neo.core.workspace_guard import safe_channel_author
        _author = safe_channel_author("", user_id)
        try:
            from neo.channels.slack.slack_api import resolve_display_author
            if user_id:
                _author = resolve_display_author(user_id)
        except Exception:  # noqa: BLE001
            _author = safe_channel_author("", user_id)
        # SCOPE: a display name is not an identity, so turn_requester
        # read every non-owner Slack sender as "unverified:<name>" and the turn
        # ran as nobody. The sender's verified account email IS one: the turn
        # runs as that person (their role, connections, vault, tasks).
        if _requester_email and user_id:
            _author = _requester_email
        store.append_vulcan_message(
            task_number=task_number, author=_author, source="slack",
            body=mirror_text, now=now_ts,
        )
    except Exception as e:
        log.warning("vulcan mirror (user msg) failed task=%d: %s", task_number, e)

    # D2/S5 — a typed approval of exactly one pending card needs no turn: the
    # card comes back with its Send button, and the press sends it.
    if _try_freetext_approval(
        task_number, user_id, mirror_text, reply=reply, pulse=pulse,
        thread_ts=thread_ts,
    ):
        record_bot_turn(channel, thread_ts)
        return

    # ------------------------------------------------------------------
    # D2/S3 — THE UNIFIED PATH. Hand the turn to the session daemon, which
    # is the same code the web composer runs: store-backed context (no 40-
    # message / 1500-char truncation, real author names), NOTES.md, the
    # pinned per-task model, warm sessions so a follow-up mid-stream STEERS
    # the live turn instead of racing it, the attachment backstop, cards,
    # and delivery through mirror_to_channels — which edits the "🔄 On it"
    # placeholder in this very thread into the answer.
    #
    # Behind ECHO_SLACK_UNIFIED (default OFF) with the legacy path intact
    # below: a wedged daemon must cost Slack nothing, and the flag is what
    # lets prod soak the new path on one box before it becomes the only one.
    # Same shape the composer already uses (routes/tasks.py).
    # ------------------------------------------------------------------
    # The BRAIN gets identity, not just names: the mirror
    # above is humanized for people, but a "@Vic Victim" prompt made the
    # brain address Slack cards to a display name. "@Vic Victim (U0VIC)"
    # keeps both readability and the exact uid the user gave.
    try:
        from neo.channels.slack.slack_api import identify_mentions
        brain_text = identify_mentions(text)
    except Exception:  # noqa: BLE001 — raw text still carries <@U…>
        brain_text = text
    _unified = _slack_unified_enabled()
    if _unified:
        # ALWAYS-FREE RESPONDER on Slack (t3710 item 3): a message landing
        # while this thread's session turn is still streaming gets a quick,
        # honest answer on its own thread. It reads brain_text, so mentions
        # keep their identity as they do for the turn. The submit is unchanged.
        _maybe_slack_mid_turn_respond(task_number, brain_text, reply=reply,
                                      thread_ts=thread_ts,
                                      requester=_requester_email)
    if _unified and _submit_to_session_daemon(
        task_number, brain_text, pulse=pulse, thread_ts=thread_ts, text=text,
    ):
        return

    # LEGACY PATH from here down. Build the stateless Slack prompt now (the
    # unified path above returned without paying for it) — prior turns from
    # the Slack API, a rolling summary, and the work-state ledger in ONE
    # build (it used to build, then rebuild once the task number was known).
    from neo.core.thread_context import build_thread_context, rolling_summary  # local import
    _prior_msgs = _fetch_thread_messages(client, channel, thread_ts, exclude_ts=msg_ts)
    _ctx_summary = rolling_summary(store, f"slack:{thread_ts}", _prior_msgs,
                                   requester=_requester_email)
    _ws = None
    try:
        from neo.core import work_state
        _ws = work_state.build_state_block(store, task_number) or None
    except Exception as e:  # noqa: BLE001 — the un-augmented prompt still works
        log.warning("work_state inject (slack) failed task=%s: %s", task_number, e)
    text = build_thread_context(
        _prior_msgs, _latest_raw, surface="slack",
        older_summary=_ctx_summary, work_state=_ws,
        latest_author=_sender_name,
    )
    log.info(
        "spawning claude STATELESS session=fresh workspace=%s ctx_msgs=%d",
        workspace, len(_prior_msgs),
    )

    # Append the claude_tools tool section to the system prompt at spawn
    # time so newly-registered tools become callable without redeploying
    # shared_prompts.py. The section is empty when no tools are
    # registered, so prompt tokens stay flat in that case.
    #
    # forwarded_from: stamped on the event by the Send-to-Neo
    # message shortcut after it resolves the other-party display name
    # for 1:1 DMs. build_slack_prompt pins that name into the prompt so
    # Claude addresses the sender by name in its reply instead of
    # echoing "you said X" to Avery.
    tool_section = render_tool_section()
    forwarded_from = event.get("forwarded_from") if isinstance(event, dict) else None
    # Resolve the skill-user for this bot: the Slack bridge is the primary
    # user's assistant, so skills compose for the org's primary user
    # (org_config). None = no primary configured -> org-wide skills only.
    # SCOPE: the skills composed into this turn are the REQUESTER'S
    # own, never the primary user's. Someone we could not identify gets the
    # org-wide skills only (None), not the owner's personal rules.
    skill_user = (skills_loader.skill_user_for(_requester_email)
                  if _requester_email else None) or None
    base_prompt = build_slack_prompt(user=skill_user, forwarded_from=forwarded_from)
    appended_prompt = base_prompt + ("\n" + tool_section if tool_section else "")

    # MULTI-MESSAGE TURNS on Slack: plain text blocks
    # post into the thread the moment they stream — "got it, checking…" →
    # tools run → the findings — instead of one blob at the end. Card/meta/
    # tool-call blocks are held for the full pipeline (stream_drain policy).
    # OWNER ONLY: non-owner requesters go through the sensitivity gate,
    # which screens the FINISHED reply — streaming beats would bypass it.
    _beats_posted: list[int] = []
    _requester_for_beats = event.get("user", "") if isinstance(event, dict) else ""

    def _post_beat(beat: str) -> None:
        _post_chunked(reply, thread_ts, beat)
        _beats_posted.append(1)
        try:
            store.append_vulcan_message(
                task_number=task_number, author="echo", source="slack",
                body=beat, now=int(time.time()),
            )
        except Exception:  # noqa: BLE001 — mirror is additive
            pass

    _on_partial = (
        _post_beat
        if (not SENSITIVITY_GATE_ENABLED or _is_data_owner(_requester_for_beats))
        else None
    )

    try:
        result = run_claude(
            prompt=text,
            workspace=workspace,
            session_uuid=None,   # STATELESS — unified context injected above
            resume=False,        # (mirrors the web path); no --resume bloat
            claude_bin=CLAUDE_BIN,
            timeout_sec=CLAUDE_TIMEOUT,
            on_partial=_on_partial,
            extra_flags=["--append-system-prompt", appended_prompt],
            store=store,
            thread_ts=thread_ts,
            task_number=task_number,
        )
        if result.was_refreshed:
            log.info("thread %s session refreshed (claude.json bumped)", thread_ts)
    except Exception:
        log.exception("run_claude crashed")
        pulse.stop()
        _safe_react(client, channel, msg_ts, "warning", add=True)
        reply(
            text=f":warning: Claude runner crashed:\n```\n{traceback.format_exc()[-1500:]}\n```",
            thread_ts=thread_ts,
        )
        return

    # Persist session id (even on first run) and bump counters.
    store.save_session(
        thread_ts=thread_ts,
        session_uuid=result.session_id or session_uuid,
        channel_id=channel,
        user_id=user_id,
        now=int(time.time()),
        thread_kind="echo_dm",
    )

    pulse.stop()

    if result.error:
        _safe_react(client, channel, msg_ts, "warning", add=True)
        # Mark errored so the reaper doesn't pick this up next boot.
        store.update_task(
            task_number, status="error",
            completed_at=int(time.time()), now=int(time.time()),
        )
        placeholder_text = _placeholder_text_for_empty_run(result)
        if not placeholder_text:
            # tool_calls > 0: real work happened. For voice tasks a
            # continuation produces the actual reply, so suppression is
            # right (bg-task-suppress-empty-placeholder).
            # For Slack DM threads no continuation ever fires — the
            # user is left staring at silence. Post a real "I hit my
            # budget at N tool calls, say `continue` to resume" so the
            # human can unblock with one nudge.
            tc_count = len(result.tool_calls)
            log.info(
                "run errored after %d tool_calls on thread=%s — "
                "posting error nudge for Slack DM context",
                tc_count, thread_ts,
            )
            # Surface a short version of the actual error so it's not
                # misleadingly labelled "tool-call budget" — that was the
                # message until recently and Avery caught it claiming a
                # budget hit on what was really an SDK 'Claude Code
                # returned an error result: success' fault. Keep the
                # 'reply `continue`' affordance since for genuine SDK
                # transient failures + budget hits BOTH, a continuation
                # is the right unstick path.
            err_short = (result.error or "").splitlines() or [""]
            err_short = err_short[0][:140]
            nudge = (
                f"_Hit an error mid-turn after {tc_count} tool calls "
                f"(`{err_short}`). Real work happened and partial "
                f"progress is saved, but I couldn't finish in one shot. "
                f"Reply `continue` and I'll pick up where I left off, or "
                f"split the rest of the work into smaller asks (e.g. "
                f"`do the next 5 only`)._"
            )
            _post_placeholder_and_record(
                reply, store, channel=channel,
                thread_ts=thread_ts, text=nudge,
            )
            return
        if result.raw_lines:
            tail = "\n".join(result.raw_lines[-5:])[-1500:]
            placeholder_text += f"\n```\n{tail}\n```"
        _post_placeholder_and_record(
            reply, store, channel=channel,
            thread_ts=thread_ts, text=placeholder_text,
        )
        return

    # Successful run — mark task done so the reaper skips it next boot.
    store.update_task(
        task_number, status="done",
        completed_at=int(time.time()), now=int(time.time()),
    )

    # Refresh this thread's topic summary so the topic_router has a
    # current one-line description to match the next incoming DM against.
    # Cheap heuristic: take the user message (it's literally the topic
    # the thread is now about). Anything fancier would need an extra
    # Claude call per turn for no real benefit.
    try:
        store.set_last_topic_summary(thread_ts, text[:300])
    except Exception as e:
        log.warning("failed to stamp last_topic_summary on %s: %s", thread_ts, e)

    _safe_react(client, channel, msg_ts, "white_check_mark", add=True)

    if not result.final_text.strip():
        # bg-task-suppress-empty-placeholder: when tool calls
        # fired but the model didn't emit a final text block (mid-tool-loop
        # token exhaustion / cascade-flush hand-off), posting the
        # "no final text" placeholder is noise — the continuation that
        # lands later carries the real reply. Only surface the placeholder
        # when the run did genuinely nothing (zero tool calls).
        placeholder_text = _placeholder_text_for_empty_run(result)
        if not placeholder_text:
            log.info(
                "empty final_text with %d tool_calls — suppressing placeholder; "
                "continuation expected on thread=%s",
                len(result.tool_calls), thread_ts,
            )
            return
        _post_placeholder_and_record(
            reply, store, channel=channel, thread_ts=thread_ts,
            text=placeholder_text,
        )
        return

    # Tool-call dispatch (replaces the legacy [SHARE_INTENT: ...] marker
    # scan, arch-3). Claude emits a structured `[TOOL_CALL: name {args}]`
    # marker for any Neo-specific intent — share_thread today,
    # snooze/summarize/archive in the future. parse_tool_calls strips
    # every recognized marker from the reply (Avery doesn't see them) and
    # returns the parsed pairs. Unknown / malformed markers are LEFT in
    # the reply so regressions are visible rather than silent.
    reply_to_post, tool_pairs = parse_tool_calls(result.final_text)
    # Pull any [DRAFT_CARD: {...}] markers Neo emitted when it created a
    # draft, so /app renders an inline, approvable draft card instead of just
    # prose — and strip them from the text that gets posted/spoken.
    reply_to_post, draft_cards = parse_draft_cards(reply_to_post)

    # Strip the [TOOLS:]/[SUMMARY:]/[TITLE:] trailer the brain appends, and apply
    # it to the task (tools_used, summary, ai_title). The WEB path already does
    # this (routes/tasks.py); the Slack path did NOT — so the raw trailer leaked
    # into the posted Slack message AND the task card never got its title. Mirror
    # the web behavior here so Slack turns get clean text + correct card names.
    try:
        import sys as _sys
        from pathlib import Path as _Path
        _root = str(_Path(__file__).resolve().parents[3])
        if _root not in _sys.path:
            _sys.path.append(_root)  # last, never first
        from neo.web import turn_meta as _turn_meta
        reply_to_post, _tm_tools, _tm_summary, _tm_title = _turn_meta.extract(reply_to_post)
        store.apply_turn_meta(task_number, tools=_tm_tools, summary=_tm_summary)
        if _tm_title:
            try:
                _mc = len(store.list_vulcan_messages(task_number))
            except Exception:
                _mc = 1
            store.set_ai_title(task_number, _tm_title, msg_count=_mc)
    except Exception as e:  # noqa: BLE001 — never let meta parsing break a turn
        log.warning("turn_meta apply (slack) failed task=%d: %s", task_number, e)

    # Mirror Neo's reply into the web thread (pairs with the inbound
    # mirror above) so /app shows the answer, not just the question. Use the
    # cleaned, user-visible reply (tool-call + draft-card markers stripped).
    if reply_to_post or not _beats_posted:
        # With beats already streamed out, an empty remainder must not
        # mirror the raw trailer as a junk bubble.
        try:
            store.append_vulcan_message(
                task_number=task_number, author="echo", source="slack",
                body=reply_to_post or result.final_text, now=int(time.time()),
            )
        except Exception as e:
            log.warning("vulcan mirror (echo reply) failed task=%d: %s", task_number, e)

    # Append one approvable draft card per draft Neo created. The card
    # renders from draft_meta_json; the Send button hits
    # /api/tasks/{n}/drafts/{draft_id}/send (Avery approves — Neo never sends).
    from neo.core import card_state as _cs
    for _draft in draft_cards:
        try:
            _kept = _cs.again(store, task_number, _draft)
            if _kept is None:
                continue
            _draft, _whose = _kept
            if (_draft.get("type") or "email").lower() in ("email", "email_reply"):
                from neo.domain import email_html as _eh  # rich body pin
                _eh.stamp(_draft)
            store.append_vulcan_message(
                task_number=task_number, author="echo", source="slack",
                kind="draft", draft_id=str(_draft.get("draft_id") or ""),
                **({"audience": _whose} if _whose else {}),
                draft_meta_json=json.dumps(_draft), now=int(time.time()),
            )
        except Exception as e:
            log.warning("vulcan draft-card mirror failed task=%d: %s", task_number, e)

    if tool_pairs:
        log.info(
            "tool-call dispatch: %d call(s) — %s",
            len(tool_pairs),
            ", ".join(spec.name for spec, _ in tool_pairs),
        )

    # --- Sensitivity gate (multi-user) -------------------------------------
    # Allowlist is open, but Neo runs on the data owner's connections. For a
    # NON-owner requester, screen the drafted reply before it hits the channel.
    # block -> refuse; ask_owner -> hold + notify owner; share -> redact PII.
    requester_id = event.get("user", "") if isinstance(event, dict) else ""
    if SENSITIVITY_GATE_ENABLED and not _is_data_owner(requester_id):
        # Shared verdict→action decision (gate.evaluate); Slack performs the
        # delivery. Byte-identical to the inline logic this replaced: block →
        # refuse, ask_owner → hold+notify, share → redact. Fails safe to hold.
        from neo.core.gate import evaluate as _gate_evaluate
        _req_text = _extract_text_from_event(event) if isinstance(event, dict) else ""
        _outcome = _gate_evaluate(
            request_text=_req_text, reply=reply_to_post,
            requester_is_owner=False,
            requester_is_member=_is_org_member(client, requester_id),
            enabled=True,
            requester=_requester_email, store=store,
        )
        if _outcome.action == "block":
            log.info("sensitivity: BLOCK user=%s %s/%s", requester_id, channel, thread_ts)
            _post_chunked(reply, thread_ts, "I can't share that here.")
            record_bot_turn(channel, thread_ts)
            return
        if _outcome.action == "hold":
            log.info("sensitivity: HOLD user=%s %s/%s", requester_id, channel, thread_ts)
            _gate_hold_and_notify_owner(
                client, reply, channel=channel, thread_ts=thread_ts,
                requester_id=requester_id, request_text=_req_text,
                held_reply=reply_to_post, armed_by=_requester_email,
            )
            record_bot_turn(channel, thread_ts)
            return
        reply_to_post = _outcome.reply

    if reply_to_post or not _beats_posted:
        _post_chunked(reply, thread_ts, reply_to_post)

    if tool_pairs:
        dispatch_tool_calls(tool_pairs, event=event, client=client, store=store)

    # Stamp this turn for the multi-user reply heuristic's attention
    # window (R5). In-process only; restart resets to "no recent turn".
    record_bot_turn(channel, thread_ts)

    # Light footer: how many tool calls were made, for transparency. Uses the
    # shared ground-truth builder so every surface reports usage identically.
    _footer = tool_call_footer(result.tool_calls)
    if _footer:
        reply(text=f"_{_footer}_", thread_ts=thread_ts)



# ----- Solo-channel detection ----------------------------------------------
#
# A private channel whose only members
# are the bot + one human is functionally a DM — there is no side-talk to
# stay out of, so the silent_mode classifier just makes the bot feel deaf:
# no mention is needed in a channel with one person. When a
# channel is solo we skip the classifier and respond unconditionally, same
# as an im. The moment a second human joins, membership changes and the
# classifier kicks back in (cache invalidated by member_joined_channel).

_SOLO_CHANNEL_CACHE: dict[str, tuple[float, bool]] = {}
_SOLO_CHANNEL_TTL_SEC = 300.0


def _is_solo_channel(channel_id: str, client) -> bool:
    """True when the channel has ≤2 members (the bot + at most one human)."""
    now = time.time()
    hit = _SOLO_CHANNEL_CACHE.get(channel_id)
    if hit and now - hit[0] < _SOLO_CHANNEL_TTL_SEC:
        return hit[1]
    try:
        # limit=3: we only need to know whether there are >2 members.
        resp = client.conversations_members(channel=channel_id, limit=3)
        members = resp.get("members")
        # Strict shape check: anything other than a non-empty list of ≤2
        # members (bot + at most one human) is NOT solo. An empty list
        # can't happen for a channel we received an event from (we must
        # be a member) — treat it as malformed and fail safe.
        solo = isinstance(members, list) and 0 < len(members) <= 2
    except Exception as e:
        # Fail toward existing behavior (classifier applies).
        log.warning("solo-channel check failed for %s: %s", channel_id, e)
        solo = False
    _SOLO_CHANNEL_CACHE[channel_id] = (now, solo)
    return solo


_PEER_MEMBER_CACHE: dict[tuple[str, str], tuple[float, bool]] = {}


def _name_address_is_mine(channel_id: str, client, text: str) -> bool:
    """With two bots in one room, "Neo, can you…" must get ONE answer.

    Echo-only box: always True (unchanged). Otherwise False when the text
    @mentions the OTHER bot (it was addressed by mention), and — when the
    other bot is also a member of this channel — True only for the app that
    owns unbound outbound (``slack_outbound_app``). Membership read failures
    count as "not a member" so a lone bot never goes deaf."""
    me = _receiving_app(client)
    other = slack_apps.other_app(me)
    if not other:
        return True
    other_uid = slack_apps.bot_user_id(other)
    if not other_uid:
        return True
    if f"<@{other_uid}>" in (text or ""):
        return False
    now = time.time()
    key = (channel_id, other_uid)
    hit = _PEER_MEMBER_CACHE.get(key)
    if hit and now - hit[0] < _SOLO_CHANNEL_TTL_SEC:
        both = hit[1]
    else:
        try:
            resp = client.conversations_members(channel=channel_id, limit=200)
            both = other_uid in (resp.get("members") or [])
        except Exception as e:  # noqa: BLE001
            log.info("peer-bot membership check failed for %s: %s", channel_id, e)
            both = False
        _PEER_MEMBER_CACHE[key] = (now, both)
    return (not both) or me == slack_apps.outbound_app()


def _invalidate_solo_channel(channel_id: str | None) -> None:
    if channel_id:
        _SOLO_CHANNEL_CACHE.pop(channel_id, None)


# ----- Slack handlers ------------------------------------------------------

@app.event("message")
def on_message(event, client, ack):
    """All inbound messages funnel through here. We filter to DMs and
    non-bot messages, then dispatch to a worker thread so the event loop
    isn't blocked while Claude runs (Claude runs can take minutes)."""
    _stamp_event_received()
    # First: detect + consume heartbeat probes posted by us. These come
    # back as message events with subtype=bot_message + our bot_id. The
    # active-probe watchdog (_start_heartbeat_prober) posts a marker like
    # ":heartbeat: hb-<uuid>" every N min when the channel is quiet, then
    # waits for the marker to echo back through socket-mode. If the echo
    # arrives within the timeout window, this branch acknowledges it.
    # If it doesn't arrive, the prober declares the socket dead. Must run
    # BEFORE the bot_id filter below — those bot self-posts are what we
    # rely on to ground-truth socket liveness.
    if _heartbeat_consume_if_marker(event):
        return
    # Ignore bot's own messages / edits / deletes / channel-join, etc.
    # BUT allow `thread_broadcast` subtype — these are real user messages
    # that just have the "Also send to channel" checkbox checked when
    # replying in a thread. Avery was missing those replies.
    subtype = event.get("subtype")
    # Allow:
    #   - normal user messages (no subtype)
    #   - thread_broadcast (user clicked "Also send to channel" when replying)
    #   - file_share (PDFs / images attached to a message — _download_slack_image_files
    #     and the new PDF path both expect to fire on these).
    if subtype and subtype not in ("thread_broadcast", "file_share"):
        return
    if event.get("bot_id"):
        return
    # Both bots are SELF: a message authored by either bot user is
    # never a human's, bot_id or not. Echo-only boxes have one id here.
    if event.get("user") and slack_apps.multi() and \
            event.get("user") in slack_apps.self_user_ids():
        return
    # Accept 1:1 DMs, multi-person DMs (mpim), and private channels
    # (the share-flow creates private channels with Avery + collaborators
    # + bot — those channels need bot replies). Public channels still
    # stay @-mention-only via on_mention.
    # Added 'group' (legacy Slack name for private channels)
    # and 'private_channel' (the share-flow target) — without this the
    # bot silently dropped every message in #project-bot etc.
    chtype = event.get("channel_type")
    if chtype not in ("im", "mpim", "group", "private_channel"):
        return  # public channels stay @-mention-only via on_mention

    user_id = event.get("user", "")
    # ACL rule:
    #   - DMs (im): Avery only — same as before
    #   - Private channels: allow ANY member of that channel (the
    #     share-flow ACL is the channel membership itself; if you're
    #     in the room you can talk to the bot). Cheap: trust Slack's
    #     membership rather than a parallel allowlist.
    if chtype == "im":
        if not _is_allowed(user_id, client, event):
            log.warning("denying user=%s (%s)", user_id,
                        _INBOUND_HEALTH.get("last_denied_reason", "not allowed"))
            _access.maybe_notice(client, event.get("channel", ""), user_id,
                                 _INBOUND_HEALTH.get("last_denied_reason", ""))
            return
    # mpim / private_channel: room membership decides who can SEE the bot,
    # not who it acts for. Whoever engages it must pass the same ACL as a DM
    # (checked again below, after the @mention gate, so side talk stays silent).

    # Group channels (mpim / private channel): engage ONLY on an explicit
    # @mention of the bot. No @here, no untagged side-talk,
    # no "someone else was tagged". This is stricter than the old
    # silent_mode classifier, which was joining side talk it was not tagged in
    # and @here broadcasts. Solo channels (bot + one human) and 1:1 DMs stay
    # unconditional — they're functionally direct lines to Neo.
    channel_type = event.get("channel_type")
    if channel_type != "im" and not _is_solo_channel(event.get("channel", ""), client):
        _bot_uid = _bot_user_id()
        _gtext = _extract_text_from_event(event) or ""
        # Opening (or closing) by NAME -- "Neo, can you...", "hey neo" -- is
        # as explicit as the @-mention (the assistant's configured name +
        # legacy aliases, org data). Merely naming it in passing is not.
        if f"<@{_bot_uid}>" not in _gtext and not (
            addressed_by_name(_gtext)
            and _name_address_is_mine(event.get("channel", ""), client, _gtext)
        ):
            log.info(
                "group-channel[%s]: no @mention or name address — skipping",
                (event.get("channel", "") or "?")[:8],
            )
            return

    if chtype != "im" and not _is_allowed(user_id, client, event):
        log.warning("denying user=%s in %s room (%s)", user_id, chtype,
                    _INBOUND_HEALTH.get("last_denied_reason", "not allowed"))
        return

    # Dedup ledger: skip if dm-poll already processed this (channel, ts).
    # Closes the 55s race that produced the 23:53:30 duplicate dispatch
    # in the primary DM.
    if not _try_claim_event(event, ingest_path="socket_mode"):
        return

    _INBOUND_HEALTH["handled"] += 1
    _INBOUND_HEALTH["last_handled_at"] = time.time()
    threading.Thread(target=_process, args=(event, client), daemon=True).start()


# ----- Slack shortcut handlers (message + global) --------------------------
#
# Slack desktop hides bots from the "Forward message" menu,
# so the mobile-friendly "share thread to Neo" gesture doesn't
# carry over. The fix is a message_action shortcut registered in the
# manifest — the same UI entry-point shows on desktop, web, and mobile.
#
# ACL: shortcut menu entries are workspace-wide visible. We can't hide
# them per-user, so the only thing preventing a coworker from yanking a
# thread into Avery's Neo pipeline is the user_id check below.

from neo.channels.message_shortcut import (  # noqa: E402
    GLOBAL_SHORTCUT_CALLBACK_ID,
    MESSAGE_SHORTCUT_CALLBACK_ID,
    ASK_MODAL_CALLBACK_ID,
    handle_ask_neo_shortcut,
    handle_ask_neo_submission,
    handle_send_to_neo_shortcut,
    handle_delete_neo_post,
    DELETE_SHORTCUT_CALLBACK_ID,
    DELETE_REACTIONS,
)


def _shortcut_dm_channel(client, payload: dict) -> str | None:
    """Where a shortcut's turn lands. Neo: None (the configured primary DM,
    unchanged). @neo: the tapper's DM with @neo — the primary DM id belongs to
    @echobot, and a DM channel id is per bot."""
    if _receiving_app(client) == slack_apps.ECHO:
        return None
    uid = ((payload or {}).get("user") or {}).get("id") or ""
    if not uid:
        return None
    try:
        return (client.conversations_open(users=[uid]).get("channel") or {}).get("id")
    except Exception as e:  # noqa: BLE001
        log.warning("shortcut: opening the neo DM failed: %s", e)
        return None


@app.shortcut(MESSAGE_SHORTCUT_CALLBACK_ID)
def on_send_to_neo_shortcut(ack, shortcut, client):
    """Forward a Slack message + its thread into Avery's Neo DM.

    Slack requires ack() within 3 seconds — call it BEFORE any heavy
    work, then dispatch the thread fetch / DM post / Claude pipeline
    in a worker so a slow conversations.replies call doesn't trigger
    Slack to retry the shortcut (which would double-dispatch).
    """
    ack()
    _stamp_event_received()
    payload = shortcut or {}

    def _worker():
        try:
            handle_send_to_neo_shortcut(
                payload, client, dispatch=_process_if_allowed,
                dm_channel=_shortcut_dm_channel(client, payload),
            )
        except Exception:
            log.exception("send_to_neo worker crashed")

    threading.Thread(target=_worker, daemon=True).start()


@app.shortcut(GLOBAL_SHORTCUT_CALLBACK_ID)
def on_ask_neo_shortcut(ack, shortcut, client):
    """Open the Ask Neo modal (Cmd+/ → "Ask Neo")."""
    ack()
    _stamp_event_received()
    payload = shortcut or {}
    # views.open uses the trigger_id which is only valid for ~3s, so
    # call it inline — don't punt to a worker thread.
    try:
        handle_ask_neo_shortcut(payload, client)
    except Exception:
        log.exception("ask_neo open-modal crashed")


@app.view(ASK_MODAL_CALLBACK_ID)
def on_ask_neo_submission(ack, body, client):
    """Dispatch the modal's text input as a fresh DM-equivalent task."""
    ack()
    _stamp_event_received()
    payload = body or {}

    def _worker():
        try:
            handle_ask_neo_submission(
                payload, client, dispatch=_process_if_allowed,
                dm_channel=_shortcut_dm_channel(client, payload),
            )
        except Exception:
            log.exception("ask_neo submission worker crashed")

    threading.Thread(target=_worker, daemon=True).start()


@app.action("echo_card_open")
def on_card_open_link(ack):
    """A URL button still delivers a block_action; ack it so Slack stops
    showing the spinner. There is nothing to do — the browser has it."""
    ack()


@app.action("echo_card_send")
def on_card_send(ack, body, client):
    """A human tapped Send (or Approve & ship) on a card in Slack (D2/S4).

    Slack requires ack() inside 3 seconds and a real send can take much
    longer, so the dispatch runs on a worker thread.

    THE TAP IS NOT THE AUTHORITY. This handler forwards the Slack user id —
    which Slack stamped on the interaction and delivered over the app's own
    authenticated socket — to the LOOPBACK route on the web app, which resolves it
    to a human identity itself and arms ``_send_task_draft`` with that. This
    process never names the sender, never reaches a provider credential, and
    never decides that an approval happened: it carries a tap.
    """
    ack()
    _stamp_event_received()
    payload = body or {}

    def _worker():
        try:
            _dispatch_card_action(payload, client)
        except Exception:
            log.exception("card-send worker crashed")

    threading.Thread(target=_worker, daemon=True).start()


def _dispatch_card_action(payload: dict, client) -> None:
    """Resolve the tapped card, ask the web app to dispatch it, report back."""
    from neo.domain.app_plugins.slack import cards as slack_cards

    action = next(iter(payload.get("actions") or []), {}) or {}
    parsed = slack_cards.parse_action_value(action.get("value") or "")
    message = payload.get("message") or {}
    container = payload.get("container") or {}
    channel = ((payload.get("channel") or {}).get("id")
               or container.get("channel_id") or "")
    ts = message.get("ts") or container.get("message_ts") or ""
    thread_ts = message.get("thread_ts") or ts
    user_id = (payload.get("user") or {}).get("id") or ""
    if not parsed:
        log.warning("card-send: unrecognised action value %r", action.get("value"))
        return
    if not user_id:
        log.warning("card-send: no user on the interaction payload")
        return
    if not _is_allowed(user_id, client):
        log.warning("card-send: %s is not let in here", user_id)
        return

    resp = _post_internal(
        "/internal/slack/card-action",
        {
            "task_number": parsed["task_number"],
            "draft_id": parsed["draft_id"],
            # Which text the card showed; the service sends no other one.
            "shown": parsed.get("shown") or "",
            "slack_user_id": user_id,
        },
    )
    ok = bool(resp and resp.get("ok"))
    if ok:
        who = resp.get("approved_by") or "you"
        note = f":white_check_mark: Sent — approved by {who}"
    elif resp is None:
        note = (":warning: I couldn't reach Neo to send that. The card is "
                "still live in the app — try again in a moment.")
    elif resp.get("error") == "unknown_user":
        note = (":no_entry: I couldn't verify who you are from Slack, so I "
                "didn't send it. Approve it in the app instead.")
    else:
        note = (":warning: That didn't send: "
                f"{resp.get('detail') or resp.get('error') or 'unknown error'}")
    log.info("card-send: task=%s draft=%s user=%s ok=%s",
             parsed["task_number"], parsed["draft_id"], user_id, ok)

    # On success the button goes away: a live Send on something already sent
    # is how a double-send happens. On failure it stays, and the thread says
    # why — a card that silently does nothing is worse than a refusal.
    if ok and channel and ts:
        settled = slack_cards.settled_blocks(original=message, note=note)
        if slack_api.update_message(
            channel, ts, settled["text"], blocks=settled["blocks"],
            **_app_kw(client),
        ):
            return
    if channel:
        _SlackReplier(channel, armed_by=_resolve_requester_email(user_id),
                      task_number=parsed["task_number"])(
            text=note, thread_ts=thread_ts or None,
        )


def _app_kw(client) -> dict:
    """``{"app": name}`` for slack_api when a tap arrived on a non-echo app
    (the card is that bot's message); ``{}`` on echo, so the echo call is
    exactly what it always was."""
    name = _receiving_app(client)
    return {} if name == slack_apps.ECHO else {"app": name}


def _post_internal(path: str, payload: dict, timeout: float = 120.0):
    """POST to the web app's loopback-only internal API. Returns the decoded JSON
    body (even for a 4xx — the route answers with a reason), or None when the
    call could not be made at all."""
    import json as _json
    import urllib.error
    import urllib.request

    from neo.core import internal_auth as _ia

    port = os.environ.get("VULCAN_PORT", "8443")
    url = f"http://127.0.0.1:{port}{path}"
    data = _json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    # Loopback is not an identity (turns and app sandboxes reach it too):
    # the route checks this signature, keyed on the service secret.
    sig = _ia.sign(path, data)
    if sig:
        headers[_ia.HEADER] = sig
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return _json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            return _json.loads(e.read().decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": f"http_{e.code}"}
    except Exception as e:  # noqa: BLE001 — unreachable is not a refusal
        log.warning("internal POST %s failed: %s", path, e)
        return None


@app.action("echo_share_approve")
def on_share_approve(ack, body, client):
    """The owner approved a share request (D2/S5)."""
    ack()
    _stamp_event_received()
    _spawn(lambda: _resolve_share_approval(body or {}, client, approve=True))


@app.action("echo_share_deny")
def on_share_deny(ack, body, client):
    """The owner denied a share request (D2/S5)."""
    ack()
    _stamp_event_received()
    _spawn(lambda: _resolve_share_approval(body or {}, client, approve=False))


@app.action(re.compile(r"^neo_share_pick_[123]$"))
def on_share_pick(ack, body, client):
    """The person chose how to share the thread."""
    ack()
    _stamp_event_received()
    _spawn(lambda: _answer_share_pick(body or {}, client))


def _answer_share_pick(payload: dict, client) -> None:
    from neo.channels import share_handler

    action = next(iter(payload.get("actions") or []), {}) or {}
    message = payload.get("message") or {}
    container = payload.get("container") or {}
    user_id = (payload.get("user") or {}).get("id") or ""
    channel = ((payload.get("channel") or {}).get("id")
               or container.get("channel_id") or "")
    ts = message.get("ts") or container.get("message_ts") or ""
    why = share_handler.answer_share_press(
        client, store, channel=channel, prompt_ts=ts, user_id=user_id,
        decision=str(action.get("value") or ""), edited=bool(message.get("edited")))
    if why:
        _SlackReplier(channel, armed_by=_resolve_requester_email(user_id))(
            text=why, thread_ts=message.get("thread_ts") or ts or None)
        return
    from neo.domain.app_plugins.slack import cards as slack_cards
    label = (action.get("text") or {}).get("text") or "answered"
    settled = slack_cards.settled_blocks(
        original=message, note=f":white_check_mark: {label}, chosen by <@{user_id}>")
    slack_api.update_message(channel, ts, settled["text"],
                             blocks=settled["blocks"], **_app_kw(client))


@app.action("neo_send_yes")
def on_send_yes(ack, body):
    """The person allowed the one send a guard asked about."""
    ack()
    _stamp_event_received()
    _spawn(lambda: _answer_send_question(body or {}, approve=True))


@app.action("neo_send_no")
def on_send_no(ack, body):
    ack()
    _stamp_event_received()
    _spawn(lambda: _answer_send_question(body or {}, approve=False))


def _answer_send_question(payload: dict, *, approve: bool) -> None:
    """Pass a press on to the web service, which holds the open question and
    decides whether it counts (neo/core/send_questions.py). Who pressed, and on
    which message, is what Slack stamped on the interaction."""
    action = next(iter(payload.get("actions") or []), {}) or {}
    message = payload.get("message") or {}
    container = payload.get("container") or {}
    user_id = (payload.get("user") or {}).get("id") or ""
    channel = ((payload.get("channel") or {}).get("id")
               or container.get("channel_id") or "")
    ts = message.get("ts") or container.get("message_ts") or ""
    resp = _post_internal("/internal/slack/send-answer", {
        "question": str(action.get("value") or ""), "approve": approve,
        "slack_user_id": user_id, "channel": channel, "ts": ts,
        "edited": bool(message.get("edited")),
    }, timeout=20)
    if resp and resp.get("ok"):
        return                      # the asking guard writes the outcome
    why = (resp or {}).get("detail") or "Neo could not be reached."
    log.warning("send answer from %s did not count: %s", user_id, why)
    _SlackReplier(channel, armed_by=_resolve_requester_email(user_id))(
        text=f"That press did not count. {why}", thread_ts=ts or None)


def _spawn(fn) -> None:
    """Run a tap's work off the 3-second ack budget."""
    def _run():
        try:
            fn()
        except Exception:
            log.exception("interaction worker crashed")

    threading.Thread(target=_run, daemon=True).start()


def _resolve_share_approval(payload: dict, client, *, approve: bool) -> None:
    """Resolve a parked share request and continue (or drop) the flow.

    The share veto used to be a ✅ on a DM polled by a blocked worker thread:
    whoever could react in that DM was the approver, and silence denied. Now
    the request is a row and the decision is a tap — checked HERE against the
    owner, so a teammate who can see the card still cannot approve their own
    share request.
    """
    import json as _json

    from neo.channels import share_handler

    action = next(iter(payload.get("actions") or []), {}) or {}
    request_id = str(action.get("value") or "").strip()
    user_id = (payload.get("user") or {}).get("id") or ""
    message = payload.get("message") or {}
    container = payload.get("container") or {}
    channel = ((payload.get("channel") or {}).get("id")
               or container.get("channel_id") or "")
    ts = message.get("ts") or container.get("message_ts") or ""
    if not (request_id and user_id):
        log.warning("share-approval: incomplete interaction payload")
        return
    if not _is_allowed(user_id, client):
        log.warning("share-approval: %s is not let in here", user_id)
        return

    row = None
    try:
        row = store.get_pending_approval(request_id)
    except Exception:
        log.exception("share-approval: row lookup failed req=%s", request_id)
    if not row or (row.get("surface") or "") != "slack_share":
        log.warning("share-approval: no pending share request req=%s", request_id)
        return
    # WHO MAY DECIDE: the owner on the row, and nobody else. A card is visible
    # to whoever is in the conversation; authority is not.
    if user_id != (row.get("owner_id") or share_handler._primary_user_id()):
        log.warning("share-approval: %s is not the owner on req=%s",
                    user_id, request_id)
        _SlackReplier(channel, armed_by=_resolve_requester_email(user_id))(
            text="Only the thread owner can approve a share request.",
        )
        return
    if (row.get("status") or "") != "pending":
        log.info("share-approval: req=%s already %s", request_id, row.get("status"))
        return

    approver = _resolve_requester_email(user_id) or user_id
    try:
        if not store.resolve_pending_approval(
            request_id, "approved" if approve else "denied", approver,
            int(time.time()),
        ):
            log.info("share-approval: req=%s was already resolved", request_id)
            return
    except Exception:
        log.exception("share-approval: resolve failed req=%s", request_id)
        return

    try:
        ctx = _json.loads(row.get("post_ctx_json") or "{}")
    except (ValueError, TypeError):
        ctx = {}
    if approve and ctx:
        try:
            share_handler.continue_share_after_approval(client, store, ctx)
        except Exception:
            log.exception("share-approval: continuation failed req=%s", request_id)
    elif not approve and ctx.get("source_channel"):
        _SlackReplier(ctx["source_channel"],
                      armed_by=approver if "@" in approver else None)(
            text="Not sharing this one.",
            thread_ts=ctx.get("source_thread") or None,
        )
    try:
        store.mark_approval_posted(request_id)
    except Exception:
        log.exception("share-approval: mark_posted failed req=%s", request_id)

    note = (f":white_check_mark: Approved by {approver}" if approve
            else f":no_entry: Denied by {approver}")
    if channel and ts:
        from neo.domain.app_plugins.slack import cards as slack_cards

        settled = slack_cards.settled_blocks(original=message, note=note)
        slack_api.update_message(channel, ts, settled["text"],
                                 blocks=settled["blocks"], **_app_kw(client))
    log.info("share-approval: req=%s %s by %s", request_id,
             "approved" if approve else "denied", approver)


@app.shortcut(DELETE_SHORTCUT_CALLBACK_ID)
def on_delete_neo_post_shortcut(ack, shortcut, client):
    """⋯ More-actions menu entry for deleting a Neo-authored post.

    Lets Avery remove unwanted bot output (test pollution, stale drafts,
    duplicate notifications) without admin-deleting from the workspace.
    The handler verifies the message was authored by Neo before
    calling chat.delete.
    """
    ack()
    _stamp_event_received()
    payload = shortcut or {}
    user = (payload.get("user") or {}).get("id", "")
    message = payload.get("message") or {}
    channel = payload.get("channel") or {}
    channel_id = channel.get("id", "")
    message_ts = message.get("ts", "")
    message_bot_id = message.get("bot_id") or ""
    message_user = message.get("user") or ""
    try:
        handle_delete_neo_post(
            channel_id=channel_id,
            message_ts=message_ts,
            user_id=user,
            client=client,
            message_bot_id=message_bot_id,
            message_user_id=message_user,
        )
    except Exception:
        log.exception("delete_neo_post shortcut crashed")


# Thumbs feedback (the debugging widget): a 👍/👎 reaction on a
# Neo-authored Slack message records a per-rater verdict in message_feedback,
# the same table the web thumbs write — one review feed for every surface.
_FEEDBACK_REACTIONS = {
    "+1": "up", "thumbsup": "up",
    "-1": "down", "thumbsdown": "down",
}


def _feedback_verdict(reaction: str) -> str | None:
    """'up'/'down' for a thumbs reaction name, else None. Skin-toned
    variants arrive as '+1::skin-tone-3' — match on the base name."""
    return _FEEDBACK_REACTIONS.get((reaction or "").split("::", 1)[0])


def _record_slack_feedback(
    client, *, channel_id: str, message_ts: str, reactor_id: str,
    verdict: str | None, clear_only_verdict: str | None = None,
) -> None:
    """Record (or clear) a thumbs verdict for a reaction on a Neo message.

    Deliberately NOT routed through the reaction dedup ledger: the write is
    an absolute set/clear (toggle=False), so a duplicate socket+poll
    delivery re-writes the same row harmlessly — and a ledger claim would
    turn remove-then-re-add into a lost vote.
    """
    email = _slack_email(reactor_id)
    if not email:
        return  # can't attribute the vote — don't record anonymous feedback
    try:
        known = bool(store.get_user(email)) or store.email_allowed_by_db(email)
    except Exception:  # noqa: BLE001 — a lookup failure is not a member
        known = False
    if not known:
        return
    # Fetch the rated message for its text (the reviewer's snapshot) and its
    # thread_ts (the task mapping). conversations.replies accepts a reply ts;
    # conversations.history is the top-level fallback (it only returns
    # parents — see the note in on_reaction_added).
    msg = None
    try:
        rows = client.conversations_replies(
            channel=channel_id, ts=message_ts, limit=1, inclusive=True,
        ).get("messages") or []
        msg = next((m for m in rows if m.get("ts") == message_ts), None)
    except Exception:  # noqa: BLE001 — fall through to history
        msg = None
    if msg is None:
        try:
            rows = client.conversations_history(
                channel=channel_id, latest=message_ts, inclusive=True, limit=1,
            ).get("messages") or []
            msg = next((m for m in rows if m.get("ts") == message_ts), None)
        except Exception:  # noqa: BLE001
            msg = None
    task_number = None
    snapshot = ""
    if msg is not None:
        snapshot = msg.get("text") or ""
        thread_ts = msg.get("thread_ts") or message_ts
        try:
            task = store.get_task_by_thread_ts(thread_ts)
            task_number = task.get("task_number") if task else None
        except Exception:  # noqa: BLE001 — feedback still lands, just unmapped
            task_number = None
    try:
        store.set_message_feedback(
            rater=email, verdict=verdict, now=int(time.time()),
            task_number=task_number, channel="slack",
            slack_channel=channel_id, slack_ts=message_ts,
            snapshot=snapshot, toggle=False,
            clear_only_verdict=clear_only_verdict,
        )
        log.info(
            "message feedback (slack): %s %s on %s/%s task=%s",
            email, verdict or f"clear({clear_only_verdict})",
            channel_id, message_ts, task_number,
        )
    except Exception:
        log.exception("message feedback (slack) write failed")


@app.event("reaction_added")
def on_reaction_added(event, client):
    """Trash-reaction handler. Avery reacts with :wastebasket: / :x: /
    :no_entry_sign: on a Neo post → bot deletes the post.
    Also: :mag: / :mag_right: on a recall-summary message → bot reloads
    with the full old-thread history.

    Filters strictly:
      * reaction must be in DELETE_REACTIONS or FULL_REVIEW_REACTIONS
      * reacting user must be on the allowlist (Avery) — EXCEPT for
        :wastebasket:/:x:/:no_entry_sign: in a shared (multi-user)
        channel, where any reactor may delete a bot-authored post.
        The bot-authored check in handle_delete_neo_post is the
        real safety boundary; full-review :mag: still requires Avery-
        only because it reroutes the owner's full-history flow.
        (reaction-poll-multi-user-and-older-messages)
      * the item must be a message in a channel Neo can see
      * the message must be authored by Neo itself

    Non-matching reactions silently ignored — this handler is hot
    (fires for EVERY emoji add in EVERY channel the bot is in), so it
    short-circuits as early as possible.
    """
    _stamp_event_received()
    reaction = event.get("reaction") or ""
    is_delete = reaction in DELETE_REACTIONS
    is_full_review = reaction in FULL_REVIEW_REACTIONS
    fb_verdict = _feedback_verdict(reaction)
    if not (is_delete or is_full_review or fb_verdict):
        return
    user = event.get("user") or ""
    item = event.get("item") or {}
    if item.get("type") != "message":
        return
    channel_id = item.get("channel") or ""
    message_ts = item.get("ts") or ""
    if not channel_id or not message_ts:
        return
    if fb_verdict:
        # Thumbs feedback: any known org member's vote counts (no owner
        # allowlist — it's their own verdict), but ONLY on Neo's messages:
        # a 👍 between humans in a shared channel is not product feedback.
        if (event.get("item_user") or "") == _bot_user_id():
            threading.Thread(
                target=_record_slack_feedback, kwargs=dict(
                    client=client, channel_id=channel_id,
                    message_ts=message_ts, reactor_id=user,
                    verdict=fb_verdict,
                ), daemon=True,
            ).start()
        return
    is_shared = _is_shared_reaction_channel(channel_id)
    # Drop the user-allowlist gate for DELETE_REACTIONS in shared
    # channels — see docstring. Anywhere else (DMs, or full-review
    # reactions of any kind), allowlist stays strict.
    enforce_allowlist = is_full_review or not is_shared
    if enforce_allowlist and not _is_allowed(user):
        return
    # Dedup ledger: keep for FULL_REVIEW (:mag:) because firing it
    # twice would re-arm pending-recall-summary state. Skip for DELETE
    # reactions — there's nothing to dedup: chat.delete on an already-
    # deleted message returns "message_not_found" harmlessly, so the
    # worst case of dual socket-mode + poll delivery is one wasted
    # ~50ms API call. Removing the dedup also fixes the retry trap
    # (claim leaked when the action failed → user's re-add did
    # nothing). If it fires again, delete again.
    ingest_path = event.get("_ingest_path", "socket_mode")
    if is_full_review:
        if not _claim_reaction_event(
            channel_id=channel_id, item_ts=message_ts,
            user=user, reaction=reaction,
            ingest_path=ingest_path,
        ):
            return
    if is_full_review:
        # :mag: / :mag_right: reaction on a recall summary. Mark the
        # summary message in-place so the "Full review loaded." suffix
        # makes it obvious which path the next answer will take, and
        # leave the pending_recall_summaries row in place — Avery's next
        # text reply in the new thread will pick the trigger up via the
        # get_pending_recall_summary check in _process() and re-spawn
        # the run with the full old-thread history loaded.
        try:
            pending = store.get_pending_recall_summary_by_message_ts(
                channel_id, message_ts,
            )
        except Exception as e:
            log.warning("recall_summary: reaction lookup failed: %s", e)
            pending = None
        if pending:
            try:
                mark_summary_full_review_loaded(
                    client,
                    channel=channel_id,
                    summary_message_ts=message_ts,
                    original_text=pending.get("summary_text") or "",
                )
            except Exception:
                log.exception("mark_summary_full_review_loaded failed")
            # Flag the pending row so the next reply auto-loads full
            # history even if Avery doesn't type the literal phrase.
            try:
                store.record_pending_recall_summary(
                    channel=channel_id,
                    new_thread_ts=pending["new_thread_ts"],
                    summary_message_ts=message_ts,
                    old_channel_id=pending["old_channel_id"],
                    old_thread_ts=pending["old_thread_ts"],
                    summary_text=(pending.get("summary_text") or "")
                    + "\n[FULL_REVIEW_ARMED]",
                    now=int(time.time()),
                )
            except Exception:
                log.exception("recall_summary: arm-on-reaction failed")
        return
    # Trust the reaction event's own item_user instead of
    # round-tripping conversations.history. The old code called
    # `conversations.history(latest=message_ts, inclusive=True, limit=1)`,
    # which ONLY returns top-level messages — when the reaction is on a
    # thread reply (the common case in shared channels like #onboarding),
    # Slack returns the thread parent instead of the reacted-to reply, the
    # `target.ts != message_ts` belt-and-suspenders check fires, and the
    # handler silently exits without deleting. Meanwhile the dedup ledger
    # already claimed the row, so removing + re-adding the reaction does
    # nothing on retry.
    #
    # Slack's reaction_added event always includes `item_user` — the
    # author of the message being reacted to. We use that directly.
    # handle_delete_neo_post's looks_like_bot guard (matching
    # message_user_id against the bot's user_id) is the safety boundary;
    # chat.delete itself will reject a non-bot message at the API layer
    # if somehow the item_user is spoofed.
    # No dedup for delete reactions — see comment above. Just fire
    # chat.delete; Slack handles already-deleted with a benign error.
    item_user = event.get("item_user") or ""
    # handle_delete_neo_post checks the author against @echobot's id.
    # For @neo, vouch only for @neo's OWN posts: anything else is
    # skipped here, so neither bot deletes the other's message.
    _delete_bot_id = None
    if _receiving_app() != slack_apps.ECHO:
        if not item_user or item_user != _bot_user_id():
            return
        _delete_bot_id = _bot_user_id()
    try:
        handle_delete_neo_post(
            channel_id=channel_id,
            message_ts=message_ts,
            user_id=user,
            client=client,
            message_bot_id=_delete_bot_id,
            message_user_id=item_user,
            enforce_user_allowlist=enforce_allowlist,
        )
    except Exception:
        log.exception("reaction_added delete worker crashed")


@app.event("reaction_removed")
def on_reaction_removed(event, client):
    """When a trigger reaction is REMOVED, clear its dedup ledger entry so
    the user can retry by adding it back. Without this, a removed-then-
    re-added reaction is dedup-skipped because the ledger still has the
    earlier claim.

    Requires the Slack app manifest to subscribe `reaction_removed` (along
    with `reaction_added` and `reactions:read` scope). Without the
    subscription, this handler never fires — but the release-on-failure
    path in on_reaction_added still gives users a working retry.
    """
    _stamp_event_received()
    reaction = event.get("reaction") or ""
    fb_verdict = _feedback_verdict(reaction)
    if (reaction not in DELETE_REACTIONS
            and reaction not in FULL_REVIEW_REACTIONS
            and not fb_verdict):
        return
    user = event.get("user") or ""
    item = event.get("item") or {}
    if item.get("type") != "message":
        return
    channel_id = item.get("channel") or ""
    message_ts = item.get("ts") or ""
    if not channel_id or not message_ts:
        return
    if fb_verdict:
        # Un-reacting a thumbs clears the vote — but only when the stored
        # verdict still matches this emoji (removing 👍 after a later 👎
        # replaced it must not erase the 👎). See _record_slack_feedback.
        if (event.get("item_user") or "") == _bot_user_id():
            threading.Thread(
                target=_record_slack_feedback, kwargs=dict(
                    client=client, channel_id=channel_id,
                    message_ts=message_ts, reactor_id=user,
                    verdict=None, clear_only_verdict=fb_verdict,
                ), daemon=True,
            ).start()
        return
    composite = _ledger_ts(_reaction_dedup_key(
        item_ts=message_ts, user=user, reaction=reaction,
    ))
    try:
        released = store.release_event(
            channel_id=channel_id, event_ts=composite,
        )
        if released:
            log.info(
                "reaction dedup ledger: released %s/%s after reaction_removed "
                "(user can re-add to retry)",
                channel_id, composite,
            )
    except Exception as e:
        log.warning(
            "reaction dedup ledger: release on reaction_removed failed "
            "for %s/%s: %s",
            channel_id, composite, e,
        )


@app.event("app_mention")
def on_mention(event, client):
    """Channel @mentions also work. Same path as DMs."""
    _stamp_event_received()
    _why = _untrusted_mention(event)
    if _why:
        log.info("app_mention dropped (%s)", _why)
        return
    user_id = event.get("user", "")
    if user_id in _self_user_ids():
        return  # our own bot user: never a human's ask
    if not _is_allowed(user_id):
        return
    # A channel message that mentions the bot fires BOTH `message` and
    # `app_mention`; the message handler claims the ledger but this one
    # didn't, so every channel mention double-dispatched _process (two
    # mirrored copies of one ask).
    if not _try_claim_event(event, ingest_path="socket_mode_mention"):
        return
    threading.Thread(target=_process, args=(event, client), daemon=True).start()


# ----- Channel-membership index (share-1) ----------------------------------
#
# Keep the local channel_membership / channel_member_set tables in sync
# with Slack so the share-thread / forward-thread flow can answer
# "does a channel with exactly {Avery, Harper, Bot} already exist?"
# without re-listing every channel on every message. Boot-time sync runs
# in main(); these handlers patch incremental changes.

@app.event("member_joined_channel")
def on_member_joined_channel(event, client):
    _stamp_event_received()
    channel_id = event.get("channel")
    user_id = event.get("user")
    if not channel_id or not user_id:
        return
    _invalidate_solo_channel(channel_id)
    try:
        _idx_on_member_joined(
            store, channel_id, user_id, added_by=event.get("inviter"),
        )
    except Exception:
        log.exception("channel-index: member_joined handling failed")


@app.event("member_left_channel")
def on_member_left_channel(event, client):
    _stamp_event_received()
    channel_id = event.get("channel")
    user_id = event.get("user")
    if not channel_id or not user_id:
        return
    _invalidate_solo_channel(channel_id)
    try:
        _idx_on_member_left(store, channel_id, user_id)
    except Exception:
        log.exception("channel-index: member_left handling failed")


@app.event("channel_left")
def on_channel_left_evt(event, client):
    _stamp_event_received()
    channel_id = event.get("channel")
    if not channel_id:
        return
    try:
        _idx_on_channel_left(store, channel_id)
    except Exception:
        log.exception("channel-index: channel_left handling failed")


@app.event("group_left")
def on_group_left_evt(event, client):
    """Private channels emit group_left, not channel_left."""
    _stamp_event_received()
    channel_id = event.get("channel")
    if not channel_id:
        return
    try:
        _idx_on_channel_left(store, channel_id)
    except Exception:
        log.exception("channel-index: group_left handling failed")


@app.event("channel_joined")
def on_channel_joined_evt(event, client):
    """Bot was added to a channel — refresh that channel's row by
    re-fetching its members. We re-use the boot-time refresh path for
    consistency rather than re-implementing member pagination here."""
    _stamp_event_received()
    ch = event.get("channel") or {}
    channel_id = ch.get("id") if isinstance(ch, dict) else ch
    if not channel_id:
        return
    try:
        _refresh_single_channel(client, channel_id, ch if isinstance(ch, dict) else None)
    except Exception:
        log.exception("channel-index: channel_joined handling failed")


@app.event("group_joined")
def on_group_joined_evt(event, client):
    """Private channels emit group_joined, not channel_joined."""
    _stamp_event_received()
    ch = event.get("channel") or {}
    channel_id = ch.get("id") if isinstance(ch, dict) else ch
    if not channel_id:
        return
    try:
        _refresh_single_channel(client, channel_id, ch if isinstance(ch, dict) else None)
    except Exception:
        log.exception("channel-index: group_joined handling failed")


def _refresh_single_channel(client, channel_id: str, ch_obj: dict | None) -> None:
    """Re-fetch members for one channel and re-index it. Used by the
    channel_joined / group_joined handlers."""
    from neo.channels.channel_membership import _classify_channel, _fetch_all_members, index_channel
    members = _fetch_all_members(client, channel_id, page_limit=200)
    if not members:
        return
    if ch_obj is None:
        try:
            info = client.conversations_info(channel=channel_id)
            ch_obj = info.get("channel") or {}
        except Exception:
            ch_obj = {}
    index_channel(
        store,
        channel_id,
        _classify_channel(ch_obj),
        ch_obj.get("name", ""),
        members,
    )


# ----- Reaper --------------------------------------------------------------

def _recovered_parts(final_text: str) -> tuple[str, list[dict]]:
    """A recovered answer without its markers, and the cards it carried."""
    from neo.web import turn_meta

    text, _calls = parse_tool_calls(final_text)
    text, cards = parse_draft_cards(text)
    return turn_meta.extract(text)[0].strip(), cards


def _keep_recovered_in_app(use_store, task_number: int, text: str, cards: list[dict]) -> None:
    """The full answer and its cards, in the task in the app, as always."""
    now = int(time.time())
    try:
        if text:
            use_store.append_vulcan_message(task_number=task_number, author="echo",
                                            source="slack", body=text, now=now)
        for card in cards:
            if (card.get("type") or "email").lower() in ("email", "email_reply"):
                from neo.domain import email_html
                email_html.stamp(card)
            use_store.append_vulcan_message(
                task_number=task_number, author="echo", source="slack", kind="draft",
                draft_id=str(card.get("draft_id") or ""), draft_meta_json=json.dumps(card), now=now)
    except Exception as e:  # noqa: BLE001 — the copy in the app is additive
        log.warning("reaper: app copy failed for task #%d: %s", task_number, e)


def _recovered_for_slack(use_store, task_number: int, text: str, cards: list[dict]) -> str:
    """What a recovered answer may put in its Slack thread: it passes the same
    screen a reply passes when nothing was restarted."""
    from neo.core import outbound_gate
    from neo.core.gate import evaluate
    from neo.core.workspace_guard import turn_requester

    if not text:
        text = "Done. What I prepared is in the app." if cards else "Done."
    task = dict(use_store.get_task(task_number) or {})
    who = turn_requester(use_store, task) if task else None
    if not SENSITIVITY_GATE_ENABLED or _org_people.is_super_admin_email(
            who, db=getattr(use_store, "db_path", None)):
        return text
    asked = next((m.get("body") or "" for m in reversed(use_store.list_vulcan_messages(task_number))
                  if (m.get("author") or "") not in ("echo", "vulcan")), "") or task.get("user_message") or ""
    out = evaluate(request_text=asked, reply=text, requester_is_owner=False,
                   requester_is_member=outbound_gate.is_org_member(use_store, who),
                   enabled=True, requester=who, store=use_store)
    if out.action == "post":
        return out.reply or ""
    log.info("reaper: task #%d not posted in full (%s)", task_number, out.verdict)
    return "I finished this, but I can't share the answer here."


def recover_orphaned_tasks(
    *,
    dry_run: bool = False,
    store_obj=None,
) -> list[dict]:
    """Boot-time recovery for tasks whose parent died mid-run.

    A "task" is orphaned when:
      - Its row in `tasks` is still status='pending' or 'running'
      - It has a `result_jsonl_path` (so the runner had time to stamp one)
      - Its `last_active_at` is older than 30s (we never reap a fresh task
        that's actively running under the just-started parent)

    For each, we replay the JSONL via runner.replay_jsonl() to extract the
    final assistant text, then post it to the original Slack thread through
    the one Slack door and mark the task done. If the JSONL has no `result`
    event yet (the child is still running), we leave the row alone — we'll
    re-check on the next boot or when the child finishes.

    `store_obj` is injectable for tests; the production boot path uses the
    module-level `store`. The POST is not injectable: it goes through the one
    Slack door (neo.domain.app_plugins.slack.transmit), which a test patches there.

    Returns the list of recovered tasks (task_number, action, summary)
    for visibility / testing.
    """
    from neo.core.runner import replay_jsonl  # avoid top-level circular dep

    use_store = store_obj if store_obj is not None else store

    recovered: list[dict] = []
    # Prune the dedup ledger (dm-poll-dedup-with-socket-mode). Rows
    # older than 1h are well past any realistic socket-mode replay
    # window, so dropping them keeps the table bounded across long
    # uptime. Best-effort — a failure here doesn't block orphan reap.
    try:
        pruned = use_store.prune_processed_events(older_than_secs=3600)
        if pruned:
            log.info("reaper: pruned %d aged processed_events row(s)", pruned)
    except Exception as e:
        log.warning("reaper: prune_processed_events failed: %s", e)

    try:
        # arch-4: per-kind hung-task timeouts. A voice bg_task that hasn't
        # moved in 180s is hung; a DM Claude run is fine at 300s+ because
        # MCP-heavy work legitimately takes longer.
        orphans = use_store.list_orphaned_running_tasks(
            older_than_secs=30,
            kind_timeouts=use_store.DEFAULT_KIND_TIMEOUTS_SECS,
        )
    except Exception as e:
        log.warning("reaper: list_orphaned_running_tasks failed: %s", e)
        return recovered

    if not orphans:
        log.info("reaper: 0 orphaned tasks")
        return recovered

    log.info("reaper: found %d orphaned task(s)", len(orphans))
    for task in orphans:
        task_number = task["task_number"]
        thread_ts = task["thread_ts"]
        slack_channel = task["slack_channel"]
        jsonl = task["result_jsonl_path"]
        kind = task.get("task_kind", "unknown")

        if not slack_channel or not jsonl:
            log.warning(
                "reaper: task #%d kind=%s missing slack_channel or jsonl path; skipping",
                task_number, kind,
            )
            continue
        if not Path(jsonl).exists():
            log.warning("reaper: task #%d jsonl missing on disk: %s",
                        task_number, jsonl)
            continue

        replay = replay_jsonl(jsonl)
        if not replay.final_text:
            # Child probably still running, or finished microseconds ago
            # and the result line hasn't been flushed to disk yet.
            #
            # Fix for the restart race: a task finished
            # almost the same second the Slack channel was restarted. The first
            # reaper pass saw the JSONL but the result event hadn't
            # been written yet → skipped → no one watched again →
            # Avery's reply was stuck in the JSONL. We now wait briefly
            # if the JSONL is fresh (modified within the last 30s),
            # which covers the restart-race window where the writer is
            # about to flush its final event.
            try:
                jsonl_age = time.time() - Path(jsonl).stat().st_mtime
            except OSError:
                jsonl_age = 9999.0
            if jsonl_age < 30.0:
                log.info(
                    "reaper: task #%d JSONL is fresh (%.1fs old); "
                    "waiting 5s for result event flush",
                    task_number, jsonl_age,
                )
                time.sleep(5.0)
                replay = replay_jsonl(jsonl)
            if not replay.final_text:
                log.info(
                    "reaper: task #%d has no result event yet (still running?); "
                    "the deferred re-reap thread will pick it up",
                    task_number,
                )
                continue

        text = (
            f":robot_face: *[Task {task_number}, recovered after restart]* "
        )
        action = "post"
        if not dry_run:
            try:
                answer, cards = _recovered_parts(replay.final_text)
                text += _recovered_for_slack(use_store, task_number, answer, cards)
                # ONE DOOR (D2/S2): a
                # recovery post is armed as the task's STORED requester, and
                # when that cannot be resolved it posts anyway, unattributed
                # — an answer the human never sees is worse than one with no
                # name on it. The door logs every unattributed send.
                slack_transmit.post(
                    channel=slack_channel,
                    text=text,
                    thread_ts=thread_ts,
                    armed_by=(task.get("owner_email") or None),
                    task_number=task_number,
                    unfurl=False,
                    unarmed="send",
                )
                use_store.update_task(
                    task_number, status="done",
                    completed_at=int(time.time()), now=int(time.time()),
                )
                _keep_recovered_in_app(use_store, task_number, answer, cards)
            except Exception as e:
                log.warning("reaper: failed to post task #%d: %s", task_number, e)
                action = "post_failed"
        else:
            action = "dry_run"

        recovered.append({
            "task_number": task_number,
            "action": action,
            "summary": replay.final_text[:200],
            "tool_calls": len(replay.tool_calls),
            "task_kind": kind,
        })
        log.info(
            "reaper: task #%d kind=%s %s (final_text len=%d, tool_calls=%d)",
            task_number, kind, action,
            len(replay.final_text), len(replay.tool_calls),
        )

    return recovered


# ----- Main ----------------------------------------------------------------

def main():
    if _PRIMARY is None:
        log.error("Slack is not connected: no usable app (bot xoxb- + app xapp- tokens). "
                  "Save them on the Slack app card in the Neo web app (Apps > Slack). "
                  "Waiting; this service will start by itself once they are saved.")
        _watch_for_apps()
        return
    app_token = _primary_app_token()
    bot_token = _primary_bot_token()
    if not app_token.startswith("xapp-") or not bot_token.startswith("xoxb-"):
        log.error("Slack tokens are misshapen; save them again on the Slack app card.")
        _watch_for_apps()
        return

    # Reap any tasks whose parent died mid-run (e.g. systemctl restart
    # killed the Slack channel pid but the detached Claude child finished its
    # work and persisted the result to disk). Posts the final summary
    # to the originating thread + marks the task done.
    try:
        recovered = recover_orphaned_tasks()
        if recovered:
            log.info("reaper: recovered %d task(s) on boot", len(recovered))
    except Exception as e:
        log.warning("reaper: unexpected failure on boot: %s", e)

    # Boot-time channel-membership sync (share-1). The local
    # channel_membership / channel_member_set cache backs the share-thread
    # / forward-thread judgment flow. Run in a background thread so a slow
    # Slack workspace doesn't delay socket-mode startup; failures are
    # non-fatal because the next event-driven update (or next boot) will
    # repair the index.
    def _bg_refresh_channel_index():
        try:
            n = _idx_refresh(store, app.client)
            log.info("channel-index: boot refresh indexed %d channel(s)", n)
        except Exception as e:
            log.warning("channel-index: boot refresh failed: %s", e)
    threading.Thread(target=_bg_refresh_channel_index, daemon=True).start()

    # Deferred re-reap: boot-time reap can miss a task that
    # is about to finish — its JSONL exists but the result event hasn't
    # flushed yet. Original failure: a task finished microseconds
    # after the reaper ran on the Slack channel restart; the result landed but
    # nobody was watching anymore, so Avery's reply was stuck in the
    # JSONL. We now run the reaper periodically for the first 5 minutes
    # post-boot to catch detached children that complete during the
    # restart-recovery window. After 5 minutes the periodic stops; the
    # next the Slack channel restart picks up anything older.
    _start_deferred_reaper()

    # Active heartbeat probe: primary liveness mechanism.
    # Posts a unique marker every 10 min when channel is quiet, watches
    # for it to round-trip back through socket-mode. If round-trip
    # fails → restart for fresh WS. Distinguishes "Avery quiet" from
    # "WS dead", which the passive watchdog below cannot do — that
    # ambiguity was causing 181 false-alarm restarts in a few days.
    # Active heartbeat probe DISABLED: dm-poll (below) is now
    # the primary liveness path — it polls conversations.history every
    # 60s and processes any messages we missed via socket-mode. With
    # that in place, the active probe's "post a marker + wait for echo"
    # ritual is redundant AND noisy (the marker would briefly appear in
    # Avery's DM before being chat.deleted). dm-poll catches messages
    # regardless of WS state, so we no longer need to force-restart on
    # WS death — we just process via the poll path. Re-enable only if
    # WS-only events (e.g. reaction_added) become load-bearing.
    # _start_heartbeat_prober()

    # Passive socket-mode watchdog: backstop only.
    _start_socket_watchdog(max_silence_sec=14400)

    # Polling fallback: query conversations.history every
    # 60s and process any new user messages we haven't seen yet.
    # Now also the PRIMARY path since active heartbeat probe is off.
    _start_dm_message_poller()

    # App-mention poll fallback (app-mention-poll-fallback).
    # Public-channel @mention events have no equivalent path through
    # dm-poll; when socket-mode drops one (~1-3% rate), it was lost
    # forever. This poller scans public + private channels Neo
    # belongs to for fresh @mentions and re-dispatches via the shared
    # dedup ledger so socket-mode AND poll deliveries de-duplicate.
    _start_app_mention_poller()

    # Reaction-poll fallback (reaction-added-poll-fallback). Socket-mode
    # silently drops reaction_added events at the same ~1-3% rate; for
    # trash-react / :mag: full-review reactions that means Avery's
    # intent never fires. This poller mirrors app-mention-poll but
    # scans for reactions in the trigger set on member-channel
    # messages. Shared dedup ledger keys on (channel, user, reaction,
    # item_ts) so socket-mode + poll de-duplicate.
    _start_reaction_poller()
    _start_approval_poller()

    # The @neo app: same handlers, its own socket + in-process
    # reconnect. No neo tokens ⇒ nothing starts and nothing changes.
    try:
        start_extra_apps()
    except Exception:  # noqa: BLE001
        log.exception("slack-apps: extra intake failed to start — echo only")

    threading.Thread(target=_watch_for_apps, daemon=True, name="slack-app-watch").start()
    log.info("starting socket-mode handler")
    try:
        SocketModeHandler(app, app_token).start()
    except Exception as e:  # noqa: BLE001 - primary revoked after boot
        slack_apps.mark_unusable(_PRIMARY, type(e).__name__)
        log.error("slack: primary socket stopped (%s); other apps keep running",
                  type(e).__name__)
        while True:  # extras run in their own threads; never crash-loop
            time.sleep(300)


def _start_approval_poller(interval_sec: float = 8.0) -> None:
    """Post the outcome of sensitivity-gate approvals (Phase 3).

    Watches pending_approvals for rows the owner resolved via magic-link
    (status approved|denied, not yet posted) and posts the released reply or a
    refusal into the original thread, then marks them posted. Also expires
    stale 'pending' rows whose links have timed out.
    """
    def _loop():
        from neo.core.sensitivity import redact_pii as _redact
        last_expire = 0.0
        while True:
            try:
                for rec in store.list_resolved_unposted_approvals():
                    if (rec.get("surface") or "") in ("slack", "teams"):
                        continue    # a held group post: the web app posts it
                    try:
                        if rec["status"] == "approved":
                            text = (
                                f"<@{rec['requester_id']}> {_redact(rec['held_reply'])}"
                            )
                        else:
                            text = (
                                f"<@{rec['requester_id']}> I checked with the owner "
                                f"and can't share that here."
                            )
                        # Armed by the OWNER who resolved the magic link —
                        # the host-verified human on the approval row, not the
                        # requester who asked and not the model (D2/S2).
                        slack_transmit.post(
                            channel=rec["channel_id"], text=text,
                            thread_ts=rec["thread_ts"],
                            armed_by=_resolve_requester_email(
                                rec.get("owner_id") or "",
                            ),
                            task_number=rec.get("task_number"),
                            payload_ref=rec.get("request_id"),
                        )
                        store.mark_approval_posted(rec["request_id"])
                        log.info(
                            "approval-poll: posted %s for req=%s",
                            rec["status"], rec["request_id"],
                        )
                    except Exception:
                        log.exception(
                            "approval-poll: failed posting req=%s", rec.get("request_id")
                        )
                now = time.time()
                if now - last_expire > 3600:
                    try:
                        from neo.core.approvals import TOKEN_TTL_SEC
                        store.expire_old_pending_approvals(int(now) - TOKEN_TTL_SEC)
                    except Exception:
                        log.exception("approval-poll: expire failed")
                    last_expire = now
            except Exception:
                log.exception("approval-poll: loop error")
            time.sleep(interval_sec)

    threading.Thread(target=_loop, daemon=True, name="approval-poll").start()
    log.info("approval-poll: started (interval=%ss)", interval_sec)


def _start_deferred_reaper(
    *,
    interval_sec: int = 30,
    duration_sec: int = 300,
) -> None:
    """Background daemon that re-runs recover_orphaned_tasks every
    `interval_sec` seconds for the first `duration_sec` after boot.

    Why: the boot-time reaper at main() runs once and skips tasks
    whose JSONL has no result event yet. If a detached child finishes
    seconds AFTER boot (e.g. restart happened while it was still
    running), nobody watches anymore and the result rots in the JSONL.
    This thread checks for orphans every 30s for 5 minutes — covers
    the restart-recovery window where most stragglers complete.

    Defaults: 30s interval × 5 min = 10 reap cycles. Each cycle is
    cheap (DB query + JSONL stat for any orphans found). After
    duration_sec the thread exits; further restart-races would be
    caught by the next the Slack channel boot.
    """
    def _run():
        end_at = time.time() + duration_sec
        while time.time() < end_at:
            time.sleep(interval_sec)
            try:
                rec = recover_orphaned_tasks()
                if rec:
                    log.info(
                        "deferred-reaper: recovered %d straggler(s) post-boot",
                        len(rec),
                    )
            except Exception as e:
                log.warning("deferred-reaper: cycle failed: %s", e)
        log.info("deferred-reaper: 5-minute window elapsed; thread exiting")

    threading.Thread(target=_run, daemon=True, name="deferred-reaper").start()
    log.info(
        "deferred-reaper started (interval=%ds, duration=%ds)",
        interval_sec, duration_sec,
    )


def _start_socket_watchdog(
    *,
    interval_sec: int = 300,
    max_silence_sec: int = 1800,
) -> None:
    """Background daemon thread monitoring socket-mode event liveness.

    Tracks _LAST_EVENT_TIME (updated on every incoming socket-mode
    event in the receive loop). If no events arrive for `max_silence_sec`
    AND auth.test still returns ok (meaning it's a socket-mode WS issue
    not a token issue), os._exit(1) so systemd Restart=always brings
    up a fresh WS connection.

    Why both checks: the bot once ran for 1+ hour with auth.test
    returning ok the whole time but ZERO socket-mode events delivered.
    The original watchdog (auth.test only) missed this class entirely
    because it pings HTTP, not the WS that delivers events. We now
    require both: silence on the event channel + healthy auth means
    "WS is dead, restart." Silence + bad auth means "Slack outage,
    don't thrash by restarting" — wait it out.
    """
    # Initialize to "now" so we don't immediately think the bot is dead
    # on first start before any events arrive.
    global _LAST_EVENT_TIME
    _LAST_EVENT_TIME = time.time()

    def _probe_loop():
        while True:
            try:
                time.sleep(interval_sec)
                silent_for = time.time() - _LAST_EVENT_TIME
                if silent_for < max_silence_sec:
                    # Recent event — socket is alive. (Don't even bother
                    # auth.test'ing; events imply the socket works.)
                    continue
                # Silent for too long. Differentiate WS-dead vs Slack-down.
                try:
                    resp = app.client.auth_test()
                    auth_ok = bool(resp.get("ok"))
                except Exception as e:
                    auth_ok = False
                    log.warning("watchdog: auth.test errored: %s", e)
                if auth_ok:
                    log.error(
                        "watchdog: socket silent for %.0fs (auth still ok) — "
                        "WS likely dead, exiting for systemd restart",
                        silent_for,
                    )
                    import os as _os
                    _os._exit(1)
                else:
                    log.warning(
                        "watchdog: silent for %.0fs AND auth not ok — likely "
                        "Slack-side issue, holding off restart",
                        silent_for,
                    )
            except Exception as e:
                log.warning("watchdog: probe loop hiccup: %s", e)

    t = threading.Thread(target=_probe_loop, daemon=True, name="socket-watchdog")
    t.start()
    log.info(
        "socket-mode watchdog started (interval=%ds, max_silence=%ds)",
        interval_sec, max_silence_sec,
    )


# Module-level last-event timestamp updated by _stamp_event_received(),
# read by the watchdog. Starts at 0; _start_socket_watchdog initializes
# to current time so we don't false-fire on cold boot.
_LAST_EVENT_TIME: float = 0.0


def _stamp_event_received() -> None:
    """Hook invoked from event handlers on every successful Slack event.
    Bumps the watchdog's last-event timestamp so silence detection works."""
    global _LAST_EVENT_TIME
    name = _receiving_app()
    if name != slack_apps.ECHO:
        # A @neo event proves @neo's socket, not echo's: echo's watchdog
        # must still see echo's own silence.
        _APP_LAST_EVENT[name] = time.time()
        return
    _LAST_EVENT_TIME = time.time()


# ----- Active heartbeat probe ----------------------------------------------
#
# The passive socket-watchdog above can't distinguish "no
# Slack events because Avery isn't messaging" (Scenario A) from "no Slack
# events because the WebSocket silently died" (Scenario C — the
# half-open failure). Both look like silence from inside the bot. The passive
# watchdog therefore fires every 30 min during quiet stretches and
# generates restart-counter noise that's not actionable. Over the May
# 6-10 weekend it accumulated 181 false-alarm restarts.
#
# The active probe solves this by GROUND-TRUTHING the round trip:
#   1. Periodically POST a unique marker (":heartbeat: hb-<uuid>") to
#      the Neo DM channel (slack_transmit.post_probe).
#   2. That post should come back through socket-mode as a message event
#      with subtype=bot_message and our bot_id — detected in on_message
#      via _heartbeat_consume_if_marker() BEFORE the bot_id filter.
#   3. If the marker echoes within HEARTBEAT_TIMEOUT_SEC → socket alive.
#   4. If it doesn't → socket is genuinely dead (half open)
#      → log + os._exit(1) for systemd restart.
#
# We skip the probe entirely if there's been a real event in the last
# HEARTBEAT_INTERVAL_SEC — when traffic is live we already have ground
# truth and don't need to post a probe.
#
# The passive watchdog is kept as a backstop (with its threshold bumped
# in main) in case the prober thread itself dies, but the active probe
# is the primary mechanism going forward.

_HB_PENDING_LOCK = threading.Lock()
_hb_pending: dict[str, float] = {}  # uuid -> posted-at unix time

HEARTBEAT_INTERVAL_SEC = int(os.environ.get("NEO_SLACK_HEARTBEAT_INTERVAL_SEC", "600"))  # 10 min
HEARTBEAT_TIMEOUT_SEC = int(os.environ.get("NEO_SLACK_HEARTBEAT_TIMEOUT_SEC", "60"))    # 1 min round-trip
HEARTBEAT_CHANNEL = _org_people.slack_primary_dm()

_HB_MARKER_RE = re.compile(r":heartbeat: hb-([a-f0-9]{12})")


def _heartbeat_consume_if_marker(event: dict) -> bool:
    """If the event is a heartbeat probe echoing back through socket-mode,
    pop its uuid from _hb_pending (= socket healthy) and return True.

    Returns False if the event is NOT a heartbeat marker (caller should
    continue normal processing).
    """
    text = (event.get("text") or "") if isinstance(event, dict) else ""
    if ":heartbeat: hb-" not in text:
        return False
    m = _HB_MARKER_RE.search(text)
    if not m:
        return False
    hb_id = m.group(1)
    with _HB_PENDING_LOCK:
        posted_at = _hb_pending.pop(hb_id, None)
    if posted_at is not None:
        rt_ms = (time.time() - posted_at) * 1000
        log.info("heartbeat probe hb-%s echoed (%.0fms round-trip)", hb_id, rt_ms)
    else:
        # Marker shape we recognize but not one of ours (or already timed out).
        log.debug("heartbeat marker hb-%s seen but not in pending set", hb_id)
    return True


# ----- Shared read budget for the backup pollers ---
#
# dm-poll (~28 convos), app-mention-poll (~35) and reaction-poll (~49 plus
# thread replies) each read every conversation once a minute: ~112+
# conversations.history calls/min against Slack's ~50/min method limit. They
# never backed off, so the bot sat permanently rate-limited (~54k
# ``ratelimited`` a day) and EVERY other bot read failed with it too: one task's
# channel scan got 5 channels of history out of 114. One budget, shared
# by all three threads, caps their reads and honours Retry-After, leaving
# headroom for the reads turns make. Socket mode is the primary intake; these
# pollers are a backfill, so a slower sweep only delays recovering a dropped
# event.
_POLLER_READS_PER_MIN = float(os.environ.get("SLACK_POLLER_READS_PER_MIN", "30"))


class _ReadBudget:
    """Process-wide pacing for poller reads: one slot per ``60/per_min`` s,
    pushed back by any Retry-After Slack sends."""

    def __init__(self, per_min: float, *, clock=time.monotonic, sleep=time.sleep):
        self.interval = 60.0 / per_min if per_min > 0 else 0.0
        self._lock = threading.Lock()
        self._next = 0.0
        self._clock = clock
        self._sleep = sleep

    def acquire(self) -> None:
        with self._lock:
            now = self._clock()
            at = max(now, self._next)
            self._next = at + self.interval
        if at > now:
            self._sleep(at - now)

    def penalize(self, seconds: float) -> None:
        with self._lock:
            self._next = max(self._next, self._clock() + max(0.0, seconds))


_POLLER_BUDGET = _ReadBudget(_POLLER_READS_PER_MIN)


def _retry_after(exc) -> float | None:
    """Retry-After seconds when ``exc`` is a Slack ``ratelimited`` error."""
    resp = getattr(exc, "response", None)
    if resp is None:
        return None
    try:
        if resp.get("error") != "ratelimited":
            return None
    except Exception:
        return None
    headers = getattr(resp, "headers", None) or {}
    raw = headers.get("Retry-After") or headers.get("retry-after")
    try:
        return float(raw) if raw is not None else 30.0
    except (TypeError, ValueError):
        return 30.0


def _poller_client(token: str, budget: "_ReadBudget | None" = None):
    """A WebClient whose history/replies reads go through the shared budget."""
    from slack_sdk import WebClient as _WC
    gate = budget or _POLLER_BUDGET

    class _BudgetedClient(_WC):
        def _gated(self, fn, **kwargs):
            gate.acquire()
            try:
                return fn(**kwargs)
            except Exception as e:
                wait = _retry_after(e)
                if wait is not None:
                    gate.penalize(wait)
                raise

        def conversations_history(self, **kwargs):  # noqa: D401
            return self._gated(super().conversations_history, **kwargs)

        def conversations_replies(self, **kwargs):  # noqa: D401
            return self._gated(super().conversations_replies, **kwargs)

    return _BudgetedClient(token=token)


def _poll_state_file(name: str) -> str:
    """Where a poller remembers how far it has read. In Neo's own data folder,
    never /tmp: a file any account on this computer can write could make Neo
    skip people's messages or read old ones again."""
    return str(paths.data_path(name))


_DM_POLL_STATE_FILE = _poll_state_file("slack_dm_poll_lastts.txt")
_DM_POLL_INTERVAL_SEC = float(os.environ.get("DM_POLL_INTERVAL_SEC", "60"))


def _start_dm_message_poller(
    channel: str = "",
    interval_sec: float = _DM_POLL_INTERVAL_SEC,
) -> None:
    """Periodic fallback: poll conversations.history across every channel
    Neo is a member of (DM + shared private channels) and process
    any new messages socket-mode silently dropped.

    Background: Socket-mode silently drops events. Originally
    we only polled the Neo DM. It now covers ALL bot
    channels after replies in #project-bot were
    going unprocessed — every share-flow channel needs poll coverage too.

    Per-channel last-seen-ts persisted in Neo's data folder
    so we don't re-process across restarts.
    """
    import json as _json
    state_file = _DM_POLL_STATE_FILE
    multi_state_file = state_file + ".multi.json"

    def _read_per_channel_state() -> dict:
        try:
            with open(multi_state_file) as f:
                return _json.load(f)
        except Exception:
            return {}

    def _write_per_channel_state(state: dict) -> None:
        try:
            with open(multi_state_file, "w") as f:
                _json.dump(state, f)
        except Exception as e:
            log.warning("dm-poll: failed writing per-channel state: %s", e)

    bot_token = _primary_bot_token()
    bot_user_id = _bot_user_id()
    # DM-poll fallback target. The real-time handler is now open to all Slack
    # users (empty ALLOWED_USER_IDS); this socket-drop fallback still watches
    # Avery's DMs specifically, so default to the owner when the allowlist is empty.
    dm_allowed = (os.environ.get("ALLOWED_USER_IDS") or ",".join(sorted(OWNER_USER_IDS))).split(",")
    dm_allow_user = dm_allowed[0].strip() if dm_allowed and dm_allowed[0].strip() else ""

    def _list_bot_channels(client) -> list[dict]:
        """All conversations Neo is in (DM + mpim + private_channel).
        Returns list of {id, type} dicts."""
        out = []
        cursor = ""
        while True:
            try:
                resp = client.conversations_list(
                    types="im,mpim,private_channel",
                    limit=200, cursor=cursor,
                )
            except Exception as e:
                log.warning("dm-poll: conversations.list failed: %s", e)
                return out
            for ch in resp.get("channels", []):
                ctype = ("im" if ch.get("is_im") else
                          "mpim" if ch.get("is_mpim") else
                          "private_channel")
                out.append({"id": ch["id"], "type": ctype})
            cursor = resp.get("response_metadata", {}).get("next_cursor", "")
            if not cursor:
                break
        return out

    def _loop():
        from slack_sdk import WebClient as _WC
        client = _poller_client(bot_token)

        state = _read_per_channel_state()  # {channel_id: last_ts}
        # On cold start, anchor all channels at 30 minutes ago — long
        # enough to catch messages dropped during the WS-zombie window
        # that triggered the restart, short enough not to replay ancient
        # history. Why: the bot replied to none of Avery's
        # pre-restart messages because cold_start_floor was set to NOW.
        cold_start_floor = time.time() - 1800

        # Re-list channels every N ticks (10 min) so newly-created
        # share channels join the poll without a service restart.
        chans_cache: list[dict] = []
        chans_last_listed = 0.0
        CHANS_REFRESH_SEC = 600.0

        log.info(
            "dm-poll: started (interval=%.0fs, multi-channel mode, "
            "state file=%s)", interval_sec, multi_state_file,
        )
        while True:
            try:
                time.sleep(interval_sec)
                now = time.time()
                if now - chans_last_listed > CHANS_REFRESH_SEC or not chans_cache:
                    chans_cache = _list_bot_channels(client)
                    chans_last_listed = now
                    log.info("dm-poll: watching %d channels", len(chans_cache))

                for ch in chans_cache:
                    ch_id = ch["id"]
                    ch_type = ch["type"]
                    last_ts = state.get(ch_id, cold_start_floor)

                    try:
                        resp = client.conversations_history(
                            channel=ch_id, oldest=str(last_ts), limit=20,
                        )
                    except Exception as e:
                        log.warning("dm-poll: history for %s failed: %s", ch_id, e)
                        continue
                    msgs = resp.get("messages") or []
                    msgs.reverse()
                    seen_this_round = []
                    for m in msgs:
                        ts = float(m.get("ts", "0"))
                        if ts <= last_ts:
                            continue
                        seen_this_round.append(ts)
                        # Skip bot's own messages
                        msg_user = m.get("user", "")
                        if (m.get("bot_id") or
                            m.get("subtype") == "bot_message" or
                            not msg_user or msg_user == bot_user_id):  # userless
                            continue
                        # DM: refused before it is claimed. Every other channel: refused in
                        # _process_if_allowed, as on the socket path.
                        if ch_type == "im" and not _is_allowed(msg_user, client, m):
                            continue
                        # Skip channel-joined / left / topic-change subtypes
                        sub = m.get("subtype")
                        if sub and sub not in ("thread_broadcast", "file_share"):
                            continue
                        # Group channels: engage ONLY on an explicit @EchoBot
                        # mention (in group channels respond
                        # only when tagged — not on @here, not on untagged
                        # messages, not when someone else is tagged). DMs and
                        # solo channels (bot + one human) stay unconditional.
                        if ch_type != "im":
                            _mtext = m.get("text") or ""
                            if (f"<@{bot_user_id}>" not in _mtext
                                    and not _is_solo_channel(ch_id, client)):
                                continue
                        log.info(
                            "dm-poll: backfill ch=%s user=%s ts=%s text=%r",
                            ch_id, msg_user, m.get("ts"),
                            (m.get("text") or "")[:80],
                        )
                        fake_event = dict(m)
                        fake_event["channel"] = ch_id
                        fake_event["channel_type"] = ch_type
                        if not fake_event.get("subtype") and fake_event.get("files"):
                            fake_event["subtype"] = "file_share"
                        # Dedup ledger: socket-mode may have already
                        # processed this in the 60s since we polled.
                        # Skip silently if so.
                        if not _try_claim_event(
                            fake_event, ingest_path="dm_poll",
                        ):
                            continue
                        threading.Thread(
                            target=_process_if_allowed,
                            args=(fake_event, client),
                            daemon=True,
                        ).start()
                    if seen_this_round:
                        state[ch_id] = max(seen_this_round)
                if state:
                    _write_per_channel_state(state)
            except Exception as e:
                log.warning("dm-poll loop tick failed: %s", e)

    threading.Thread(target=_loop, daemon=True).start()
    log.info("dm-poll thread spawned (multi-channel band-aid for socket-mode event drops)")


# ----- App-mention poll fallback (app-mention-poll-fallback) ----------------
#
# A teammate @mentioned the bot
# in a shared bot channel; socket-mode silently dropped the `app_mention`
# event and no `incoming` log ever fired. dm-poll only lists im / mpim /
# private_channel — public-channel @mentions had no equivalent poll path,
# so a dropped event was lost forever. This poller closes that gap.

_APP_MENTION_POLL_STATE_FILE = _poll_state_file("slack_app_mention_poll_state.json")
_APP_MENTION_POLL_INTERVAL_SEC = float(
    os.environ.get("APP_MENTION_POLL_INTERVAL_SEC", "60")
)
# Channel discovery is cheap (~1 API call) and channels rarely change
# membership, so 30 min is comfortably conservative per the ticket.
_APP_MENTION_POLL_REFRESH_SEC = float(
    os.environ.get("APP_MENTION_POLL_REFRESH_SEC", "1800")
)
# First-tick lookback catches mentions that arrived while the bot was
# down/reconnecting. This MUST exceed a realistic restart/deploy gap:,
# one task's mention landed 21:13:32 but the first poll
# tick after a deploy ran ~21:22:53 — a ~9min gap that the old 5min
# window did NOT reach, so the mention only survived because its channel
# cursor happened to sit far back. 30min comfortably covers a slow deploy
# (build + smoke + WS handshake) and stays UNDER the 1h processed_events
# dedup prune, so already-answered mentions in-window still de-dup and
# only genuinely-missed ones re-fire. Steady-state (2 min) is just long
# enough to overlap the previous 60s tick with margin for clock skew +
# Slack history pagination latency.
_APP_MENTION_POLL_COLD_LOOKBACK_SEC = float(
    os.environ.get("APP_MENTION_POLL_COLD_LOOKBACK_SEC", "1800")
)
_APP_MENTION_POLL_STEADY_LOOKBACK_SEC = 120.0


def _list_app_mention_channels(client) -> list[dict]:
    """All public + private channels Neo is a member of.

    Filters on ``is_member`` so we only watch channels the bot has been
    explicitly invited to — never proactively joins anything (acceptance
    criterion 2). mpim / im / public_channel-not-a-member rows are
    dropped; dm-poll covers im + mpim.
    """
    out: list[dict] = []
    cursor = ""
    while True:
        try:
            resp = client.conversations_list(
                types="public_channel,private_channel",
                exclude_archived=True,
                limit=200, cursor=cursor,
            )
        except Exception as e:
            log.warning("app-mention-poll: conversations.list failed: %s", e)
            return out
        for ch in resp.get("channels", []):
            if not ch.get("is_member"):
                continue
            ctype = "private_channel" if ch.get("is_private") else "public_channel"
            out.append({"id": ch["id"], "type": ctype})
        cursor = resp.get("response_metadata", {}).get("next_cursor", "")
        if not cursor:
            break
    return out


def _app_mention_poll_scan_channel(
    client,
    *,
    channel_id: str,
    channel_type: str,
    last_ts: float,
    bot_user_id: str,
    process_fn,
    claim_fn=None,
    history_limit: int = 20,
) -> tuple[float, int]:
    """Scan one channel for @-mentions newer than ``last_ts``.

    Returns ``(new_last_ts, dispatch_count)`` so the caller can persist
    progress and log fan-out per tick. ``process_fn(event)`` is invoked
    once per fresh mention; ``claim_fn(event, ingest_path=...)`` gates
    against the shared dedup ledger so a mention already delivered via
    socket-mode (or any other ingest path) doesn't double-dispatch.

    Extracted as a module-level function so tests can drive it directly
    with a mock WebClient and a spy process_fn — much cleaner than
    poking a daemon thread's inner state.
    """
    if claim_fn is None:
        claim_fn = _try_claim_event
    mention_token = f"<@{bot_user_id}>"
    try:
        resp = client.conversations_history(
            channel=channel_id, oldest=str(last_ts), limit=history_limit,
        )
    except Exception as e:
        log.warning(
            "app-mention-poll: history for %s failed: %s", channel_id, e,
        )
        return last_ts, 0
    msgs = resp.get("messages") or []
    msgs.reverse()
    seen: list[float] = [last_ts]
    dispatched = 0
    for m in msgs:
        try:
            ts = float(m.get("ts", "0"))
        except (TypeError, ValueError):
            continue
        if ts <= last_ts:
            continue
        seen.append(ts)
        msg_user = m.get("user", "")
        # Skip bot's own messages — both subtype=bot_message and
        # bot_id-stamped variants. Without this, every reply Neo
        # posts containing its own user id would re-trigger the poll.
        if (m.get("bot_id") or
            m.get("subtype") == "bot_message" or
            not msg_user or msg_user == bot_user_id):  # userless
            continue
        # Skip channel-joined / topic-change / etc. subtypes; allow
        # thread_broadcast + file_share like the socket-mode handler.
        sub = m.get("subtype")
        if sub and sub not in ("thread_broadcast", "file_share"):
            continue
        text = m.get("text") or ""
        if mention_token not in text:
            # The whole point of this poller: only re-dispatch when the
            # bot was actually @-mentioned. Other channel chatter stays
            # untouched (otherwise we'd respond to every message in
            # every public channel we're in).
            continue
        fake_event = dict(m)
        fake_event["channel"] = channel_id
        fake_event["channel_type"] = channel_type
        if not fake_event.get("subtype") and fake_event.get("files"):
            fake_event["subtype"] = "file_share"
        if not claim_fn(fake_event, ingest_path="app_mention_poll"):
            # socket-mode (or a prior poll tick) already processed
            # this exact (channel, ts). Silent skip per ticket.
            continue
        log.info(
            "app-mention-poll: backfill ch=%s user=%s ts=%s text=%r",
            channel_id, msg_user, m.get("ts"), text[:80],
        )
        process_fn(fake_event)
        dispatched += 1
    return max(seen), dispatched


def _start_app_mention_poller(
    interval_sec: float = _APP_MENTION_POLL_INTERVAL_SEC,
    refresh_sec: float = _APP_MENTION_POLL_REFRESH_SEC,
) -> None:
    """Periodic fallback: poll public + private channels Neo is a
    member of for @mentions socket-mode silently dropped.

    Companion to ``_start_dm_message_poller``. dm-poll covers im / mpim /
    private_channel where every member message gets processed; this
    poller covers public / private channels where ONLY messages
    containing ``<@NEO_SLACK_BOT_USER_ID>`` should trigger a response (any
    looser filter would have Neo replying to ambient channel
    chatter it has no business in).

    Problem this solves: socket-mode can drop an ``app_mention`` event, and
    then no ``incoming`` log fires. dm-poll's private_channel
    coverage doesn't help either, because the dropped event is an
    app_mention, not a generic message, and the channel's history.oldest
    cursor can be past the dropped message by the next tick. (The fix here
    is independent: a dedicated @-mention scan that uses its own lookback window.)
    """
    import json as _json
    state_file = _APP_MENTION_POLL_STATE_FILE

    def _read_state() -> dict:
        try:
            with open(state_file) as f:
                return _json.load(f)
        except Exception:
            return {}

    def _write_state(state: dict) -> None:
        try:
            with open(state_file, "w") as f:
                _json.dump(state, f)
        except Exception as e:
            log.warning("app-mention-poll: failed writing state: %s", e)

    bot_token = _primary_bot_token()
    bot_user_id = _bot_user_id()

    def _loop():
        from slack_sdk import WebClient as _WC
        client = _poller_client(bot_token)

        state = _read_state()  # {channel_id: last_ts}

        chans_cache: list[dict] = []
        chans_last_listed = 0.0
        first_iteration = True

        log.info(
            "app-mention-poll: started (interval=%.0fs, refresh=%.0fs, "
            "state file=%s)", interval_sec, refresh_sec, state_file,
        )
        while True:
            try:
                time.sleep(interval_sec)
                now = time.time()
                if (now - chans_last_listed > refresh_sec
                        or not chans_cache):
                    chans_cache = _list_app_mention_channels(client)
                    chans_last_listed = now
                    log.info(
                        "app-mention-poll: watching %d channels",
                        len(chans_cache),
                    )

                # Lookback floor depends on iteration. First tick after
                # boot covers 5 min so we catch mentions dropped during
                # the just-completed WS-zombie window; steady-state uses
                # 2 min, just enough to overlap the previous 60s tick.
                if first_iteration:
                    lookback_floor = now - _APP_MENTION_POLL_COLD_LOOKBACK_SEC
                else:
                    lookback_floor = now - _APP_MENTION_POLL_STEADY_LOOKBACK_SEC

                for ch in chans_cache:
                    ch_id = ch["id"]
                    ch_type = ch["type"]
                    last_ts = state.get(ch_id, lookback_floor)

                    def _dispatch(evt, _client=client):
                        threading.Thread(
                            target=_process_if_allowed,
                            args=(evt, _client),
                            daemon=True,
                        ).start()

                    new_last_ts, _ = _app_mention_poll_scan_channel(
                        client,
                        channel_id=ch_id, channel_type=ch_type,
                        last_ts=last_ts, bot_user_id=bot_user_id,
                        process_fn=_dispatch,
                    )
                    if new_last_ts > last_ts:
                        state[ch_id] = new_last_ts
                if state:
                    _write_state(state)
                first_iteration = False
            except Exception as e:
                log.warning("app-mention-poll loop tick failed: %s", e)

    threading.Thread(target=_loop, daemon=True).start()
    log.info(
        "app-mention-poll thread spawned (band-aid for dropped app_mention events)"
    )


# ----- Reaction-added poll fallback (reaction-added-poll-fallback) ---------
#
# Socket-mode also drops `reaction_added` events at the same ~1-3% rate as
# app_mention / message events. The fallout is worse than a dropped message
# because reactions trigger sensitive side-effects: :wastebasket: / :x: /
# :no_entry_sign: delete a Neo post, and :mag: / :mag_right: on a
# recall-summary message arms the full-history reload for the next reply.
# A dropped reaction silently means Avery's "delete" or "load full history"
# intent never fires.
#
# This poller mirrors the app-mention-poll pattern: every 60s, scan recent
# messages in member channels for reactions in the trigger set
# (DELETE_REACTIONS ∪ FULL_REVIEW_REACTIONS) applied by allowlisted users.
# The shared dedup ledger (via _claim_reaction_event) prevents double-fire
# when socket-mode also delivers the same reaction.

_REACTION_POLL_STATE_FILE = _poll_state_file("slack_reaction_poll_state.json")
_REACTION_POLL_INTERVAL_SEC = float(
    os.environ.get("REACTION_POLL_INTERVAL_SEC", "60")
)
_REACTION_POLL_REFRESH_SEC = float(
    os.environ.get("REACTION_POLL_REFRESH_SEC", "1800")
)
# Cold-start sweeps 5 min to catch reactions added during the WS-zombie
# window that triggered the restart; steady-state uses 2 min, just enough
# overlap on the previous 60s tick to survive clock skew + pagination.
_REACTION_POLL_COLD_LOOKBACK_SEC = 300.0
_REACTION_POLL_STEADY_LOOKBACK_SEC = 120.0
# Bot-authored sweep window (reaction-poll-multi-user-and-older-messages).
# `conversations.history(oldest=last_ts)` misses NEW reactions on OLD
# bot posts — the message's ts is older than the cursor so it never
# re-enters the window. We compensate by scanning a wider lookback for
# bot-authored messages only and leaning on the shared dedup ledger to
# suppress repeat dispatches. 7 days covers Avery's typical
# scroll-back-and-trash-react pattern without blowing up API costs
# (one history call per channel per tick, limit=200).
_REACTION_POLL_BOT_AUTHORED_LOOKBACK_SEC = 7 * 86400.0


def _reaction_trigger_set() -> frozenset:
    """Union of trash + full-review reaction names. Built at call time
    so hot-reloads of message_shortcut / recall_summary pick up new
    aliases without a bot restart."""
    return frozenset(DELETE_REACTIONS) | frozenset(FULL_REVIEW_REACTIONS)


def _is_shared_reaction_channel(channel_id_or_type: str) -> bool:
    """True for multi-user channels (public/private/mpim), False for
    1:1 DMs. Drives the shared-channel allowlist drop for
    :wastebasket: reactions per
    reaction-poll-multi-user-and-older-messages.

    Accepts either a channel id (``C…``/``G…``/``D…``) or a
    channel_type string (``public_channel`` / ``private_channel`` /
    ``mpim`` / ``im``). Slack's id prefixes are stable: ``D`` =
    direct message, everything else = multi-user.
    """
    if not channel_id_or_type:
        return False
    if channel_id_or_type == "im":
        return False
    if channel_id_or_type in (
        "public_channel", "private_channel", "mpim", "group",
    ):
        return True
    # Channel id form. ``D`` is im; anything else has multiple humans.
    return not channel_id_or_type.startswith("D")


def _list_reaction_poll_channels(client) -> list[dict]:
    """All channels Neo can see reactions in: public + private +
    mpim + im. ``is_member`` gates public/private/mpim — never proactively
    auto-joins. im rows are always included (a DM exists only if the
    bot is in it). Mirrors _list_app_mention_channels but with broader
    coverage because :mag: full-review reactions live in DMs and dm-poll
    doesn't surface reactions (it only watches new top-level messages).
    """
    out: list[dict] = []
    cursor = ""
    while True:
        try:
            resp = client.conversations_list(
                types="public_channel,private_channel,mpim,im",
                exclude_archived=True,
                limit=200, cursor=cursor,
            )
        except Exception as e:
            log.warning("reaction-poll: conversations.list failed: %s", e)
            return out
        for ch in resp.get("channels", []):
            if ch.get("is_im"):
                ctype = "im"
            elif ch.get("is_mpim"):
                if not ch.get("is_member", True):
                    continue
                ctype = "mpim"
            elif ch.get("is_private"):
                if not ch.get("is_member"):
                    continue
                ctype = "private_channel"
            else:
                if not ch.get("is_member"):
                    continue
                ctype = "public_channel"
            out.append({"id": ch["id"], "type": ctype})
        cursor = resp.get("response_metadata", {}).get("next_cursor", "")
        if not cursor:
            break
    return out


def _reaction_poll_scan_channel(
    client,
    *,
    channel_id: str,
    channel_type: str,
    last_ts: float,
    bot_user_id: str,
    process_fn,
    claim_fn=None,
    allowed_fn=None,
    trigger_set=None,
    history_limit: int = 200,
    lookback_floor: float | None = None,
) -> tuple[float, int]:
    """Scan one channel for trigger-set reactions on **bot-authored**
    messages within the lookback window and dispatch a synthetic
    ``reaction_added`` event per fresh (user, reaction, item_ts) triple.

    Two contract changes vs the original
    reaction-added-poll-fallback implementation
    (reaction-poll-multi-user-and-older-messages):

    1. **Bot-authored scan covers older messages.** The original used
       ``oldest=last_ts`` and advanced the cursor past every polled
       message, which meant a fresh :wastebasket: on a bot post older
       than the cursor was invisible. Slack has no "messages with new
       reactions" history filter, so we now scan a wider window
       (``lookback_floor`` — caller passes ~7 days from
       ``_REACTION_POLL_BOT_AUTHORED_LOOKBACK_SEC``) and filter to
       messages Neo itself authored. The shared dedup ledger
       suppresses repeat dispatches on every subsequent tick.

    2. **Drop allowlist for delete reactions in shared channels.** In a
       multi-user channel (public/private/mpim) anyone present may
       :wastebasket: a bot post they don't want shown — the
       bot-authored check in handle_delete_neo_post is the real
       safety boundary, so allowing non-Avery reactors there is safe.
       Full-review :mag: reactions and DM channels keep the allowlist
       because :mag: reroutes Avery's personal full-history flow.

    Returns ``(new_last_ts, dispatch_count)`` — ``new_last_ts`` is the
    max message ts observed, persisted only for telemetry + the state
    file (no longer the history-floor for the NEXT scan).

    Extracted as a module-level function so tests can drive it
    deterministically with a mock WebClient + a spy process_fn (same
    pattern as _app_mention_poll_scan_channel).
    """
    if claim_fn is None:
        def claim_fn(channel_id, item_ts, user, reaction, ingest_path):
            return _claim_reaction_event(
                channel_id=channel_id, item_ts=item_ts,
                user=user, reaction=reaction, ingest_path=ingest_path,
            )
    if allowed_fn is None:
        allowed_fn = _is_allowed
    if trigger_set is None:
        trigger_set = _reaction_trigger_set()
    # Default the history floor to ``last_ts`` for back-compat with
    # callers that didn't supply a wider window — tests rely on this
    # to verify cursor-advance semantics. The production poller in
    # _start_reaction_poller passes the 7-day floor explicitly.
    history_floor = (
        lookback_floor if lookback_floor is not None else last_ts
    )
    try:
        resp = client.conversations_history(
            channel=channel_id, oldest=str(history_floor),
            limit=history_limit,
        )
    except Exception as e:
        log.warning(
            "reaction-poll: history for %s failed: %s", channel_id, e,
        )
        return last_ts, 0
    msgs = resp.get("messages") or []
    msgs.reverse()
    seen: list[float] = [last_ts]
    dispatched = 0
    is_shared = _is_shared_reaction_channel(channel_type)

    def _dispatch_msg_reactions(m: dict) -> None:
        """Scan one message for trigger reactions on bot-authored content
        and dispatch synthetic reaction_added events. Used for both
        top-level messages and thread replies."""
        nonlocal dispatched
        reactions = m.get("reactions") or []
        if not reactions:
            return
        msg_author = m.get("user") or ""
        msg_bot_id = m.get("bot_id") or ""
        is_bot_authored = bool(msg_bot_id) or (
            bool(msg_author) and msg_author == bot_user_id
        )
        if not is_bot_authored:
            return
        item_ts = m.get("ts") or ""
        if not item_ts:
            return
        for r in reactions:
            name = r.get("name") or ""
            if name not in trigger_set:
                continue
            is_delete = name in DELETE_REACTIONS
            skip_allowlist = is_delete and is_shared
            for u in (r.get("users") or []):
                if not skip_allowlist and not allowed_fn(u):
                    continue
                if not claim_fn(channel_id, item_ts, u, name, "reaction_poll"):
                    continue
                fake_event = {
                    "type": "reaction_added",
                    "user": u,
                    "reaction": name,
                    "item": {
                        "type": "message",
                        "channel": channel_id,
                        "ts": item_ts,
                    },
                    "item_user": msg_author,
                    "_ingest_path": "reaction_poll",
                }
                log.info(
                    "reaction-poll: backfill ch=%s reactor=%s "
                    "reaction=%s item_ts=%s",
                    channel_id, u, name, item_ts,
                )
                process_fn(fake_event)
                dispatched += 1

    for m in msgs:
        try:
            msg_ts_float = float(m.get("ts", "0"))
        except (TypeError, ValueError):
            continue
        seen.append(msg_ts_float)

        # Top-level message: scan its own reactions.
        _dispatch_msg_reactions(m)

        # Also walk thread replies so reactions on Neo's
        # replies inside someone else's thread get caught. conversations
        # .history doesn't return thread replies — only conversations
        # .replies does. The thread-reply case was the actual blocker
        # in one regression (Neo replied inside a user's
        # @-mention thread; trash on that reply was invisible to the
        # top-level-only poll).
        #
        # Cost gate: only walk threads when reply_count > 0. The
        # `latest_reply_ms` field tells us how old the latest reply is,
        # so we can also skip threads whose newest activity is older
        # than the bot-authored lookback window — but Slack's
        # conversations.history response shape uses `latest_reply`
        # (string ts) not `latest_reply_ms`, so we just rely on
        # reply_count > 0 and the per-tick rate limit.
        if (m.get("reply_count") or 0) <= 0:
            continue
        try:
            replies_resp = client.conversations_replies(
                channel=channel_id, ts=m.get("ts"), limit=100,
            )
        except Exception as e:
            log.warning(
                "reaction-poll: replies for %s/%s failed: %s",
                channel_id, m.get("ts"), e,
            )
            continue
        replies = replies_resp.get("messages") or []
        # First message in the replies list is the parent — already
        # scanned above. Walk the rest.
        for reply in replies[1:]:
            _dispatch_msg_reactions(reply)

    return max(seen), dispatched


def _start_reaction_poller(
    interval_sec: float = _REACTION_POLL_INTERVAL_SEC,
    refresh_sec: float = _REACTION_POLL_REFRESH_SEC,
) -> None:
    """Periodic fallback: poll public + private + mpim + im channels
    Neo is in for ``reaction_added`` events that socket-mode
    silently dropped.

    Problem this solves: socket-mode silently drops a small share of
    events including reaction_added. For trash-react that means a person
    hits :wastebasket: on a stale bot post and nothing happens; for
    :mag: full-review that means a person arms full-history reload on a
    recall summary and the next reply runs without it.

    Companion to ``_start_app_mention_poller`` + ``_start_dm_message_poller``;
    shares the same dedup ledger so socket-mode AND poll deliveries
    de-duplicate on (channel, user, reaction, item_ts).
    """
    import json as _json
    state_file = _REACTION_POLL_STATE_FILE

    def _read_state() -> dict:
        try:
            with open(state_file) as f:
                return _json.load(f)
        except Exception:
            return {}

    def _write_state(state: dict) -> None:
        try:
            with open(state_file, "w") as f:
                _json.dump(state, f)
        except Exception as e:
            log.warning("reaction-poll: failed writing state: %s", e)

    bot_token = _primary_bot_token()
    bot_user_id = _bot_user_id()

    def _loop():
        from slack_sdk import WebClient as _WC
        client = _poller_client(bot_token)

        state = _read_state()  # {channel_id: last_ts}

        chans_cache: list[dict] = []
        chans_last_listed = 0.0
        first_iteration = True

        log.info(
            "reaction-poll: started (interval=%.0fs, refresh=%.0fs, "
            "state file=%s)", interval_sec, refresh_sec, state_file,
        )
        while True:
            try:
                time.sleep(interval_sec)
                now = time.time()
                if (now - chans_last_listed > refresh_sec
                        or not chans_cache):
                    chans_cache = _list_reaction_poll_channels(client)
                    chans_last_listed = now
                    log.info(
                        "reaction-poll: watching %d channels",
                        len(chans_cache),
                    )

                # Bot-authored scan (reaction-poll-multi-user-and-older-
                # messages): use a fixed wide window (default 7 days) so
                # :wastebasket: reactions added today to older bot posts
                # still get caught. The cold/steady floors are only used
                # as the *floor of the floor* — we never look further
                # back than the bot-authored window. ``state[ch_id]`` is
                # kept as telemetry but is NOT the history floor any
                # longer (the dedup ledger handles repeat suppression).
                bot_authored_floor = (
                    now - _REACTION_POLL_BOT_AUTHORED_LOOKBACK_SEC
                )
                if first_iteration:
                    fallback_floor = now - _REACTION_POLL_COLD_LOOKBACK_SEC
                else:
                    fallback_floor = now - _REACTION_POLL_STEADY_LOOKBACK_SEC

                for ch in chans_cache:
                    ch_id = ch["id"]
                    ch_type = ch["type"]
                    last_ts = state.get(ch_id, fallback_floor)

                    def _dispatch(evt, _client=client):
                        threading.Thread(
                            target=on_reaction_added,
                            args=(evt, _client),
                            daemon=True,
                        ).start()

                    new_last_ts, _ = _reaction_poll_scan_channel(
                        client,
                        channel_id=ch_id, channel_type=ch_type,
                        last_ts=last_ts, bot_user_id=bot_user_id,
                        process_fn=_dispatch,
                        lookback_floor=bot_authored_floor,
                    )
                    if new_last_ts > last_ts:
                        state[ch_id] = new_last_ts
                if state:
                    _write_state(state)
                first_iteration = False
            except Exception as e:
                log.warning("reaction-poll loop tick failed: %s", e)

    threading.Thread(target=_loop, daemon=True).start()
    log.info(
        "reaction-poll thread spawned (band-aid for dropped reaction_added events)"
    )


def _start_heartbeat_prober(
    *,
    interval_sec: int = HEARTBEAT_INTERVAL_SEC,
    timeout_sec: int = HEARTBEAT_TIMEOUT_SEC,
    channel: str = HEARTBEAT_CHANNEL,
) -> None:
    """Spawn a daemon that posts a heartbeat marker to `channel` every
    `interval_sec` seconds when the bot has been quiet, and waits up to
    `timeout_sec` for the marker to round-trip back through socket-mode.

    If the round-trip fails → os._exit(1) for systemd to restart with a
    fresh WS connection (the only fix for the half-open WS).

    Skip the probe (no API call, no noise) if a real event has arrived
    within the last `interval_sec` — the channel proved itself live.
    """
    if not channel:
        log.info("heartbeat prober: no primary DM channel configured; not starting")
        return

    def _run():
        # Stagger the first cycle so it doesn't fire before the socket
        # has had time to establish + slack_bolt has fully initialized.
        time.sleep(interval_sec)
        while True:
            try:
                since_real_event = time.time() - (_LAST_EVENT_TIME or 0)
                if since_real_event < interval_sec:
                    # Real traffic recently — no need to probe. Sleep
                    # and re-check on the next cycle.
                    time.sleep(interval_sec)
                    continue
                hb_id = uuid.uuid4().hex[:12]
                marker = f":heartbeat: hb-{hb_id}"
                with _HB_PENDING_LOCK:
                    _hb_pending[hb_id] = time.time()
                posted_ts = None
                try:
                    # A liveness marker, not a message to a human: there is
                    # no requester to arm it with, and refusing it would turn
                    # a watchdog into an outage. It still leaves through the
                    # one Slack door (and so through env_guard) rather than
                    # reaching for Slack's raw post API — see
                    # slack_transmit.post_probe, whose caller set is pinned.
                    resp = slack_transmit.post_probe(
                        channel=channel, text=marker, reason="socket-mode watchdog",
                    )
                    posted_ts = (resp or {}).get("ts")
                except Exception as e:
                    # HTTP-side failure. Could be transient — clear the
                    # pending entry so we don't false-fire, sleep, retry.
                    log.warning(
                        "heartbeat probe post failed (transient?): %s — "
                        "skipping verification this cycle", e,
                    )
                    with _HB_PENDING_LOCK:
                        _hb_pending.pop(hb_id, None)
                    time.sleep(interval_sec)
                    continue
                # Wait for round-trip. Marker will be popped by
                # _heartbeat_consume_if_marker if it arrives.
                time.sleep(timeout_sec)
                with _HB_PENDING_LOCK:
                    still_pending = _hb_pending.pop(hb_id, None)
                if still_pending is not None:
                    # The pattern: post succeeded HTTP-side but the
                    # event never came back through our socket. WS is
                    # half-open — Slack stopped delivering but slack_bolt's
                    # auto-reconnect didn't fire. Force restart.
                    log.error(
                        "heartbeat probe hb-%s did NOT echo within %ds — "
                        "socket-mode WS is dead (May 5 pattern). Exiting "
                        "for systemd restart.",
                        hb_id, timeout_sec,
                    )
                    import os as _os
                    _os._exit(1)
                # Round-trip succeeded — delete the marker so it doesn't
                # clutter the Neo DM. (Avery feedback —
                # the heartbeat clutter was annoying. We still need the
                # post to verify WS delivery, but no reason to leave it
                # in the channel afterward.) Best-effort; failure here
                # is non-fatal.
                if posted_ts:
                    try:
                        app.client.chat_delete(channel=channel, ts=posted_ts)
                    except Exception as e:
                        log.debug("heartbeat chat_delete failed: %s", e)
                # Sleep until next probe cycle. Subtract timeout_sec
                # since we already slept that.
                remaining = max(0, interval_sec - timeout_sec)
                if remaining:
                    time.sleep(remaining)
            except Exception as e:
                log.exception("heartbeat prober cycle crashed: %s", e)
                time.sleep(interval_sec)

    threading.Thread(target=_run, daemon=True, name="heartbeat-prober").start()
    log.info(
        "active heartbeat probe started (interval=%ds, timeout=%ds, channel=%s)",
        interval_sec, timeout_sec, channel,
    )


if __name__ == "__main__":
    main()
