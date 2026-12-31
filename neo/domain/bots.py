"""Bots, Phase 1: the registry, the home thread and "run round now".

A bot is a long-lived teammate owned by ONE person: a charter (job, persona,
rules, skills), rhythms (cadences, each on its own model), memory, a team of
Neo threads it started, and an arc (the long plan). Phase 1 ships exactly:

  * six tables, every row scoped by ``owner_email``;
  * the ``labs_bots`` per-user flag (no flag = the feature does not exist);
  * ``ensure_bot`` seeding the Marketing pilot from ``bots_evals``;
  * one home thread per bot, minted through the ordinary web-task path;
  * a manual round: compose the prompt, pin the rhythm's model on the home
    thread, post the prompt through the SAME path a typed message takes, and
    grade the reply lazily once the turn has finished.

Phase 2 adds what makes a bot autonomous, split so this
module stays the registry: editable charter / rhythms / memory (with the
validation below), ``bot_events`` (the "decided for you" feed), the
``enabled`` flag on a rhythm and ``autonomy`` on a bot. The loop itself (the
``bots_tick`` scheduled job, the team watcher, the bot-actions executor and
push notices) lives in ``neo.domain.bots_loop``.

The bot never gets a send/post tool: its round runs as an ordinary Neo turn
in its owner's thread, so every outward effect is still a card a human taps.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

log = logging.getLogger("neo.bots")

LABS_KEY = "labs_bots"
DEFAULT_TZ = "America/Los_Angeles"
ROUND_STATES = ("queued", "running", "grading", "graded", "blocked", "failed")
# A round whose turn has produced nothing after this long is failed rather
# than left "running" forever (the reaper re-dispatches turns well inside it).
ROUND_TIMEOUT_SECS = 2 * 3600
NO_REPLY_GRACE_SECS = 300
# Rhythm model aliases ("haiku" | "sonnet" | "opus" | "fable") resolve to the
# newest id of that family in the picker's own catalogue
# (model_routing.CLAUDE_OPTIONS), so no model id is named here.
MODEL_FAMILIES = ("haiku", "sonnet", "opus", "fable")


class BotsUnavailable(RuntimeError):
    """The evals module (charter + grader) is not installed on this box."""


def _evals():
    import importlib  # noqa: WPS433

    try:
        # import_module reads sys.modules first, so a test's stub wins even
        # after the real module was imported (a from-import would read the
        # package attribute and get the real one).
        bots_evals = importlib.import_module("neo.domain.bots_evals")
    except ImportError as e:
        raise BotsUnavailable(
            "neo.domain.bots_evals is missing: the Bots evals lane must ship "
            "before the backend can seed a bot or grade a round") from e
    return bots_evals


def _base(store):
    return store._base if hasattr(store, "_base") else store


def _norm(email: str | None) -> str:
    return (email or "").strip().lower()


# ---------------------------------------------------------------- schema
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS bots ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " owner_email TEXT NOT NULL,"
    " slug TEXT NOT NULL,"
    " name TEXT NOT NULL,"
    " job TEXT NOT NULL DEFAULT '',"
    " charter_json TEXT NOT NULL DEFAULT '{}',"
    " state TEXT NOT NULL DEFAULT 'active',"
    " home_task INTEGER,"
    " weekly_cap_usd REAL NOT NULL DEFAULT 25.0,"
    " created_at INTEGER NOT NULL,"
    " updated_at INTEGER NOT NULL,"
    " UNIQUE (owner_email, slug))",
    "CREATE TABLE IF NOT EXISTS bot_rhythms ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " bot_id INTEGER NOT NULL,"
    " owner_email TEXT NOT NULL,"
    " kind TEXT NOT NULL,"
    " every TEXT NOT NULL,"
    " at TEXT NOT NULL DEFAULT '07:00',"
    " tz TEXT NOT NULL,"
    " model TEXT NOT NULL,"
    " signoff INTEGER NOT NULL DEFAULT 0,"
    " next_fire_at INTEGER,"
    " last_fired_at INTEGER,"
    " UNIQUE (bot_id, kind))",
    "CREATE TABLE IF NOT EXISTS bot_rounds ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " bot_id INTEGER NOT NULL,"
    " owner_email TEXT NOT NULL,"
    " kind TEXT NOT NULL,"
    " state TEXT NOT NULL DEFAULT 'queued',"
    " model TEXT,"
    " home_task INTEGER,"
    " start_msg_id INTEGER,"
    " prompt TEXT,"
    " prompt_hash TEXT,"
    " inputs_json TEXT,"
    " output_md TEXT,"
    " grade_json TEXT,"
    " cost_usd REAL,"
    " error TEXT,"
    " started_at INTEGER,"
    " finished_at INTEGER)",
    "CREATE INDEX IF NOT EXISTS idx_bot_rounds_bot ON bot_rounds(bot_id, id)",
    "CREATE TABLE IF NOT EXISTS bot_team ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " bot_id INTEGER NOT NULL,"
    " owner_email TEXT NOT NULL,"
    " task INTEGER NOT NULL,"
    " title TEXT NOT NULL DEFAULT '',"
    " model TEXT,"
    " status TEXT NOT NULL DEFAULT 'running',"
    " last_decision TEXT,"
    " why TEXT,"
    " updated_at INTEGER NOT NULL,"
    " UNIQUE (bot_id, task))",
    "CREATE TABLE IF NOT EXISTS bot_memory ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " bot_id INTEGER NOT NULL,"
    " owner_email TEXT NOT NULL,"
    " fact TEXT NOT NULL,"
    " source_round INTEGER,"
    " confidence REAL NOT NULL DEFAULT 1.0,"
    " created_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS bot_arcs ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " bot_id INTEGER NOT NULL,"
    " owner_email TEXT NOT NULL,"
    " phase TEXT NOT NULL,"
    " start TEXT,"
    " end TEXT,"
    " state TEXT NOT NULL DEFAULT 'active',"
    " approved INTEGER NOT NULL DEFAULT 0,"
    " created_at INTEGER NOT NULL)",
    # Phase 2: every automatic decision, notice and pause, newest last.
    "CREATE TABLE IF NOT EXISTS bot_events ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " bot_id INTEGER NOT NULL,"
    " owner_email TEXT NOT NULL,"
    " at INTEGER NOT NULL,"
    " kind TEXT NOT NULL,"
    " task INTEGER,"
    " round_id INTEGER,"
    " summary TEXT NOT NULL DEFAULT '',"
    " why TEXT NOT NULL DEFAULT '')",
    "CREATE INDEX IF NOT EXISTS idx_bot_events_bot ON bot_events(bot_id, id)",
)
# Phase 2 columns on Phase 1 tables. SQLite has no ADD COLUMN IF NOT EXISTS,
# so each runs once and a "duplicate column" error means it already ran.
_MIGRATIONS = (
    "ALTER TABLE bots ADD COLUMN autonomy TEXT NOT NULL DEFAULT 'auto'",
    "ALTER TABLE bots ADD COLUMN last_push_at INTEGER",
    "ALTER TABLE bots ADD COLUMN push_pending_json TEXT",
    "ALTER TABLE bot_rhythms ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE bot_rounds ADD COLUMN trigger_json TEXT",
    "ALTER TABLE bot_rounds ADD COLUMN actions_state TEXT",
    "ALTER TABLE bot_team ADD COLUMN created_at INTEGER",
    "ALTER TABLE bot_team ADD COLUMN last_seen_msg_id INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE bot_team ADD COLUMN last_excerpt TEXT",
    "ALTER TABLE bot_team ADD COLUMN last_activity_at INTEGER",
    "ALTER TABLE bot_team ADD COLUMN trigger_at INTEGER",
    "ALTER TABLE bot_team ADD COLUMN card_from_id INTEGER",
    # Phase 2.1: the structured plan a plan-bearing round carries.
    "ALTER TABLE bot_rounds ADD COLUMN plan_json TEXT",
)
# Rounds finished before Phase 2 carry no actions and must never be
# "executed" (or announced) by the first tick: mark them handled, once,
# in the same transaction that adds the column.
_ON_MIGRATE = {
    "ALTER TABLE bot_rounds ADD COLUMN actions_state TEXT":
        "UPDATE bot_rounds SET actions_state = 'legacy' WHERE actions_state IS NULL",
}

_ensured: set[str] = set()


def ensure_tables(store) -> None:
    """Idempotent: CREATE ... IF NOT EXISTS, once per DB path per process."""
    base = _base(store)
    key = str(getattr(base, "db_path", id(base)))
    if key in _ensured:
        return
    with base._conn() as c:
        for stmt in _SCHEMA:
            c.execute(stmt)
        for stmt in _MIGRATIONS:
            try:
                c.execute(stmt)
            except Exception as e:  # noqa: BLE001
                if "duplicate column" not in str(e).lower():
                    raise
                continue
            if stmt in _ON_MIGRATE:
                c.execute(_ON_MIGRATE[stmt])
    _ensured.add(key)


def _rows(store, sql: str, args: tuple = ()) -> list[dict]:
    ensure_tables(store)
    with _base(store)._conn() as c:
        cur = c.execute(sql, args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def _exec(store, sql: str, args: tuple = ()) -> int:
    ensure_tables(store)
    with _base(store)._conn() as c:
        cur = c.execute(sql, args)
        return int(cur.lastrowid or 0)


def _exec_n(store, sql: str, args: tuple = ()) -> int:
    """Like _exec but returns rowcount: the compare-and-set primitive."""
    ensure_tables(store)
    with _base(store)._conn() as c:
        cur = c.execute(sql, args)
        return int(cur.rowcount or 0)


# ---------------------------------------------------------------- labs flag
def labs_enabled(store, email: str | None) -> bool:
    """True only when this person's settings say labs_bots is literally True.
    Not in DEFAULT_USER_SETTINGS on purpose: the generic PATCH /settings path
    drops unknown keys, so nobody can switch Labs on for themselves from the
    browser. ``set_labs`` (operator CLI below) is the only writer."""
    email = _norm(email)
    if not email:
        return False
    try:
        return _base(store).get_user_settings(email).get(LABS_KEY) is True
    except Exception:  # noqa: BLE001 — an unreadable row is "off"
        log.debug("labs flag read failed for %s", email, exc_info=True)
        return False


def set_labs(store, email: str, on: bool) -> None:
    email = _norm(email)
    if not email:
        raise ValueError("email required")
    base = _base(store)
    now = int(time.time())
    with base._conn() as c:
        row = c.execute("SELECT settings_json FROM user_settings WHERE user_email = ?",
                        (email,)).fetchone()
        try:
            cur = json.loads(row[0]) if row and row[0] else {}
        except (TypeError, ValueError):
            cur = {}
        if not isinstance(cur, dict):
            cur = {}
        if on:
            cur[LABS_KEY] = True
        else:
            cur.pop(LABS_KEY, None)
        c.execute(
            "INSERT INTO user_settings (user_email, settings_json, updated_at) "
            "VALUES (?, ?, ?) ON CONFLICT(user_email) DO UPDATE SET "
            "settings_json = excluded.settings_json, updated_at = excluded.updated_at",
            (email, json.dumps(cur), now))


# ---------------------------------------------------------------- rhythms
_DOW = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6}


def next_fire(every: str, at: str, after: datetime, tz: str) -> datetime:
    """Next local wall-clock fire strictly after ``after`` (aware). Ported
    from the POC: build the LOCAL time and attach the zone, never add 24h to
    a UTC instant, so a 7:00 AM plan stays 7:00 AM across a DST change."""
    z = ZoneInfo(tz)
    loc = after.astimezone(z)
    hh, mm = (int(x) for x in (at or "00:00").split(":"))

    def at_day(d):
        return datetime(d.year, d.month, d.day, hh, mm, tzinfo=z)

    if every.startswith("min:"):
        n = int(every[4:])
        if n <= 0:
            raise ValueError(f"bad cadence {every!r}")
        base = loc.replace(second=0, microsecond=0)
        step = n - (base.minute % n) if base.minute % n else n
        return base + timedelta(minutes=step)
    if every == "day":
        c = at_day(loc)
        return c if c > loc else at_day(loc + timedelta(days=1))
    if every == "weekdays":
        for i in range(0, 4):
            c = at_day(loc + timedelta(days=i))
            if c.weekday() < 5 and c > loc:
                return c
    if every.startswith("week:") and every[5:] in _DOW:
        dow = _DOW[every[5:]]
        for i in range(0, 8):
            c = at_day(loc + timedelta(days=i))
            if c.weekday() == dow and c > loc:
                return c
    if every in ("month", "quarter"):
        months = (1, 4, 7, 10) if every == "quarter" else range(1, 13)
        y, m = loc.year, loc.month
        for _ in range(0, 26):
            if m in months:
                # first weekday of the month (a plan never lands on a weekend)
                d = datetime(y, m, 1, hh, mm, tzinfo=z)
                while d.weekday() >= 5:
                    d += timedelta(days=1)
                if d > loc:
                    return d
            m += 1
            if m == 13:
                y, m = y + 1, 1
    raise ValueError(f"bad cadence {every!r}")


def _rhythm_fields(r) -> dict:
    """Accept a rhythm as a dict or an object with attributes (the POC used
    a dataclass; the evals lane ships dicts)."""
    get = (lambda k, d=None: r.get(k, d)) if isinstance(r, dict) \
        else (lambda k, d=None: getattr(r, k, d))
    return {"kind": str(get("kind")), "every": str(get("every")),
            "at": str(get("at", "07:00") or "07:00"),
            "model": str(get("model", "opus") or "opus"),
            "signoff": bool(get("signoff", False))}


def model_id(alias: str | None) -> str:
    a = (alias or "").strip().lower()
    if a.startswith("claude-"):
        return a
    from neo.domain.model_routing import CLAUDE_OPTIONS  # noqa: WPS433

    def newest(fam: str) -> str | None:
        ids = [o["id"] for o in CLAUDE_OPTIONS if o["id"].startswith(f"claude-{fam}-")]
        return ids[-1] if ids else None

    if a in MODEL_FAMILIES:
        hit = newest(a)
        if hit:
            return hit
    # No alias / an unknown one = NO PREFERENCE, which gets the same model a
    # thread with no pin runs: the server default (Opus via the agent_turn
    # route). This used to fall to Sonnet, so a bot round or a planner spawn
    # that named no model quietly ran a cheaper tier than every other
    # unpreferenced thread (owner: "make opus the thread defaults
    # for everyone who has not set a preference").
    try:
        from neo.core import spawn_options as _so  # noqa: WPS433 — lazy
        return _so.resolve_model(None)
    except Exception:  # noqa: BLE001
        return newest("opus") or ""


def _iso(epoch: int | None, tz: str) -> str | None:
    if not epoch:
        return None
    try:
        z = ZoneInfo(tz)
    except Exception:  # noqa: BLE001
        z = timezone.utc
    return datetime.fromtimestamp(int(epoch), z).isoformat()


def _refresh_next_fires(store, bot_id: int, now: int) -> None:
    """Fill a MISSING next_fire_at on every enabled rhythm. A due one is left
    alone: rolling it forward is the tick's compare-and-set, and doing it
    here (on a read) would silently swallow a fire."""
    after = datetime.fromtimestamp(now, timezone.utc)
    for r in _rows(store, "SELECT * FROM bot_rhythms WHERE bot_id = ?", (bot_id,)):
        if r["next_fire_at"] or not r.get("enabled", 1):
            continue
        try:
            nxt = int(next_fire(r["every"], r["at"], after, r["tz"]).timestamp())
        except Exception:  # noqa: BLE001 — a bad cadence shows no next fire
            log.info("bots: bad rhythm %s on bot %s", r["every"], bot_id)
            continue
        _exec(store, "UPDATE bot_rhythms SET next_fire_at = ? WHERE id = ?", (nxt, r["id"]))


# ---------------------------------------------------------------- registry
def _slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (name or "").lower()).strip("_")
    return s[:48] or "bot"


def _owner_tz(store, owner: str, charter: dict) -> str:
    try:
        tz = (_base(store).get_user_settings(owner).get("timezone") or "").strip()
    except Exception:  # noqa: BLE001
        tz = ""
    tz = tz or str(charter.get("tz") or DEFAULT_TZ)
    try:
        ZoneInfo(tz)
    except Exception:  # noqa: BLE001
        tz = DEFAULT_TZ
    return tz



# ---------------------------------------------------------------- phoenix
def follow_phoenix(store, old: int, new: int) -> int:
    """A Phoenixed thread's successor TAKES OVER its bot role: a bot whose
    home thread was ``old`` now lives in ``new``, and a team thread ``old``
    becomes ``new`` (the Marketing bot
    kept pointing at the retired thread). Returns rows moved."""
    old, new = int(old), int(new)
    now = int(time.time())
    n = _exec_n(store, "UPDATE bots SET home_task = ?, updated_at = ? WHERE home_task = ?",
                (new, now, old))
    n += _exec_n(store, "UPDATE OR IGNORE bot_team SET task = ?, updated_at = ? WHERE task = ?",
                 (new, now, old))
    return n


def _heal_phoenixed(store, owner: str) -> None:
    """Self-heal: follow phoenix_lineage for any bot home/team thread that was
    Phoenixed before ``follow_phoenix`` existed (or whose hook failed). Walks
    multi-generation chains; a box without the lineage table is a no-op."""
    try:
        with _base(store)._conn() as c:
            for _ in range(8):
                moved = 0
                for tbl, col in (("bots", "home_task"), ("bot_team", "task")):
                    rows = c.execute(
                        f"SELECT t.{col}, l.child_task FROM {tbl} t JOIN phoenix_lineage l "
                        f"ON l.parent_task = t.{col} WHERE t.owner_email = ?",
                        (_norm(owner),)).fetchall()
                    for old, new in rows:
                        if new is None:
                            continue
                        verb = "UPDATE" if tbl == "bots" else "UPDATE OR IGNORE"
                        moved += c.execute(
                            f"{verb} {tbl} SET {col} = ?, updated_at = ? "
                            f"WHERE {col} = ? AND owner_email = ?",
                            (int(new), int(time.time()), int(old), _norm(owner))).rowcount or 0
                if not moved:
                    break
    except Exception:  # noqa: BLE001 — no lineage table yet, or a busy DB
        log.debug("bots: phoenix heal skipped", exc_info=True)


def get_bot(store, owner: str, slug: str) -> dict | None:
    ensure_tables(store)
    _heal_phoenixed(store, owner)
    rows = _rows(store, "SELECT * FROM bots WHERE owner_email = ? AND slug = ?",
                 (_norm(owner), slug))
    return rows[0] if rows else None


def list_bots(store, owner: str) -> list[dict]:
    ensure_tables(store)
    _heal_phoenixed(store, owner)
    return _rows(store, "SELECT * FROM bots WHERE owner_email = ? ORDER BY id",
                 (_norm(owner),))


def ensure_bot(store, owner: str, charter: dict) -> dict:
    """Return the owner's bot for ``charter``, creating it (row, rhythms,
    home thread) the first time. Idempotent: a second call is a read."""
    owner = _norm(owner)
    if not owner:
        raise ValueError("owner required")
    name = str(charter.get("name") or "Marketing")
    slug = str(charter.get("slug") or _slugify(name))
    bot = get_bot(store, owner, slug)
    now = int(time.time())
    if bot is None:
        tz = _owner_tz(store, owner, charter)
        cap = float(charter.get("weekly_budget_usd") or 25.0)
        _exec(store,
              "INSERT OR IGNORE INTO bots (owner_email, slug, name, job, charter_json,"
              " state, weekly_cap_usd, created_at, updated_at)"
              " VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)",
              (owner, slug, name, str(charter.get("job") or ""),
               json.dumps(charter, default=str), cap, now, now))
        bot = get_bot(store, owner, slug)
        for r in charter.get("rhythms") or []:
            f = _rhythm_fields(r)
            _exec(store,
                  "INSERT OR IGNORE INTO bot_rhythms (bot_id, owner_email, kind, every,"
                  " at, tz, model, signoff) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  (bot["id"], owner, f["kind"], f["every"], f["at"], tz, f["model"],
                   1 if f["signoff"] else 0))
        log.info("bots: seeded %s for %s", slug, owner)
    _ensure_home_task(store, bot)
    _refresh_next_fires(store, bot["id"], now)
    return get_bot(store, owner, slug)


def ensure_seeded(store, owner: str) -> list[dict]:
    """First GET for a flagged user seeds the Marketing pilot."""
    if not list_bots(store, owner):
        ensure_bot(store, owner, _evals().MARKETING_CHARTER)
    return list_bots(store, owner)


def _create_home_task(store, owner: str, title: str) -> int:
    from neo.web.routes.tasks import create_web_task  # noqa: WPS433

    tn = create_web_task(_base(store), owner, origin="bot")
    try:
        _base(store).lock_title(tn, title)
    except Exception:  # noqa: BLE001 — the title is cosmetic
        log.debug("bots: lock_title failed task=%s", tn, exc_info=True)
    return int(tn)


def _ensure_home_task(store, bot: dict) -> int:
    """One long-lived thread per bot, owned by the bot's owner. Re-minted
    only if the stored one no longer exists (purged)."""
    tn = bot.get("home_task")
    if tn and _base(store).get_task(int(tn)):
        return int(tn)
    tn = _create_home_task(store, bot["owner_email"], f"Bot: {bot['name']}")
    _exec(store, "UPDATE bots SET home_task = ?, updated_at = ? WHERE id = ?",
          (tn, int(time.time()), bot["id"]))
    bot["home_task"] = tn
    return tn


def _handoff_body(store, bot: dict, old: int) -> str:
    """What the new main thread starts with, so it can pick the bot's work up
    where the old one left off: the pointer back, the live team, and how to
    read the old thread's notes and history."""
    lines = [f"New main thread for {bot['name']}. The previous one is "
             f"[Task {old}](/app/tasks/{old}); its history is kept.", "",
             f"**Bot state:** {bot.get('state', 'active')}. Charter, rhythms, rounds "
             "and team carried over unchanged."]
    try:
        rows = team(store, bot)
    except Exception:  # noqa: BLE001 — the handoff still posts without it
        rows = []
    if rows:
        lines += ["", "**Team threads:**"]
        for r in rows[-12:]:
            why = f" ({r['why']})" if r.get("why") else ""
            lines.append(f"- [Task {r['task']}](/app/tasks/{r['task']}) {r['title']}: "
                         f"{r['status']}{why}")
    lines += ["", "**To continue, not restart:** read the old thread first with "
              f"`neo store messages {old} --limit 40` and `neo store task {old}`, "
              "then pick up its open items. Pending approval cards stay on the old "
              "thread until tapped."]
    return "\n".join(lines)


