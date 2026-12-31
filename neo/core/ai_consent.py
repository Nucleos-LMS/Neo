"""Permission before anything goes to an outside AI company.

One row per person: which AI companies they were shown, and which of those
they agreed to. Nothing they write, say or connect is sent to a company they
have not agreed to. No row means they have not been asked yet, which is a no.

  * WHICH companies are listed comes from what is really connected on this
    server for this person (:func:`configured`), never from a fixed list.
  * WHAT they are called comes from the org setting ``ai_company_names``.
  * The answer is written only by the person, in their own browser
    (neo/web/routes/ai_consent.py). It is NOT a user setting, because Neo
    working for somebody can write their settings.

Where it is enforced: ``spawn_options.auth_env`` (every Claude call),
``providers.credential`` and ``engines._engine_auth`` (every other model),
the voice routes, and the start of a phone call. A store that cannot be read
is a no.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any, Iterable, Optional

from neo.core.db_telemetry import connect as _db_connect

log = logging.getLogger("neo.ai_consent")

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_consent (
    user_email TEXT PRIMARY KEY,      -- canonical lowercased users.email
    agreed     TEXT NOT NULL,         -- JSON list of services
    shown      TEXT NOT NULL,         -- JSON list of services they were asked about
    updated_at INTEGER NOT NULL
);
"""

ANTHROPIC = "anthropic"
HEARING = "deepgram"        # turns speech into text
SPEAKING = "elevenlabs"     # reads replies aloud
VOICE = (HEARING, SPEAKING)

# What is sent, by the part a service plays (not by company).
SENDS_TEXT = ("What you write to Neo, files you add, and what Neo reads for you "
              "from services you connect, so it can answer.")
SENDS_RELAY = SENDS_TEXT + " It passes this on to the maker of the model you pick."
SENDS_VOICE = "The sound of your voice, so it can be turned into text."
SENDS_REPLY = "The words Neo reads aloud to you."

BLOCK_STATE = "ai_permission"
SETTINGS_LINK = "[Settings > General > AI companies](/app/settings/general)"


class Unreadable(RuntimeError):
    """The answers could not be read. Callers treat it as a no."""


def _path(db: Any):
    from neo.core import org_config
    return org_config._db_path(db)


def _canonical(email: Optional[str], db: Any = None) -> str:
    """The address of the person's own row (a second address they sign in or
    write from is the same person)."""
    e = (email or "").strip().lower()
    getter = getattr(getattr(db, "_base", None) or db, "get_user", None)
    if e and getter is not None:
        try:
            row = getter(e)
            if isinstance(row, dict) and row.get("email"):
                return str(row["email"]).strip().lower()
        except Exception:  # noqa: BLE001 - keep the address as given
            pass
    return e


def _list(raw: Any) -> list[str]:
    v = json.loads(raw or "[]")
    return [str(s) for s in v] if isinstance(v, list) else []


def answer(email: Optional[str], *, db: Any = None) -> Optional[dict]:
    """``{"agreed": [...], "shown": [...], "at": epoch}`` or None when this
    person has not been asked. Raises :class:`Unreadable`."""
    who = _canonical(email, db)
    if not who:
        return None
    try:
        c = _db_connect(str(_path(db)), timeout=10)
        try:
            row = c.execute("SELECT agreed, shown, updated_at FROM ai_consent"
                            " WHERE user_email = ?", (who,)).fetchone()
        finally:
            c.close()
        if row is None:
            return None
        return {"agreed": _list(row[0]), "shown": _list(row[1]), "at": int(row[2])}
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return None                      # nobody has been asked yet
        raise Unreadable(type(e).__name__) from e
    except Exception as e:  # noqa: BLE001
        raise Unreadable(type(e).__name__) from e


def allows(email: Optional[str], service: str, *, db: Any = None) -> bool:
    """Has this person agreed to ``service``? Any doubt is a no."""
    try:
        a = answer(email, db=db)
    except Unreadable as e:
        log.error("AI permission could not be read: %s", e)
        return False
    return bool(a) and service in a["agreed"]


def names(*, db: Any = None) -> dict[str, str]:
    from neo.core import org_config
    try:
        m = json.loads(org_config.get("ai_company_names", db=db) or "{}")
        return {str(k): str(v).strip() for k, v in m.items() if str(v).strip()}
    except Exception:  # noqa: BLE001 - a broken map shows service names
        return {}


def name(service: str, *, db: Any = None) -> str:
    return names(db=db).get(service) or service


