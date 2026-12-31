"""Who may talk to the Slack channel, for ANY org (not one deployment).

Decision order for a Slack user id:

1. No user id: denied.
2. ``ALLOWED_USER_IDS`` set (the explicit allowlist): ONLY those ids. It
   restricts; being a Neo member does not add anyone to it.
3. ``NEO_SLACK_ALLOW_ALL=1``: everyone (explicit opt-in).
4. Otherwise the org's own people: the configured owner ids
   (``slack_owner_user_ids``) and any Slack user whose profile email matches
   an ACTIVE Neo member (``users`` table; a ``disabled``/``active``/
   ``deactivated_at`` column is honoured when the schema has one).

Somebody an admin removed from Neo is refused in every one of these cases, for
as long as nobody invites them back.

A Slack account is never treated as a member when it is a bot, deleted
(deactivated), a guest (restricted / ultra restricted), a stranger / Slack
Connect outsider (``is_stranger``, or a team that is not the workspace's),
or has no verified email. Any lookup failure denies.

A denied person who IS a Neo member (for instance one the allowlist leaves
out) gets one short explanation, rate limited; everyone else gets silence so
the bot does not confirm it exists to outsiders.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from typing import Any, Callable, Optional

log = logging.getLogger("neo.slack_access")

#: how long a member verdict is cached per Slack user id
MEMBER_TTL_SEC = 300
#: one explanation per user per this many seconds, and at most this many in
#: any rolling hour across all users
NOTICE_PER_USER_SEC = 6 * 3600
NOTICE_MAX_PER_HOUR = 20

# Caches only the Slack-side verdict (network call): (ts, email, problem).
# Neo-account membership is re-read from the users table on EVERY message, so
# someone removed from Neo mid-thread is refused on their next one.
_member_cache: dict[str, tuple[float, str, str]] = {}
_email_cache: dict[str, tuple[float, str]] = {}
_notice_at: dict[str, float] = {}
_notice_recent: list[float] = []


def reset() -> None:
    """Forget cached verdicts and notice history (tests, config change)."""
    _member_cache.clear()
    _email_cache.clear()
    _notice_at.clear()
    _notice_recent.clear()


def explicit_allowlist() -> set[str]:
    raw = (os.environ.get("ALLOWED_USER_IDS") or "").strip()
    return {u.strip() for u in raw.split(",") if u.strip()}


def allow_all() -> bool:
    try:
        from neo.core.config import setting
        return (setting("SLACK_ALLOW_ALL") or "").strip().lower() in ("1", "true", "yes", "on")
    except Exception:  # noqa: BLE001
        return (os.environ.get("NEO_SLACK_ALLOW_ALL") or "").strip().lower() in ("1", "true", "yes", "on")


def owner_ids() -> set[str]:
    try:
        from neo.domain import org_people
        return set(org_people.slack_owner_user_ids())
    except Exception:  # noqa: BLE001
        return set()


def _db_path() -> str:
    from neo.core import paths
    return str(paths.state_db_path())


def active_member_email(email: str, *, db_path: Optional[str] = None) -> bool:
    """True when ``email`` is the canonical email (or a registered alias) of
    an ACTIVE row in the users table. Read-only; False on any error."""
    e = (email or "").strip().lower()
    if not e:
        return False
    path = db_path or _db_path()
    if not os.path.exists(path):
        return False
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(users)")}
            if not cols:
                return False
            row = c.execute("SELECT * FROM users WHERE lower(email)=?", (e,)).fetchone()
            if row is None:
                try:
                    al = c.execute("SELECT canonical FROM user_aliases WHERE alias=?",
                                   (e,)).fetchone()
                except sqlite3.Error:
                    al = None
                if al:
                    row = c.execute("SELECT * FROM users WHERE lower(email)=?",
                                    ((al[0] or "").lower(),)).fetchone()
            if row is None:
                return False
            rec = dict(zip([d[0] for d in c.execute("SELECT * FROM users LIMIT 0").description], row))
        finally:
            c.close()
    except sqlite3.Error:
        return False
    for col in ("disabled", "deactivated", "deactivated_at", "deleted_at", "offboarded_at"):
        if col in rec and rec[col]:
            return False
    if "active" in rec and rec["active"] in (0, "0", False):
        return False
    return True


def _workspace_team(client: Any) -> str:
    try:
        return str(client.auth_test().get("team_id") or "")
    except Exception:  # noqa: BLE001
        return ""


def slack_account_problem(user: dict, *, workspace_team: str = "",
                          event_team: str = "") -> str:
    """Why this Slack account can never count as an org member ('' = fine)."""
    if not isinstance(user, dict) or not user:
        return "no profile"
    if user.get("deleted"):
        return "deactivated"
    if user.get("is_bot") or user.get("is_app_user"):
        return "bot"
    if user.get("is_restricted") or user.get("is_ultra_restricted"):
        return "guest"
    if user.get("is_stranger") or user.get("is_external"):
        return "slack connect outsider"
    team = str(user.get("team_id") or "")
    home = workspace_team or event_team
    if team and home and team != home:
        return "other workspace"
    prof = user.get("profile") or {}
    if not (prof.get("email") or "").strip():
        return "no email"
    return ""


def is_org_member(client: Any, user_id: str, *, event: Optional[dict] = None,
                  db_path: Optional[str] = None, now: Optional[float] = None) -> tuple[bool, str]:
    """(is a member, reason). Cached MEMBER_TTL_SEC per user id. Fails closed."""
    if not user_id:
        return False, "no user"
    t = now if now is not None else time.time()
    hit = _member_cache.get(user_id)
    if hit and t - hit[0] < MEMBER_TTL_SEC:
        email, why = hit[1], hit[2]
    else:
        email, why = "", "lookup failed"
        try:
            user = client.users_info(user=user_id).get("user") or {}
            ev = event or {}
            why = slack_account_problem(
                user, workspace_team=_workspace_team(client),
                event_team=str(ev.get("team") or ""))
            # Slack Connect: the event itself says the sender is from another team.
            if not why and ev.get("user_team") and ev.get("team") and \
                    str(ev["user_team"]) != str(ev["team"]):
                why = "other workspace"
            if not why:
                email = ((user.get("profile") or {}).get("email") or "").strip().lower()
        except Exception as e:  # noqa: BLE001 - fail closed
            email, why = "", "lookup failed: " + type(e).__name__
        _member_cache[user_id] = (t, email, why)
    if why:
        return False, why
    if active_member_email(email, db_path=db_path):
        return True, "member"
    return False, "not a Neo member"


def slack_ids_of(store: Any, email: str) -> set[str]:
    """The Slack ids of one member, as far as Slack and Neo's own list of
    identities know them. For their removal: never raises, "none" is fine."""
    from neo.core import connections, web_sessions
    found: set[str] = set()
    try:
        who = web_sessions.addresses(store, email)
        for key, rec in connections._load_identity().items():
            if ({key, *(rec.get("aliases") or [])} & set(who)):
                found |= {str(u) for u in rec.get("slack_uids") or []}
        from neo.channels.slack import slack_api
        if not slack_api.bot_token():
            return found
        client = slack_api._client()
        client.timeout = 5
        for e in who:
            try:
                user = client.users_lookupByEmail(email=e).get("user") or {}
            except Exception as err:  # noqa: BLE001 - not on Slack, or no permission
                log.info("slack access: no Slack id for a removed member: %s",
                         type(err).__name__)
                continue
            found.add(str(user.get("id") or ""))
    except Exception:  # noqa: BLE001
        log.warning("slack access: Slack ids of a removed member not found", exc_info=True)
    return found - {""}


def _was_removed(client: Any, user_id: str, *, db_path: Optional[str] = None) -> bool:
    """Is this the Slack account of somebody an admin removed? Slack is asked
    for the address only when anybody was ever removed. A database that cannot
    be read counts as yes. Their Slack id is asked for first, so a new address
    there changes nothing. An address Slack does not tell counts as no: with a
    scope missing it would otherwise be a no for everybody on the allowlist."""
    from neo.core import removed_members
    path = db_path or _db_path()
    try:
        if not removed_members.anybody(path):
            return False
        t = time.time()
        hit = _email_cache.get(user_id)
        if not hit or t - hit[0] >= MEMBER_TTL_SEC:
            try:
                user = client.users_info(user=user_id).get("user") or {}
                email = ((user.get("profile") or {}).get("email") or "").strip().lower()
            except Exception as e:  # noqa: BLE001
                log.warning("slack access: cannot tell whether %s was removed: %s",
                            user_id, type(e).__name__)
                return removed_members.slack_refused(path, user_id, "")
            if not email:
                log.warning("slack access: cannot tell whether %s was removed: "
                            "Slack gave no email", user_id)
                return removed_members.slack_refused(path, user_id, "")
            hit = _email_cache[user_id] = (t, email)
        if removed_members.slack_refused(path, user_id, hit[1]):
            return True
        if not removed_members.refused(path, hit[1]):
            return False
        try:
            removed_members.learn_slack_id(path, user_id, hit[1])
        except Exception as e:  # noqa: BLE001 - refused all the same
            log.warning("slack access: a removed person's Slack id was not kept: %s",
                        type(e).__name__)
        return True
    except sqlite3.Error as e:
        log.error("slack access: the list of removed people is unreadable: %s", e)
        return True


def decide(client: Any, user_id: str, *, event: Optional[dict] = None,
           allowlist: Optional[set] = None, db_path: Optional[str] = None,
           owners: Optional[set] = None) -> tuple[bool, str]:
    """(allowed, reason)."""
    if not user_id:
        return False, "no user id"
    allow = explicit_allowlist() if allowlist is None else allowlist
    if allow and user_id not in allow:
        return False, "not on the allowlist"
    by = ("allowlist" if allow else "allow-all" if allow_all() else
          "owner" if user_id in (owner_ids() if owners is None else owners) else "")
    if by:
        return (False, "removed from Neo") if _was_removed(
            client, user_id, db_path=db_path) else (True, by)
    if client is None:
        return False, "no client"
    ok, why = is_org_member(client, user_id, event=event, db_path=db_path)
    return (True, "member") if ok else (False, why)


def maybe_notice(client: Any, channel: str, user_id: str, reason: str, *,
                 now: Optional[float] = None) -> bool:
    """Send ONE short explanation to a denied person who is a real Neo member
    (so only the allowlist kept them out). Rate limited per user and overall.
    True when a message was posted."""
    if reason != "not on the allowlist" or not channel or not user_id:
        return False
    t = now if now is not None else time.time()
    if t - _notice_at.get(user_id, 0.0) < NOTICE_PER_USER_SEC:
        return False
    _notice_recent[:] = [x for x in _notice_recent if t - x < 3600]
    if len(_notice_recent) >= NOTICE_MAX_PER_HOUR:
        return False
    ok, _why = is_org_member(client, user_id)
    if not ok:
        return False
    try:
        from neo.domain import org_people
        name = org_people.assistant_name() or "Neo"
    except Exception:  # noqa: BLE001
        name = "Neo"
    _notice_at[user_id] = t
    _notice_recent.append(t)
    try:
        # The ONE Slack door (env guard + arming), not a raw client call. The
        # notice answers a verified member, so that member is who arms it.
        from neo.domain.app_plugins.slack import transmit as slack_transmit
        member_email = (_member_cache.get(user_id) or (0, "", ""))[1]
        slack_transmit.post(
            channel=channel,
            text=(f"Hi, you're a member, but an admin has limited who {name} answers "
                  f"in Slack, and you're not on that list yet. Ask your admin to add you."),
            armed_by=member_email or None, payload_ref="slack-access-notice")
        return True
    except Exception as e:  # noqa: BLE001
        log.info("slack access: notice failed: %s", type(e).__name__)
        return False


# ---------------------------------------------------------------------------
# Plain-language status for the setup card / health checks
# ---------------------------------------------------------------------------
def status(*, health: Optional[dict] = None, apps_mod: Any = None,
           db_path: Optional[str] = None) -> dict:
    """{state, ok, message}. States: not_configured, connected_nobody_allowed,
    connected_no_messages, handling, denying. Pure reads."""
    if apps_mod is None:
        from neo.channels.slack import apps as apps_mod  # noqa: PLC0415
    names = apps_mod.usable_names()
    h = health or {}
    if not names:
        return {"state": "not_configured", "ok": False,
                "message": "Slack isn't connected yet: save the bot token (xoxb-) and "
                           "app-level token (xapp-) on the Slack app card."}
    allow = explicit_allowlist()
    if allow:
        who = len(allow)
    elif allow_all():
        who = -1
    else:
        who = len(owner_ids())
        path = db_path
        try:
            path = path or _db_path()
            if os.path.exists(path):
                c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
                try:
                    who += c.execute("SELECT count(*) FROM users").fetchone()[0]
                finally:
                    c.close()
        except Exception:  # noqa: BLE001
            pass
    if who == 0:
        return {"state": "connected_nobody_allowed", "ok": False,
                "message": "Slack is connected but nobody is allowed to talk to it: no Neo "
                           "members exist yet and no allowlist is set."}
    if h.get("denied") and h.get("last_denied_at", 0) > h.get("last_handled_at", 0):
        return {"state": "denying", "ok": False,
                "message": "Slack is connected but recent messages were denied: check that "
                           "the sender's Slack email matches an active Neo member (or the "
                           "allowlist)."}
    if not h.get("handled"):
        return {"state": "connected_no_messages", "ok": True,
                "message": "Slack is connected; no messages handled yet. Send the bot a "
                           "direct message to test it."}
    return {"state": "handling", "ok": True, "message": "Slack is connected and handling messages."}