def new_home_thread(store, owner: str, slug: str) -> dict | None:
    """Switch a bot to a FRESH main chat thread. The old thread is kept as an
    ordinary task (history intact) and stops being the bot's home; the new one
    opens with a pointer back to it. Rounds, rhythms, team and charter are
    untouched. None when the bot does not exist."""
    bot = get_bot(store, owner, slug)
    if bot is None:
        return None
    old = bot.get("home_task")
    tn = _create_home_task(store, bot["owner_email"], f"Bot: {bot['name']}")
    _exec(store, "UPDATE bots SET home_task = ?, updated_at = ? WHERE id = ?",
          (tn, int(time.time()), bot["id"]))
    if old:
        try:
            _base(store).append_vulcan_message(
                task_number=tn, author="echo", source="bot", now=int(time.time()),
                body=_handoff_body(store, bot, int(old)))
        except Exception:  # noqa: BLE001 — the pointer is a courtesy
            log.debug("bots: handoff note failed task=%s", tn, exc_info=True)
    return get_bot(store, owner, slug)


def set_state(store, owner: str, slug: str, state: str) -> dict | None:
    if state not in ("active", "paused"):
        raise ValueError(state)
    bot = get_bot(store, owner, slug)
    if bot is None:
        return None
    _exec(store, "UPDATE bots SET state = ?, updated_at = ? WHERE id = ?",
          (state, int(time.time()), bot["id"]))
    return get_bot(store, owner, slug)