def claude_connected(email: Optional[str], db: Any) -> bool:
    """Would Claude be used for this person: their own seat (a resting one
    counts), or this server's key where the rules let them use it."""
    from neo.core import personal_accounts, spawn_options as so
    base = so._base_store(db)
    who = _canonical(email, db)
    try:
        if (getattr(base, "seat_status")(who) or {}).get("connected"):
            return True
    except Exception:  # noqa: BLE001 - no seat support in this store
        pass
    if not so.org_api_key_source() or so.billing_policy(db) == so.POLICY_SEAT_ONLY:
        return False
    try:
        return not personal_accounts.is_personal(who, base)
    except Exception:  # noqa: BLE001
        return False


def configured(email: Optional[str], *, db: Any = None) -> list[dict]:
    """The AI companies really connected for this person, in a fixed order:
    ``[{"service", "name", "sends"}]``."""
    from neo.core import providers
    who = _canonical(email, db)
    found: list[tuple[str, str]] = []
    if who and claude_connected(who, db):
        found.append((ANTHROPIC, SENDS_TEXT))
    for service in providers.PROVIDERS:
        if service == ANTHROPIC:
            continue
        try:
            if providers._api_key(service, who):
                found.append((service, SENDS_RELAY if service == "openrouter" else SENDS_TEXT))
        except Exception:  # noqa: BLE001 - one unreadable key hides one row
            log.warning("could not tell whether %s is connected", service)
    from neo.web import transcribe, tts  # lazy: the voice keys live there
    if transcribe._deepgram_key():
        found.append((HEARING, SENDS_VOICE))
    if tts._eleven_key():
        found.append((SPEAKING, SENDS_REPLY))
    known = names(db=db)
    return [{"service": s, "name": known.get(s) or s, "sends": what} for s, what in found]


def state(email: Optional[str], *, db: Any = None) -> dict:
    """What the page and Settings show. ``ask`` is True when the person should
    be stopped and asked: never answered, or they use AI and a company was
    added since. Somebody who said no to everything is left alone."""
    rows = configured(email, db=db)
    a = answer(email, db=db)
    agreed, shown = (a["agreed"], a["shown"]) if a else ([], [])
    new = [r["service"] for r in rows if r["service"] not in shown]
    return {
        "companies": [{**r, "agreed": r["service"] in agreed,
                       "new": r["service"] in new} for r in rows],
        "answered": a is not None,
        "answered_at": a["at"] if a else None,
        "ask": bool(new) and (a is None or bool(agreed)),
    }


def record(email: str, agreed: Iterable[str], shown: Iterable[str], *,
           db: Any = None) -> dict:
    """Store the person's answer about the companies they were ``shown``.
    Only companies both shown and really connected can be agreed to; an
    earlier answer about a company not on this page is kept."""
    who = _canonical(email, db)
    if not who:
        raise ValueError("no person")
    real = {r["service"] for r in configured(who, db=db)}
    seen_now = set(shown) & real
    yes_now = set(agreed) & seen_now
    c = _db_connect(str(_path(db)), timeout=10)
    try:
        c.executescript(SCHEMA)
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT agreed, shown FROM ai_consent WHERE user_email = ?",
                        (who,)).fetchone()
        old_yes, old_seen = (set(_list(row[0])), set(_list(row[1]))) if row else (set(), set())
        yes = sorted((old_yes - seen_now) | yes_now)
        seen = sorted(old_seen | seen_now)
        c.execute(
            "INSERT INTO ai_consent (user_email, agreed, shown, updated_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT(user_email) DO UPDATE SET"
            " agreed=excluded.agreed, shown=excluded.shown, updated_at=excluded.updated_at",
            (who, json.dumps(yes), json.dumps(seen), int(time.time())))
        c.commit()
    finally:
        c.close()
    return state(who, db=db)


def message(service: str, *, db: Any = None) -> str:
    """What a person reads instead of an answer."""
    return (f"I haven't sent this anywhere. Neo needs your permission before it "
            f"shares anything with {name(service, db=db)}. Open Neo and choose in "
            f"{SETTINGS_LINK}. The rest of the app works without it.")


def block(email: Optional[str], service: str = ANTHROPIC, *,
          db: Any = None) -> Optional[dict]:
    """The readable stop for a turn, or None when it may run. Same shape as
    ``spawn_options.billing_block``. Never raises."""
    if allows(email, service, db=db):
        return None
    return {"state": BLOCK_STATE, "reason": BLOCK_STATE, "resets_at": 0,
            "message": message(service, db=db)}


def allows_requester(email: Optional[str], service: str, *, db: Any = None) -> bool:
    """:func:`allows`, where no address means the primary user (the rule
    ``providers._api_key`` uses for whose key it is)."""
    if not (email or "").strip():
        from neo.core import org_config
        try:
            email = org_config.primary_user_email(db=db)
        except Exception:  # noqa: BLE001
            email = ""
    return allows(email, service, db=db)