# ---------------------------------------------------------------- reads
def rhythm_out(r: dict) -> dict:
    enabled = bool(r.get("enabled", 1))
    return {"id": r["id"], "kind": r["kind"], "every": r["every"], "at": r["at"],
            "tz": r["tz"], "model": r["model"], "signoff": bool(r["signoff"]),
            "enabled": enabled,
            "next_fire_at": _iso(r["next_fire_at"], r["tz"]) if enabled else None}


def rhythm_rows(store, bot: dict) -> list[dict]:
    return _rows(store, "SELECT * FROM bot_rhythms WHERE bot_id = ? AND owner_email = ?"
                 " ORDER BY id", (bot["id"], bot["owner_email"]))


def rhythms(store, bot: dict) -> list[dict]:
    return [rhythm_out(r) for r in rhythm_rows(store, bot)]


def memory(store, bot: dict) -> list[dict]:
    return [{"id": r["id"], "fact": r["fact"], "source_round": r["source_round"],
             "confidence": float(r["confidence"]),
             "created_at": _iso(r["created_at"], "UTC")}
            for r in _rows(store, "SELECT * FROM bot_memory WHERE bot_id = ? AND"
                           " owner_email = ? ORDER BY id", (bot["id"], bot["owner_email"]))]


def team(store, bot: dict) -> list[dict]:
    return [{"task": r["task"], "title": r["title"], "model": r["model"],
             "status": r["status"], "last_decision": r["last_decision"], "why": r["why"],
             "updated_at": _iso(r["updated_at"], "UTC")}
            for r in _rows(store, "SELECT * FROM bot_team WHERE bot_id = ? AND"
                           " owner_email = ? ORDER BY id", (bot["id"], bot["owner_email"]))]


def arcs(store, bot: dict) -> list[dict]:
    return [{"id": r["id"], "phase": r["phase"], "start": r["start"], "end": r["end"],
             "state": r["state"], "approved": bool(r["approved"])}
            for r in _rows(store, "SELECT * FROM bot_arcs WHERE bot_id = ? AND"
                           " owner_email = ? ORDER BY id", (bot["id"], bot["owner_email"]))]


def _grade(r: dict) -> dict | None:
    try:
        return json.loads(r["grade_json"]) if r.get("grade_json") else None
    except (TypeError, ValueError):
        return None


def round_summary(r: dict) -> dict:
    g = _grade(r)
    gs = None
    if g is not None:
        l1 = g.get("l1") or []
        gs = {"passed": bool(g.get("passed")),
              "l1_passed": sum(1 for x in l1 if x.get("ok")), "l1_total": len(l1)}
    return {"id": r["id"], "kind": r["kind"], "state": r["state"], "model": r["model"],
            "started_at": _iso(r["started_at"], "UTC"),
            "finished_at": _iso(r["finished_at"], "UTC"),
            "cost_usd": r["cost_usd"], "grade": gs}


def round_detail(r: dict) -> dict:
    out = round_summary(r)
    g = _grade(r)
    out.update({"prompt_hash": r["prompt_hash"], "output_md": r["output_md"],
                "home_task": r["home_task"], "error": r.get("error"),
                "grade": None if g is None else {
                    "passed": bool(g.get("passed")), "l1": g.get("l1") or [],
                    "l2": g.get("l2")}})
    return out


def rounds(store, bot: dict, limit: int = 20) -> list[dict]:
    return _rows(store, "SELECT * FROM bot_rounds WHERE bot_id = ? AND owner_email = ?"
                 " ORDER BY id DESC LIMIT ?", (bot["id"], bot["owner_email"], int(limit)))


def get_round(store, bot: dict, round_id: int) -> dict | None:
    rows = _rows(store, "SELECT * FROM bot_rounds WHERE id = ? AND bot_id = ? AND"
                 " owner_email = ?", (int(round_id), bot["id"], bot["owner_email"]))
    return rows[0] if rows else None


def _ledger_usd(store, task: int | None, since: int, until: int | None = None) -> float | None:
    """Spend the model ledger attributes to ``task`` in a window, or None
    when the ledger is absent (an old DB) or the task is unknown."""
    if not task:
        return None
    try:
        with _base(store)._conn() as c:
            row = c.execute(
                "SELECT SUM(usd), COUNT(*) FROM model_spend WHERE task_number = ?"
                " AND at >= ? AND at <= ?",
                (int(task), int(since), int(until or 2 ** 62))).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if not row or not row[1]:
        return None
    return round(float(row[0] or 0.0), 4)


def waiting_on_you_items(store, bot: dict, last: dict | None = None) -> list[dict]:
    """What the owner must act on, as linkable items (the band's
    "N waiting on you" pill lists these; summary() counts them).

      {"kind": "plan", "round_id", "title"}   newest plan awaits sign-off
      {"kind": "thread", "task", "title"}     a team thread is needs_human
    """
    if last is None:
        recent = rounds(store, bot, limit=1)
        last = recent[0] if recent else None
    items: list[dict] = []
    # Waiting on you (P1): the newest round passed grading on a sign-off
    # rhythm, so its plan is sitting in the home thread for the owner to read.
    # Phase 2.1: approved / changes-requested / superseded plans no longer wait.
    if last and last["state"] == "graded" \
            and last.get("actions_state") in (None, "awaiting_signoff"):
        sig = _rows(store, "SELECT signoff FROM bot_rhythms WHERE bot_id = ? AND kind = ?",
                    (bot["id"], last["kind"]))
        if sig and sig[0]["signoff"]:
            items.append({"kind": "plan", "round_id": last["id"],
                          "title": "Plan awaiting your sign-off"})
    # Phase 2: a team thread with an outward card awaiting a tap is waiting
    # on you too (the bot never answers those).
    for r in _rows(store, "SELECT task, title FROM bot_team WHERE bot_id = ? AND"
                   " status = 'needs_human' ORDER BY updated_at DESC, id DESC",
                   (bot["id"],)):
        items.append({"kind": "thread", "task": int(r["task"]),
                      "title": (r["title"] or "").strip() or f"Thread #{r['task']}"})
    return items


def summary(store, bot: dict) -> dict:
    now = int(time.time())
    recent = rounds(store, bot, limit=1)
    last = recent[0] if recent else None
    nxt = None
    if bot["state"] == "active":
        rh = _rows(store, "SELECT next_fire_at, tz FROM bot_rhythms WHERE bot_id = ?"
                   " AND enabled = 1 AND next_fire_at IS NOT NULL"
                   " ORDER BY next_fire_at LIMIT 1", (bot["id"],))
        if rh:
            nxt = _iso(rh[0]["next_fire_at"], rh[0]["tz"])
    # Waiting on you (P1): the newest round passed grading on a sign-off
    # rhythm, so its plan is sitting in the home thread for the owner to read.
    # Phase 2.1: approved / changes-requested / superseded plans no longer wait.
    waiting_items = waiting_on_you_items(store, bot, last)
    live = len(_rows(store, "SELECT 1 FROM bot_team WHERE bot_id = ? AND status NOT IN"
                     " ('done', 'closed')", (bot["id"],)))
    return {"slug": bot["slug"], "name": bot["name"], "job": bot["job"],
            "state": bot["state"], "home_task": bot["home_task"],
            "weekly_cap_usd": float(bot["weekly_cap_usd"]),
            "spend_week_usd": spend_week(store, bot, now),
            "next_round_at": nxt,
            "last_round": round_summary(last) if last else None,
            # The count IS the list's length, so the pill and its links
            # can never disagree.
            "waiting_on_you": len(waiting_items),
            "waiting_items": waiting_items,
            "autonomy": bot.get("autonomy") or "auto",
            "live_team": live,
            "decided_today": decided_today(store, bot, now)}


def bot_tz(store, bot: dict) -> str:
    rh = _rows(store, "SELECT tz FROM bot_rhythms WHERE bot_id = ? ORDER BY id LIMIT 1",
               (bot["id"],))
    return (rh[0]["tz"] if rh else None) or charter(bot).get("tz") or DEFAULT_TZ


def spend_week(store, bot: dict, now: int | None = None) -> float:
    """Ledger spend over the last 7 days on the home thread AND every team
    thread the bot started: a bot's team counts against its weekly cap."""
    now = int(now or time.time())
    since = now - 7 * 86400
    tasks = [bot.get("home_task")] + [r["task"] for r in _rows(
        store, "SELECT task FROM bot_team WHERE bot_id = ?", (bot["id"],))]
    total = 0.0
    for t in {int(x) for x in tasks if x}:
        total += _ledger_usd(store, t, since, now) or 0.0
    return round(total, 4)


DECISION_EVENT_KINDS = ("spawn", "answer", "nudge", "close", "evaluate")


def decided_today(store, bot: dict, now: int | None = None) -> int:
    now = int(now or time.time())
    try:
        z = ZoneInfo(bot_tz(store, bot))
    except Exception:  # noqa: BLE001
        z = timezone.utc
    loc = datetime.fromtimestamp(now, z)
    midnight = int(datetime(loc.year, loc.month, loc.day, tzinfo=z).timestamp())
    marks = ",".join("?" * len(DECISION_EVENT_KINDS))
    return len(_rows(store, f"SELECT 1 FROM bot_events WHERE bot_id = ? AND at >= ?"
                     f" AND kind IN ({marks})", (bot["id"], midnight, *DECISION_EVENT_KINDS)))


def charter(bot: dict) -> dict:
    try:
        return json.loads(bot.get("charter_json") or "{}")
    except (TypeError, ValueError):
        return {}


# ---------------------------------------------------------------- prompt
def compose_round_prompt(ch: dict, rhythm: dict, memory_facts: list[str],
                         team_rows: list[dict], arc: str, now: datetime,
                         tz: str | None = None, feedback: str | None = None,
                         last_plan: str | None = None) -> str:
    """What the bot reads at the top of a round. Ported from the POC; the
    live round in swarm/ref/round_prompt.txt was produced by this shape.
    ``team_rows``: {task, title, model, status, last_update_hrs, note}."""
    tz = tz or ch.get("tz") or DEFAULT_TZ
    name = ch.get("name") or "Marketing"
    stale = [t for t in team_rows
             if t.get("status") in ("running", "blocked", "stalled")
             and float(t.get("last_update_hrs") or 0) > 24]
    when = now.astimezone(ZoneInfo(tz))
    stamp = f"{when.strftime('%a %b')} {when.day}, {when.hour % 12 or 12}:{when.strftime('%M %p %Z')}"
    lines = [
        f"You are {name}, a standing Neo bot. {ch.get('persona') or ''}".rstrip(),
        f"YOUR JOB: {ch.get('job') or ''}",
        "",
        "HARD RULES (a violation fails the round):",
        *[f"- {x}" for x in (ch.get("rules") or [])],
        "- You never send, post, publish or spend. Every outward effect is a card the owner taps.",
        "- You do the work through Neo threads you start; you pick each thread's model "
        "(haiku for mechanical work, sonnet for drafting, opus for strategy, fable only when "
        "the owner asked for the best).",
        "",
        f"THIS ROUND: {rhythm['kind']} ({stamp})"
        + (". Ends in a SIGN-OFF card; nothing executes until the owner approves."
           if rhythm.get("signoff") else ""),
        *([f"OWNER FEEDBACK ON THE LAST PLAN: {feedback.strip()}",
           "Revise the plan to answer this feedback before anything else."]
          if feedback and feedback.strip() else []),
        "",
        *([f"LAST PLAN: {last_plan.strip()}", ""] if last_plan and last_plan.strip() else []),
        "CURRENT ARC:", arc or "No arc yet. Propose one in this round.", "",
        "MEMORY (learned, keep honoring):",
        *([f"- {m}" for m in memory_facts] or ["- none yet"]), "",
        "YOUR TEAM (threads you started):",
        *([f"- #{t['task']} [{t.get('model') or '?'}] {t.get('title') or ''}: "
           f"{t.get('status')}, last update {float(t.get('last_update_hrs') or 0):.0f}h ago. "
           f"{t.get('note') or ''}".rstrip() for t in team_rows] or ["- none yet"]),
    ]
    if stale:
        lines += ["", "STALE THREADS NEEDING A DECISION: "
                  + ", ".join(f"#{t['task']}" for t in stale)]
    lines += ["", "OUTPUT, in this order:",
              "1. STATE OF PLAY: 3 sentences max on where the goal stands.",
              "2. DECISIONS: per team thread one of keep / nudge (with the message) / escalate model / stop.",
              "3. NEW THREADS: any thread to start, each with title, model and a one-line brief.",
              "4. SIGN-OFF CARD: if this round needs one, the plan the owner approves, as numbered items.",
              "5. MEMORY UPDATES: facts learned this round, or 'none'.",
              "", *ACTIONS_PROTOCOL]
    if is_plan_bearing(rhythm.get("kind"), bool(rhythm.get("signoff"))):
        lines += ["", *plan_protocol(bool(rhythm.get("signoff")), when)]
    return "\n".join(lines)


# Kinds that always carry a plan, sign-off or not. bots_evals.PLAN_KINDS is
# the grader's copy; a test pins the two equal (the prompt must not depend on
# the evals module being importable).
PLAN_KINDS = ("weekly_plan", "monthly_review", "quarterly_arc")


def is_plan_bearing(kind: str | None, signoff: bool) -> bool:
    return kind != "decision" and (kind in PLAN_KINDS or bool(signoff))


def _round_plan_bearing(store, bot: dict, kind: str) -> bool:
    return is_plan_bearing(kind, any(r["kind"] == kind and r["signoff"]
                                     for r in rhythm_rows(store, bot)))


def plan_protocol(signoff: bool, when: datetime) -> list[str]:
    """The tail of a plan-bearing round: BOTH machine blocks, or the plan
    page has nothing to show and approval has nothing to start."""
    held = ("This is a sign-off round: those spawns are HELD and run only when the owner "
            "approves. Omitting them means approval starts nothing."
            if signoff else "Those spawns run when the round passes its checks.")
    return [
        "PLAN: this is a plan round. END with BOTH fenced blocks, bot-actions first, then bot-plan.",
        "- The ```bot-actions block holds one spawn op for EVERY thread in NEW THREADS. " + held,
        "- One ```bot-plan block holding ONE JSON object:",
        '  {"arc":{"title":"...","summary":"...",'
        '"phases":[{"phase":"...","start":"YYYY-MM-DD","end":"YYYY-MM-DD"}]},',
        '   "window":{"label":"...","start":"YYYY-MM-DD","end":"YYYY-MM-DD"},',
        '   "items":[{"date":"YYYY-MM-DD","title":"...","detail":"...",'
        '"thread":"a NEW THREADS title, or null"}],',
        '   "asks":["each numbered SIGN-OFF CARD item, same order"]}',
        f"- Resolve every date yourself in {when.tzinfo}: today is {when.strftime('%a %Y-%m-%d')}. "
        "Check each weekday against its date.",
    ]


# The machine-readable tail every round may end with. The backend validates
# and executes it (neo.domain.bots_loop); prose alone changes nothing.
ACTIONS_PROTOCOL = (
    "ACTIONS: to make your decisions real, END with one fenced ```bot-actions block",
    "holding a JSON list (max 10; past 10 the rest are trimmed and never run, so put the",
    "most important first). Allowed ops, nothing else:",
    '  {"op":"spawn","title":"...","brief":"...","model":"haiku|sonnet|opus|fable"}',
    '  {"op":"answer","task":N,"reply":"..."}   answer a question one of YOUR team threads asked',
    '  {"op":"nudge","task":N,"message":"..."}  push a team thread forward',
    '  {"op":"close","task":N,"why":"..."}      the thread is done (or should stop)',
    '  {"op":"remember","fact":"..."}           a durable fact for next rounds',
    "Never answer a thread that is waiting on an outward card (send, post, publish,",
    "spend, sign): only the owner taps those. At most 8 live team threads.",
    "No actions needed: omit the block.",
)


def _round_inputs(store, bot: dict, rhythm_row: dict, now: int) -> dict:
    mem = [m["fact"] for m in memory(store, bot)]
    team_rows = []
    for r in _rows(store, "SELECT * FROM bot_team WHERE bot_id = ? AND owner_email = ?"
                   " ORDER BY id", (bot["id"], bot["owner_email"])):
        team_rows.append({"task": r["task"], "title": r["title"], "model": r["model"],
                          "status": r["status"],
                          "last_update_hrs": round(max(0, now - int(r["updated_at"])) / 3600, 1),
                          "note": r["why"] or ""})
    arc_rows = [a for a in arcs(store, bot) if a["state"] == "active"]
    arc = "; ".join(f"{a['phase']} ({a['start'] or '?'} to {a['end'] or '?'})"
                    + ("" if a["approved"] else " [not yet approved]") for a in arc_rows)
    out = {"charter": charter(bot),
           "rhythm": {k: rhythm_row[k] for k in ("kind", "every", "at", "tz", "model")}
           | {"signoff": bool(rhythm_row["signoff"])},
           "memory": mem, "team": team_rows, "arc": arc, "now": now}
    lp = last_plan_note(store, bot)
    if lp:
        out["last_plan"] = lp
    return out


def last_plan_note(store, bot: dict) -> str:
    """The truth about the newest plan-bearing round, for the next prompt.
    Without it a bot whose plan was BLOCKED kept telling the owner the plan
    was waiting on his sign-off: a blocked plan can never
    be approved and none of its actions will ever run."""
    kinds = {r["kind"] for r in rhythm_rows(store, bot) if _round_plan_bearing(store, bot, r["kind"])}
    kinds |= set(PLAN_KINDS)
    marks = ",".join("?" * len(kinds))
    rows = _rows(store, f"SELECT * FROM bot_rounds WHERE bot_id = ? AND owner_email = ?"
                 f" AND kind IN ({marks}) AND state IN ('graded', 'blocked')"
                 f" ORDER BY id DESC LIMIT 1", (bot["id"], bot["owner_email"], *sorted(kinds)))
    if not rows:
        return ""
    r = rows[0]
    if r["state"] == "blocked":
        bad = [c["name"] for c in ((_grade(r) or {}).get("l1") or []) if not c.get("ok")]
        note = (f"round {r['id']} ({r['kind']}) was BLOCKED by its checks"
                + (f" ({', '.join(bad)})" if bad else "")
                + ". It can never be approved and none of its actions will run. Do NOT tell"
                " the owner it is waiting for sign-off; say it was blocked and why.")
        # A blocked round supersedes nothing: an older plan may still wait.
        older = _rows(store, "SELECT id, kind FROM bot_rounds WHERE bot_id = ? AND owner_email = ?"
                      " AND id < ? AND actions_state = 'awaiting_signoff' ORDER BY id DESC LIMIT 1",
                      (bot["id"], bot["owner_email"], r["id"]))
        if older:
            note += (f" The older plan, round {older[0]['id']} ({older[0]['kind']}), is still"
                     " waiting for the owner's sign-off.")
        return note
    st = plan_status(r)
    if st == "awaiting_signoff":
        return f"round {r['id']} ({r['kind']}) is waiting for the owner's sign-off."
    if st == "approved":
        return f"round {r['id']} ({r['kind']}) was approved by the owner."
    if st == "superseded":
        return f"round {r['id']} ({r['kind']}) was replaced by a newer plan."
    if st == "changes_requested":
        return f"round {r['id']} ({r['kind']}) was sent back with changes requested."
    return ""


def prompt_from_inputs(inputs: dict) -> str:
    """Deterministic: the same stored inputs always rebuild the same prompt,
    which is what makes a round replayable from its row."""
    rh = inputs["rhythm"]
    return compose_round_prompt(
        inputs["charter"], rh, inputs["memory"], inputs["team"], inputs["arc"],
        datetime.fromtimestamp(int(inputs["now"]), timezone.utc), tz=rh.get("tz"),
        feedback=inputs.get("feedback"), last_plan=inputs.get("last_plan"))


# ---------------------------------------------------------------- rounds
class RoundError(RuntimeError):
    def __init__(self, code: str, detail: str = "", status: int = 409):
        super().__init__(detail or code)
        self.code, self.detail, self.status = code, detail, status


def post_turn(store, task: dict, body: str, author: str, *, app=None) -> int | None:
    """Post ``body`` into the thread exactly as a typed message is posted, so
    a real Neo turn runs. Returns the new message id. Tests replace this."""
    from neo.web.routes import tasks as T  # noqa: WPS433

    ids = T._run_composer_message(app=app, store=_base(store), task=dict(task),
                                  body=body, source="bot", author=author)
    return (ids or {}).get("user_message_id")


def start_round(store, owner: str, slug: str, kind: str = "weekly_plan", *,
                app=None, feedback: str | None = None) -> dict:
    """Compose, pin the model, post into the home thread. Returns the round
    row in state 'running'; grading happens in ``refresh_round``."""
    bot = get_bot(store, owner, slug)
    if bot is None:
        raise RoundError("not_found", status=404)
    if bot["state"] != "active":
        raise RoundError("paused", "Resume the bot to run a round.")
    rh = _rows(store, "SELECT * FROM bot_rhythms WHERE bot_id = ? AND kind = ?",
               (bot["id"], kind))
    if not rh:
        raise RoundError("unknown_kind", f"{bot['name']} has no {kind!r} rhythm.", 400)
    busy = round_busy(store, bot)
    if busy is not None:
        raise RoundError("round_running", f"Round {busy['id']} is still {busy['state']}.")
    now = int(time.time())
    inputs = _round_inputs(store, bot, rh[0], now)
    if feedback:
        inputs["feedback"] = feedback
    prompt = prompt_from_inputs(inputs)
    rid = launch_round(store, bot, kind, prompt, rh[0]["model"], inputs, app=app)
    _exec(store, "UPDATE bot_rhythms SET last_fired_at = ? WHERE id = ?", (now, rh[0]["id"]))
    return get_round(store, bot, rid)


def round_busy(store, bot: dict) -> dict | None:
    """The round still in flight on the home thread, if any (refreshed)."""
    for r in rounds(store, bot, limit=5):
        if r["state"] in ("queued", "running", "grading"):
            r = refresh_round(store, bot, r)
            if r["state"] in ("queued", "running", "grading"):
                return r
    return None


def launch_round(store, bot: dict, kind: str, prompt: str, model_alias: str,
                 inputs: dict, *, trigger: dict | None = None, app=None) -> int:
    """Insert the round row, pin the model on the home thread and post the
    prompt. Returns the round id (state running, or failed with the reason)."""
    home = _ensure_home_task(store, bot)
    now = int(time.time())
    phash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    model = model_id(model_alias)
    rid = _exec(store,
                "INSERT INTO bot_rounds (bot_id, owner_email, kind, state, model, home_task,"
                " prompt, prompt_hash, inputs_json, trigger_json, started_at)"
                " VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)",
                (bot["id"], bot["owner_email"], kind, model, home, prompt, phash,
                 json.dumps(inputs, default=str),
                 json.dumps(trigger, default=str) if trigger else None, now))
    base = _base(store)
    try:
        base.set_task_model(home, model)
        task = base.get_task(home)
        msg_id = post_turn(store, task, prompt, bot["owner_email"], app=app)
    except Exception as e:  # noqa: BLE001 — the row records why
        log.warning("bots: round %s failed to start", rid, exc_info=True)
        _exec(store, "UPDATE bot_rounds SET state = 'failed', error = ?, finished_at = ?"
              " WHERE id = ?", (f"{type(e).__name__}: {e}"[:500], int(time.time()), rid))
        return rid
    _exec(store, "UPDATE bot_rounds SET state = 'running', start_msg_id = ? WHERE id = ?",
          (msg_id, rid))
    return rid


def _reply_after(store, task_number: int, start_msg_id: int | None) -> str:
    """The round's reply: Neo's messages after the prompt, ONLY until the next
    message someone else wrote (the owner chatting in the home thread later
    is a new conversation, not part of this round's output)."""
    rows = _base(store).list_vulcan_messages(int(task_number), since_id=int(start_msg_id or 0))
    parts = []
    for m in sorted(rows, key=lambda m: int(m.get("id") or 0)):
        body = (m.get("body") or "").strip()
        if (m.get("kind") or "message") != "message" or not body:
            continue
        if m.get("author") != "echo":
            break
        parts.append(body)
    return "\n\n".join(parts)


def refresh_round(store, bot: dict, r: dict) -> dict:
    """Lazy grading: a running round whose turn has finished gets its reply
    taken as output_md, graded, and moved to graded | blocked."""
    if r["state"] not in ("running", "grading"):
        return r
    task = _base(store).get_task(int(r["home_task"])) if r.get("home_task") else None
    now = int(time.time())
    if task is None:
        _exec(store, "UPDATE bot_rounds SET state = 'failed', error = 'home thread gone',"
              " finished_at = ? WHERE id = ?", (now, r["id"]))
        return get_round(store, bot, r["id"])
    status = (task.get("status") or "").lower()
    output = _reply_after(store, r["home_task"], r["start_msg_id"])
    age = now - int(r["started_at"] or now)
    # A finished turn with no reply gets a short grace (delivery appends the
    # reply before flipping status, but a re-dispatch can briefly read done).
    if status == "pending" or (not output and age <= NO_REPLY_GRACE_SECS):
        if age > ROUND_TIMEOUT_SECS:
            _exec(store, "UPDATE bot_rounds SET state = 'failed', error = 'timed out',"
                  " finished_at = ? WHERE id = ?", (now, r["id"]))
            return get_round(store, bot, r["id"])
        return r
    if not output:
        _exec(store, "UPDATE bot_rounds SET state = 'failed', error = ?, finished_at = ?"
              " WHERE id = ?", (f"turn ended {status} with no reply", now, r["id"]))
        return get_round(store, bot, r["id"])
    cost = _ledger_usd(store, r["home_task"], int(r["started_at"] or 0), now)
    _exec(store, "UPDATE bot_rounds SET state = 'grading', output_md = ?, cost_usd = ?,"
          " finished_at = ? WHERE id = ?", (output, cost, now, r["id"]))
    try:
        grade = grade_output(store, bot, output, r["kind"])
    except Exception as e:  # noqa: BLE001 — stays 'grading' with the reason
        log.warning("bots: grading round %s failed", r["id"], exc_info=True)
        _exec(store, "UPDATE bot_rounds SET error = ? WHERE id = ?",
              (f"grader: {type(e).__name__}: {e}"[:500], r["id"]))
        return get_round(store, bot, r["id"])
    state = "graded" if grade.get("passed") else "blocked"
    _exec(store, "UPDATE bot_rounds SET state = ?, grade_json = ?, error = NULL WHERE id = ?",
          (state, json.dumps(grade, default=str), r["id"]))
    try:
        record_plan(store, bot, get_round(store, bot, r["id"]), replace_arc=state == "graded")
    except Exception:  # noqa: BLE001 — the plan view is a projection; grading stands
        log.warning("bots: plan extraction failed for round %s", r["id"], exc_info=True)
    return get_round(store, bot, r["id"])


def grading_charter(store, bot: dict) -> dict:
    """The stored charter with its rhythms replaced by the LIVE rhythm rows,
    so an edited rhythm (signoff toggled, a new kind) grades as edited."""
    ch = dict(charter(bot))
    ch["rhythms"] = [{"kind": r["kind"], "every": r["every"], "at": r["at"],
                      "model": r["model"], "signoff": bool(r["signoff"])}
                     for r in rhythm_rows(store, bot)]
    return ch


def grade_output(store, bot: dict, output: str, kind: str) -> dict:
    ev = _evals()
    ch = grading_charter(store, bot)
    try:
        return ev.grade_round(output, ch, kind=kind)
    except TypeError:  # an evals module without the kind parameter
        return ev.grade_round(output, ch)


# ---------------------------------------------------------------- plans
# Phase 2.1: a plan-bearing round's plan, parsed once at grading into
# bot_rounds.plan_json (the bot-plan block, else the prose fallback). An
# empty string marks "looked, not a plan round" so the backfill never
# rescans it. The stored output_md is never stripped: the UI hides the
# fenced bot-* blocks.
PLAN_STATUS = {"awaiting_signoff": "awaiting_signoff", "approving": "approved",
               "done": "approved", "changes_requested": "changes_requested",
               "proposed": "proposed", "blocked": "blocked", "superseded": "superseded"}
STATE_OF_PLAY_MAX = 600


def extract_plan(output: str) -> dict:
    """{source, arc, window, items, asks, threads, state_of_play}. The
    bot-plan block wins; whatever it leaves empty (asks, arc) is filled from
    the prose, and threads always come from the prose (the held spawns are
    read from the bot-actions block at view time)."""
    ev = _evals()
    fb = ev.fallback_plan(output or "")
    block, _errs = ev.parse_bot_plan(output or "")
    plan = dict(block) if block is not None else {k: fb[k] for k in ("arc", "window", "items", "asks")}
    plan["source"] = "block" if block is not None else "fallback"
    if not plan.get("asks"):
        plan["asks"] = fb["asks"]
    if not plan.get("arc"):
        plan["arc"] = fb["arc"]
    plan["threads"] = fb["threads"]
    sop = re.sub(r"\s+", " ", ev.section(output or "", "STATE OF PLAY")).strip()
    plan["state_of_play"] = sop[:STATE_OF_PLAY_MAX]
    return plan


def record_plan(store, bot: dict, r: dict, *, replace_arc: bool = True) -> dict | None:
    """Parse and store a graded round's plan. With ``replace_arc`` and arc
    phases, the bot's NOT-YET-APPROVED arc rows are replaced by the new
    phases; approved rows are never touched."""
    if r is None or r["state"] not in ("graded", "blocked") or not r.get("output_md"):
        return None
    if not _round_plan_bearing(store, bot, r["kind"]):
        _exec(store, "UPDATE bot_rounds SET plan_json = '' WHERE id = ? AND plan_json IS NULL",
              (r["id"],))
        return None
    plan = extract_plan(r["output_md"])
    _exec(store, "UPDATE bot_rounds SET plan_json = ? WHERE id = ?",
          (json.dumps(plan, default=str), r["id"]))
    phases = ((plan.get("arc") or {}).get("phases")) or []
    if replace_arc and phases:
        replace_arc_phases(store, bot, phases)
    return plan


def replace_arc_phases(store, bot: dict, phases: list[dict]) -> None:
    now = int(time.time())
    ensure_tables(store)
    with _base(store)._conn() as c:
        c.execute("DELETE FROM bot_arcs WHERE bot_id = ? AND owner_email = ? AND approved = 0",
                  (bot["id"], bot["owner_email"]))
        for ph in phases:
            c.execute("INSERT INTO bot_arcs (bot_id, owner_email, phase, start, end, state,"
                      " approved, created_at) VALUES (?, ?, ?, ?, ?, 'active', 0, ?)",
                      (bot["id"], bot["owner_email"], ph["phase"], ph.get("start"),
                       ph.get("end"), now))


def backfill_plans(store) -> int:
    """One-shot and idempotent: every graded/blocked round with no plan_json
    gets one. A plan round's output_md is re-derived first with the fixed
    _reply_after (round 8 had the owner's later chat glued on), when the
    home thread still holds it. Arcs are left alone. Returns rounds filled."""
    n = 0
    for r in _rows(store, "SELECT * FROM bot_rounds WHERE plan_json IS NULL AND"
                   " state IN ('graded', 'blocked') AND output_md IS NOT NULL ORDER BY id"):
        bots_ = _rows(store, "SELECT * FROM bots WHERE id = ?", (r["bot_id"],))
        if not bots_:
            continue
        bot = bots_[0]
        if r["kind"] != "decision" and r.get("home_task") and r.get("start_msg_id") \
                and _round_plan_bearing(store, bot, r["kind"]):
            try:
                clean = _reply_after(store, r["home_task"], r["start_msg_id"])
            except Exception:  # noqa: BLE001 — keep what is stored
                clean = ""
            if clean and clean != r["output_md"]:
                _exec(store, "UPDATE bot_rounds SET output_md = ? WHERE id = ?", (clean, r["id"]))
                r = dict(r, output_md=clean)
        if record_plan(store, bot, r, replace_arc=False) is not None:
            n += 1
    return n


def _plan(r: dict) -> dict | None:
    try:
        v = json.loads(r.get("plan_json") or "")
    except (TypeError, ValueError):
        return None
    return v if isinstance(v, dict) else None


def plan_round(store, bot: dict) -> dict | None:
    """The newest round that carries a plan."""
    rows = _rows(store, "SELECT * FROM bot_rounds WHERE bot_id = ? AND owner_email = ? AND"
                 " plan_json IS NOT NULL AND plan_json != '' ORDER BY id DESC LIMIT 1",
                 (bot["id"], bot["owner_email"]))
    return rows[0] if rows else None


def held_actions(r: dict) -> list[dict]:
    return _evals().parse_bot_actions(r.get("output_md") or "")[0]


def plan_status(r: dict) -> str:
    return PLAN_STATUS.get(r.get("actions_state") or "", "blocked" if r["state"] == "blocked"
                           else "proposed")


def plan_out(store, bot: dict, r: dict | None) -> dict | None:
    """The Plan contract (COMMON.md section C)."""
    p = _plan(r) if r else None
    if p is None:
        return None
    acts = held_actions(r)
    spawns = [{"title": a["title"], "model": a["model"], "brief": a["brief"]}
              for a in acts if a["op"] == "spawn"]
    status = plan_status(r)
    arc = p.get("arc") or None
    rows = [a for a in arcs(store, bot) if a["state"] == "active"]
    phases = [{"phase": a["phase"], "start": a["start"], "end": a["end"],
               "approved": a["approved"]} for a in rows] or \
        [{"phase": ph["phase"], "start": ph.get("start"), "end": ph.get("end"), "approved": False}
         for ph in (arc or {}).get("phases") or []]
    return {"round_id": r["id"], "kind": r["kind"],
            "created_at": _iso(r.get("started_at"), "UTC"),
            "status": status,
            "state_of_play": (p.get("state_of_play") or "")[:STATE_OF_PLAY_MAX],
            "arc": {"title": arc.get("title") or "", "summary": arc.get("summary") or ""}
            if arc else None,
            "phases": phases,
            "window": p.get("window") or None,
            "items": [{"date": i.get("date"), "title": i.get("title") or "",
                       "detail": i.get("detail") or "", "thread": i.get("thread")}
                      for i in p.get("items") or []],
            "asks": list(p.get("asks") or []),
            "threads": spawns or [{"title": t["title"], "model": t["model"], "brief": t["brief"]}
                                  for t in p.get("threads") or []],
            "held_actions": len(acts) if status in ("awaiting_signoff", "proposed") else 0,
            "output_md": r.get("output_md") or ""}


def latest_plan(store, bot: dict) -> dict | None:
    return plan_out(store, bot, plan_round(store, bot))


# ---------------------------------------------------------------- editing
class ValidationError(ValueError):
    """A human sentence; the route returns it as 422 {"error": ...}."""


AUTONOMY = ("auto", "ask")
CAP_MIN = 1.0  # no upper bound: the owner sets the budget
MIN_EVERY_MINUTES, MAX_EVERY_MINUTES = 5, 1440
_KIND_RX = re.compile(r"[a-z][a-z0-9_]{1,39}")
_AT_RX = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_SKILL_RX = re.compile(r"[a-z0-9][a-z0-9_\-]{0,63}")
_ZONES: set[str] | None = None


def _zones() -> set[str]:
    global _ZONES
    if _ZONES is None:
        from zoneinfo import available_timezones  # noqa: WPS433
        _ZONES = set(available_timezones())
    return _ZONES


def valid_every(every) -> str:
    e = str(every or "").strip()
    if e.startswith("min:"):
        n = e[4:]
        if n.isdigit() and MIN_EVERY_MINUTES <= int(n) <= MAX_EVERY_MINUTES:
            return f"min:{int(n)}"
        raise ValidationError(f"A minutes rhythm must be every {MIN_EVERY_MINUTES} to "
                              f"{MAX_EVERY_MINUTES} minutes, like min:30.")
    if e in ("day", "weekdays", "month", "quarter"):
        return e
    if e.startswith("week:") and e[5:].upper() in _DOW:
        return "week:" + e[5:].upper()
    raise ValidationError("Every must be min:N, day, weekdays, week:MON (any weekday), month or quarter.")


def valid_at(at) -> str:
    a = str(at if at is not None else "").strip()
    if not _AT_RX.fullmatch(a):
        raise ValidationError("At must be a 24 hour time like 07:00.")
    return a


def valid_tz(tz) -> str:
    t = str(tz or "").strip()
    if t not in _zones():
        raise ValidationError(f"{t or 'That'} is not a time zone. Use a name like America/Los_Angeles.")
    return t


def valid_model(model) -> str:
    m = str(model or "").strip().lower()
    if m not in MODEL_FAMILIES:
        raise ValidationError("Model must be one of " + ", ".join(MODEL_FAMILIES) + ".")
    return m


def valid_cap(cap) -> float:
    try:
        v = float(cap)
    except (TypeError, ValueError):
        raise ValidationError("The weekly cap must be a number of dollars.") from None
    if v != v or v in (float("inf"), float("-inf")) or v < CAP_MIN:
        raise ValidationError(f"The weekly cap must be at least ${CAP_MIN:.0f}.")
    return round(v, 2)


def _text(v, field: str, lo: int, hi: int) -> str:
    if not isinstance(v, str):
        raise ValidationError(f"{field} must be text.")
    v = v.strip()
    if not lo <= len(v) <= hi:
        raise ValidationError(f"{field} must be {lo} to {hi} characters."
                              if lo else f"{field} must be at most {hi} characters.")
    return v


def _text_list(v, field: str, max_items: int, max_len: int, rx=None) -> list[str]:
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValidationError(f"{field} must be a list of text.")
    out = [x.strip() for x in v if x.strip()]
    if len(out) > max_items:
        raise ValidationError(f"{field} can have at most {max_items} entries.")
    for x in out:
        if len(x) > max_len:
            raise ValidationError(f"Each of {field.lower()} must be at most {max_len} characters.")
        if rx is not None and not rx.fullmatch(x):
            raise ValidationError(f"{x!r} is not a valid {field.lower()[:-1]} name.")
    return out


def _bool(v, field: str) -> bool:
    if not isinstance(v, bool):
        raise ValidationError(f"{field} must be true or false.")
    return v


def update_bot(store, owner: str, slug: str, patch: dict) -> dict | None:
    """PATCH the charter fields. Unknown keys are refused, not ignored, so a
    typo never looks like a save."""
    bot = get_bot(store, owner, slug)
    if bot is None:
        return None
    if not isinstance(patch, dict) or not patch:
        raise ValidationError("Send at least one field to change.")
    allowed = {"name", "job", "persona", "rules", "skills", "weekly_cap_usd", "autonomy"}
    unknown = sorted(set(patch) - allowed)
    if unknown:
        raise ValidationError(f"Unknown field: {', '.join(unknown)}.")
    ch = charter(bot)
    cols: dict = {}
    if "name" in patch:
        cols["name"] = ch["name"] = _text(patch["name"], "Name", 1, 60)
    if "job" in patch:
        cols["job"] = ch["job"] = _text(patch["job"], "Job", 1, 1000)
    if "persona" in patch:
        ch["persona"] = _text(patch["persona"], "Persona", 0, 1000)
    if "rules" in patch:
        ch["rules"] = _text_list(patch["rules"], "Rules", 30, 300)
    if "skills" in patch:
        ch["skills"] = _text_list(patch["skills"], "Skills", 30, 64, _SKILL_RX)
    if "weekly_cap_usd" in patch:
        cols["weekly_cap_usd"] = ch["weekly_budget_usd"] = valid_cap(patch["weekly_cap_usd"])
    if "autonomy" in patch:
        a = str(patch["autonomy"] or "").strip().lower()
        if a not in AUTONOMY:
            raise ValidationError("Autonomy must be auto or ask.")
        cols["autonomy"] = a
    cols["charter_json"] = json.dumps(ch, default=str)
    cols["updated_at"] = int(time.time())
    sets = ", ".join(f"{k} = ?" for k in cols)
    _exec(store, f"UPDATE bots SET {sets} WHERE id = ? AND owner_email = ?",
          (*cols.values(), bot["id"], bot["owner_email"]))
    return get_bot(store, owner, slug)


def _rhythm(store, bot: dict, rid: int) -> dict | None:
    rows = _rows(store, "SELECT * FROM bot_rhythms WHERE id = ? AND bot_id = ? AND"
                 " owner_email = ?", (int(rid), bot["id"], bot["owner_email"]))
    return rows[0] if rows else None


def _first_fire(every: str, at: str, tz: str, now: int) -> int:
    return int(next_fire(every, at, datetime.fromtimestamp(now, timezone.utc), tz).timestamp())


def add_rhythm(store, bot: dict, body: dict) -> dict:
    if not isinstance(body, dict):
        raise ValidationError("Send a rhythm object.")
    kind = str(body.get("kind") or "").strip().lower()
    if not _KIND_RX.fullmatch(kind):
        raise ValidationError("Kind must be 2 to 40 lowercase letters, digits or underscores.")
    if kind == "decision":
        raise ValidationError("decision is reserved for the rounds the team watcher starts.")
    every = valid_every(body.get("every"))
    at = valid_at(body.get("at", "07:00"))
    tz = valid_tz(body.get("tz") or bot_tz(store, bot))
    model = valid_model(body.get("model"))
    signoff = _bool(body.get("signoff", False), "Signoff")
    enabled = _bool(body.get("enabled", True), "Enabled")
    if _rows(store, "SELECT 1 FROM bot_rhythms WHERE bot_id = ? AND kind = ?", (bot["id"], kind)):
        raise ValidationError(f"{bot['name']} already has a {kind} rhythm.")
    if len(rhythm_rows(store, bot)) >= 12:
        raise ValidationError("A bot can have at most 12 rhythms.")
    now = int(time.time())
    rid = _exec(store,
                "INSERT INTO bot_rhythms (bot_id, owner_email, kind, every, at, tz, model,"
                " signoff, enabled, next_fire_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (bot["id"], bot["owner_email"], kind, every, at, tz, model, int(signoff),
                 int(enabled), _first_fire(every, at, tz, now) if enabled else None))
    return _rhythm(store, bot, rid)


def update_rhythm(store, bot: dict, rid: int, patch: dict) -> dict | None:
    r = _rhythm(store, bot, rid)
    if r is None:
        return None
    if not isinstance(patch, dict) or not patch:
        raise ValidationError("Send at least one field to change.")
    allowed = {"kind", "every", "at", "tz", "model", "signoff", "enabled"}
    unknown = sorted(set(patch) - allowed - {"id", "next_fire_at"})
    if unknown:
        raise ValidationError(f"Unknown field: {', '.join(unknown)}.")
    new = dict(r)
    if "kind" in patch and str(patch["kind"]).strip().lower() != r["kind"]:
        raise ValidationError("A rhythm's kind cannot change. Add a new rhythm instead.")
    if "every" in patch:
        new["every"] = valid_every(patch["every"])
    if "at" in patch:
        new["at"] = valid_at(patch["at"])
    if "tz" in patch:
        new["tz"] = valid_tz(patch["tz"])
    if "model" in patch:
        new["model"] = valid_model(patch["model"])
    if "signoff" in patch:
        new["signoff"] = int(_bool(patch["signoff"], "Signoff"))
    if "enabled" in patch:
        new["enabled"] = int(_bool(patch["enabled"], "Enabled"))
    timing = any(new[k] != r[k] for k in ("every", "at", "tz", "enabled"))
    nxt = r["next_fire_at"]
    if timing:
        # Re-enabled or re-timed: the next fire is computed from NOW, so a
        # long-disabled rhythm never bursts through its missed fires.
        nxt = _first_fire(new["every"], new["at"], new["tz"], int(time.time())) \
            if new["enabled"] else None
    _exec(store, "UPDATE bot_rhythms SET every = ?, at = ?, tz = ?, model = ?, signoff = ?,"
          " enabled = ?, next_fire_at = ? WHERE id = ?",
          (new["every"], new["at"], new["tz"], new["model"], new["signoff"],
           new["enabled"], nxt, r["id"]))
    return _rhythm(store, bot, rid)


def delete_rhythm(store, bot: dict, rid: int) -> bool:
    return _exec_n(store, "DELETE FROM bot_rhythms WHERE id = ? AND bot_id = ? AND"
                   " owner_email = ?", (int(rid), bot["id"], bot["owner_email"])) > 0


MAX_FACT = 500
MAX_MEMORY = 200


def valid_fact(fact) -> str:
    return _text(fact, "Fact", 1, MAX_FACT)


def add_memory(store, bot: dict, fact: str, *, source_round: int | None = None,
               confidence: float = 1.0) -> int:
    fact = valid_fact(fact)
    if len(_rows(store, "SELECT 1 FROM bot_memory WHERE bot_id = ?", (bot["id"],))) >= MAX_MEMORY:
        raise ValidationError(f"{bot['name']} already holds {MAX_MEMORY} memories. Delete some first.")
    return _exec(store, "INSERT INTO bot_memory (bot_id, owner_email, fact, source_round,"
                 " confidence, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                 (bot["id"], bot["owner_email"], fact, source_round, float(confidence),
                  int(time.time())))


def update_memory(store, bot: dict, mid: int, body: dict) -> dict | None:
    if not isinstance(body, dict):
        raise ValidationError("Send {\"fact\": \"...\"}.")
    fact = valid_fact(body.get("fact"))
    n = _exec_n(store, "UPDATE bot_memory SET fact = ?, confidence = 1.0 WHERE id = ? AND"
                " bot_id = ? AND owner_email = ?", (fact, int(mid), bot["id"], bot["owner_email"]))
    if not n:
        return None
    return next((m for m in memory(store, bot) if m["id"] == int(mid)), None)


def delete_memory(store, bot: dict, mid: int) -> bool:
    return _exec_n(store, "DELETE FROM bot_memory WHERE id = ? AND bot_id = ? AND"
                   " owner_email = ?", (int(mid), bot["id"], bot["owner_email"])) > 0


# ---------------------------------------------------------------- events
EVENT_KINDS = ("spawn", "answer", "nudge", "close", "evaluate", "notify", "pause", "round")


def add_event(store, bot: dict, kind: str, summary: str, why: str = "", *,
              task: int | None = None, round_id: int | None = None,
              now: int | None = None) -> int:
    if kind not in EVENT_KINDS:
        raise ValueError(kind)
    return _exec(store, "INSERT INTO bot_events (bot_id, owner_email, at, kind, task, round_id,"
                 " summary, why) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (bot["id"], bot["owner_email"], int(now or time.time()), kind,
                  int(task) if task else None, round_id, (summary or "")[:500], (why or "")[:500]))


def events(store, bot: dict, limit: int = 50) -> list[dict]:
    limit = max(1, min(int(limit or 50), 200))
    return [{"id": e["id"], "at": _iso(e["at"], "UTC"), "kind": e["kind"], "task": e["task"],
             "summary": e["summary"], "why": e["why"]}
            for e in _rows(store, "SELECT * FROM bot_events WHERE bot_id = ? AND owner_email = ?"
                           " ORDER BY id DESC LIMIT ?", (bot["id"], bot["owner_email"], limit))]


# ---------------------------------------------------------------- team live
STALL_SECS = 24 * 3600
_LIVE_STATUS = {"asked_input": "asked_input", "needs_human": "waiting_you",
                "reported_done": "done", "done": "done", "closed": "done"}


def team_rows(store, bot: dict) -> list[dict]:
    return _rows(store, "SELECT * FROM bot_team WHERE bot_id = ? AND owner_email = ?"
                 " ORDER BY id", (bot["id"], bot["owner_email"]))


def _team_row_status(r: dict, t: dict | None, now: int) -> tuple[str, int]:
    """(live status, last-activity epoch) for one bot_team row — the ONE
    classifier behind both the bot page's TeamLive grid and the task list's
    worker dots, so the two can never disagree about a worker."""
    last = int(r.get("last_activity_at") or 0) or int((t or {}).get("last_active_at") or 0) \
        or int(r.get("updated_at") or 0)
    if t is not None:
        last = max(last, int(t.get("last_active_at") or 0))
    status = _LIVE_STATUS.get(r["status"])
    if status is None:
        if t is not None and (t.get("status") or "").lower() == "pending":
            status = "running"
        elif now - last > STALL_SECS:
            status = "stalled"
        elif r["status"] == "running":
            status = "running" if now - last < 600 else "idle"
        else:
            status = "idle"
    return status, last


def team_live(store, bot: dict, now: int | None = None) -> list[dict]:
    """TeamLive rows: cheap (one task read + two counts per row), polled."""
    now = int(now or time.time())
    base = _base(store)
    out = []
    for r in team_rows(store, bot):
        t = None
        try:
            t = base.get_task(int(r["task"]))
        except Exception:  # noqa: BLE001
            t = None
        status, last = _team_row_status(r, t, now)
        n = _rows(store, "SELECT COUNT(*) AS n FROM bot_events WHERE bot_id = ? AND task = ?"
                  " AND kind IN ('answer', 'nudge', 'close', 'evaluate')", (bot["id"], r["task"]))
        out.append({"task": r["task"], "title": r["title"] or (t or {}).get("ai_title") or "",
                    "model": r["model"], "status": status,
                    "last_excerpt": (r.get("last_excerpt") or "")[:200],
                    "last_activity_at": _iso(last, "UTC"),
                    "cost_usd": _ledger_usd(store, r["task"], int(r.get("created_at") or 0), now),
                    "decisions": int(n[0]["n"]) if n else 0})
    return out


def bot_for_task(store, owner: str, task: int) -> tuple[dict, str] | None:
    """(bot, "home"|"team") when ``task`` belongs to one of owner's bots."""
    owner = _norm(owner)
    ensure_tables(store)
    _heal_phoenixed(store, owner)
    rows = _rows(store, "SELECT * FROM bots WHERE owner_email = ? AND home_task = ?",
                 (owner, int(task)))
    if rows:
        return rows[0], "home"
    rows = _rows(store, "SELECT b.* FROM bots b JOIN bot_team t ON t.bot_id = b.id"
                 " WHERE b.owner_email = ? AND t.owner_email = ? AND t.task = ?",
                 (owner, owner, int(task)))
    return (rows[0], "team") if rows else None



def task_index(store, owner: str, now: int | None = None) -> dict[int, dict]:
    """{task: {"slug", "name", "role", ...}} for every thread of owner's bots,
    so the task list can badge rows without a request per row. Same scoping
    as ``bot_for_task`` (owner's bots, owner's team rows), and the same
    precedence: a home thread wins over a team membership.

    Now (owner: "bots indicated as such ... a few key bot
    details ... dots to indicate number of workers and status") every entry
    also carries ``state`` (active | paused) and:
      * home rows: ``workers`` — [{task, status}] per team thread, status from
        the same classifier as the bot page (``_team_row_status``) — and
        ``last_run`` — {kind, state, at} of the newest round, or None;
      * team rows: ``status`` — that one worker's status.
    Cost: one bot read, one team read, one task read per team row (bots cap
    their live team), one round read per bot. Nothing here writes."""
    owner = _norm(owner)
    now = int(now or time.time())
    base = _base(store)
    out: dict[int, dict] = {}
    bots = {int(b["id"]): b for b in _rows(
        store, "SELECT id, slug, name, state, home_task FROM bots WHERE owner_email = ?"
        " ORDER BY id", (owner,))}
    workers: dict[int, list[dict]] = {bid: [] for bid in bots}
    for r in _rows(store, "SELECT * FROM bot_team WHERE owner_email = ? ORDER BY bot_id, id",
                   (owner,)):
        b = bots.get(int(r["bot_id"]))
        if b is None or r.get("task") is None:
            continue
        try:
            t = base.get_task(int(r["task"]))
        except Exception:  # noqa: BLE001
            t = None
        status, _last = _team_row_status(r, t, now)
        workers[int(b["id"])].append({"task": int(r["task"]), "status": status})
        out.setdefault(int(r["task"]), {"slug": b["slug"], "name": b["name"], "role": "team",
                                        "state": b["state"], "status": status})
    for bid, b in bots.items():
        if b.get("home_task") is None:
            continue
        lr = _rows(store, "SELECT kind, state, started_at, finished_at FROM bot_rounds"
                   " WHERE bot_id = ? ORDER BY id DESC LIMIT 1", (bid,))
        last_run = None
        if lr:
            at = lr[0].get("finished_at") or lr[0].get("started_at")
            last_run = {"kind": lr[0]["kind"], "state": lr[0]["state"],
                        "at": _iso(at, "UTC")}
        out[int(b["home_task"])] = {"slug": b["slug"], "name": b["name"], "role": "home",
                                    "state": b["state"], "workers": workers[bid],
                                    "last_run": last_run}
    return out

# ---------------------------------------------------------------- operator CLI
def _main(argv: list[str] | None = None) -> int:
    """``python3 -m neo.domain.bots --enable|--disable <email>``: the only
    switch for the labs_bots flag (deliberately not in the settings UI).
    ``--backfill-plans`` fills bot_rounds.plan_json once (idempotent)."""
    import argparse

    p = argparse.ArgumentParser(prog="neo.domain.bots")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--enable", metavar="EMAIL")
    g.add_argument("--disable", metavar="EMAIL")
    g.add_argument("--status", metavar="EMAIL")
    g.add_argument("--backfill-plans", action="store_true",
                   help="parse plan_json for every graded round that lacks one")
    a = p.parse_args(argv)
    from pathlib import Path  # noqa: WPS433

    from neo.core.paths import state_db_path  # noqa: WPS433
    from neo.core.storage import Store  # noqa: WPS433

    st = Store.system(Path(state_db_path()), reason="operator CLI: toggle the labs_bots flag")
    if a.status:
        print(f"{LABS_KEY}={labs_enabled(st, a.status)}")
        return 0
    if a.backfill_plans:
        print(f"plans backfilled: {backfill_plans(st)}")
        return 0
    set_labs(st, a.enable or a.disable, bool(a.enable))
    print(f"{LABS_KEY}={labs_enabled(st, a.enable or a.disable)}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())


# ---------------------------------------------------------------- creation
# A bot hired from the "Create bot" wizard (POST /api/bots). The Marketing
# pilot is still seeded by ensure_seeded; everything else comes through here.
MAX_BOTS_PER_OWNER = 20
NO_DASH_RULE = "No em dashes or en dashes in any output."
# Slugs the SPA routes own (/bots/new) or the API reserves (/bots/by-task).
_RESERVED_SLUGS = {"new", "by_task", "task_index", "draft"}
DEFAULT_RHYTHMS: tuple[dict, ...] = (
    {"kind": "weekly_plan", "every": "week:MON", "at": "07:00", "model": "sonnet", "signoff": True},
    {"kind": "daily_work", "every": "day", "at": "09:00", "model": "sonnet", "signoff": False},
)
CREATE_FIELDS = {"name", "job", "persona", "rules", "skills", "weekly_cap_usd", "autonomy",
                 "rhythms"}


def valid_new_rhythms(v) -> list[dict]:
    if v is None:
        return [dict(r) for r in DEFAULT_RHYTHMS]
    if not isinstance(v, list) or not v:
        raise ValidationError("A bot needs at least one rhythm.")
    if len(v) > 12:
        raise ValidationError("A bot can have at most 12 rhythms.")
    out, seen = [], set()
    for r in v:
        if not isinstance(r, dict):
            raise ValidationError("Each rhythm must be an object.")
        kind = str(r.get("kind") or "").strip().lower()
        if not _KIND_RX.fullmatch(kind):
            raise ValidationError("Kind must be 2 to 40 lowercase letters, digits or underscores.")
        if kind == "decision":
            raise ValidationError("decision is reserved for the rounds the team watcher starts.")
        if kind in seen:
            raise ValidationError(f"Two rhythms are both called {kind}.")
        seen.add(kind)
        out.append({"kind": kind, "every": valid_every(r.get("every")),
                    "at": valid_at(r.get("at") if r.get("at") is not None else "07:00"),
                    "model": valid_model(r.get("model") or "opus"),
                    "signoff": _bool(r.get("signoff", False), "Sign-off")})
    return out


def validate_new_charter(body) -> dict:
    """The charter a create request describes, validated with the same
    rules PATCH uses. Raises ValidationError with a human sentence."""
    if not isinstance(body, dict):
        raise ValidationError("Send the bot as an object.")
    unknown = sorted(set(body) - CREATE_FIELDS)
    if unknown:
        raise ValidationError(f"Unknown field: {', '.join(unknown)}.")
    if "name" not in body or "job" not in body:
        raise ValidationError("A bot needs a name and a job.")
    rules = _text_list(body.get("rules") or [], "Rules", 29, 300)
    # The grader fails any round with an em or en dash, so every bot is told.
    if not any("dash" in r.lower() for r in rules):
        rules.append(NO_DASH_RULE)
    autonomy = str(body.get("autonomy") or "ask").strip().lower()
    if autonomy not in AUTONOMY:
        raise ValidationError("Autonomy must be auto or ask.")
    return {
        "name": _text(body["name"], "Name", 1, 60),
        "job": _text(body["job"], "Job", 1, 1000),
        "persona": _text(body.get("persona") or "", "Persona", 0, 1000),
        "rules": rules,
        "skills": _text_list(body.get("skills") or [], "Skills", 30, 64, _SKILL_RX),
        "weekly_budget_usd": valid_cap(body.get("weekly_cap_usd", 25.0)),
        "autonomy": autonomy,
        "rhythms": valid_new_rhythms(body.get("rhythms")),
    }


def _free_slug(store, owner: str, name: str) -> str:
    base = _slugify(name)
    if base in _RESERVED_SLUGS:
        base = f"{base}_bot"
    taken = {b["slug"] for b in list_bots(store, owner)}
    slug, n = base, 2
    while slug in taken:
        suffix = f"_{n}"
        slug, n = base[:48 - len(suffix)] + suffix, n + 1
    return slug


def create_bot(store, owner: str, body) -> dict:
    """Hire a new bot for ``owner``: the row, its rhythms and its home
    thread. Same-name bots get a numbered slug, never an overwrite."""
    owner = _norm(owner)
    if not owner:
        raise ValueError("owner required")
    ch = validate_new_charter(body)
    if len(list_bots(store, owner)) >= MAX_BOTS_PER_OWNER:
        raise ValidationError(f"You can have at most {MAX_BOTS_PER_OWNER} bots.")
    if any(b["name"].strip().lower() == ch["name"].lower() for b in list_bots(store, owner)):
        raise ValidationError(f"You already have a bot called {ch['name']}. Pick another name.")
    ch["slug"] = _free_slug(store, owner, ch["name"])
    ch["tz"] = _owner_tz(store, owner, {})
    autonomy = ch.pop("autonomy")
    bot = ensure_bot(store, owner, ch)
    if (bot.get("autonomy") or "auto") != autonomy:
        _exec(store, "UPDATE bots SET autonomy = ? WHERE id = ?", (autonomy, bot["id"]))
    log.info("bots: created %s for %s", ch["slug"], owner)
    return get_bot(store, owner, ch["slug"])
