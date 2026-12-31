"""Who used a shared sign-in before Neo asked its owner first.

"Ask me first" is the setting every shared sign-in starts with. Until it was
enforced, a member's Neo could use the sign-in without anybody's yes. On the
first start that enforces it, ``take_stock`` lists the people who did, once, and
tells the owners and those people. Owners answer them all in one place
(Integrations, "Used before this update").

UNTIL AN OWNER ANSWERS, THE ANSWER IS NO: that person's Neo cannot use the shared
sign-in, says so when it is asked to, and offers to ask. Nothing is deleted, and
sign-ins people connected themselves go on working. A yes here is the ordinary
yes (a ``connection_grants`` row) and can be taken back like any other.

The list is evidence, not proof. The use was not recorded as such; what is read
is which apps Neo's replies in a person's tasks said they used, and the use log.
Somebody missing from it asks like anyone else.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time

log = logging.getLogger("neo.core.past_use")

TABLE = "connection_past_use"


def _c():
    from neo.core import connections  # noqa: WPS433
    return connections


def _open(*, write: bool = False) -> sqlite3.Connection:
    path = str(_c()._state_db())  # noqa: SLF001
    conn = sqlite3.connect(path if write else f"file:{path}?mode=ro",
                           uri=not write, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (table,)).fetchone() is not None


def _shared_apps() -> dict[str, str]:
    """{name a reply may have used: slug} for every shared sign-in that asks
    first and is connected."""
    from neo.core import integrations_registry as reg  # noqa: WPS433
    c, out = _c(), {}
    for i in reg.all_integrations():
        slug = i.slug
        if (c.identity_mode(slug) == "personal" or c._sharing_policy(slug) != "approve"  # noqa: SLF001
                or not c.has_org_credential(slug)):
            continue
        out[slug] = slug
        for name in (i.display_name or "", (i.display_name or "").replace(" ", "")):
            out.setdefault(name.strip().lower(), slug)
    out.pop("", None)
    return out


def _evidence(conn: sqlite3.Connection, names: dict[str, str]) -> dict[tuple[str, str], int]:
    """{(slug, person): when last}."""
    seen: dict[tuple[str, str], int] = {}

    def note(slug, person, ts) -> None:
        who = (person or "").strip().lower()
        if slug and "@" in who:
            seen[(slug, who)] = max(seen.get((slug, who), 0), int(ts or 0))

    if _has(conn, "vulcan_thread_messages"):
        for r in conn.execute(
                "SELECT t.owner_email, m.turn_tools, MAX(m.created_at) FROM vulcan_thread_messages m"
                " JOIN tasks t ON t.task_number = m.task_number"
                " WHERE m.turn_tools IS NOT NULL GROUP BY t.owner_email, m.turn_tools"):
            try:
                tools = json.loads(r[1])
            except ValueError:
                continue
            for tool in tools if isinstance(tools, list) else []:
                note(names.get(str(tool).strip().lower()), r[0], r[2])
    if _has(conn, "connection_use_log"):
        for r in conn.execute("SELECT requester, app, MAX(ts) FROM connection_use_log"
                              " WHERE source = 'org' GROUP BY requester, app"):
            note(names.get(str(r[1]).strip().lower()), r[0], r[2])
    return seen


def _still_open(slug: str, person: str, taken_at: int, mark: str | None) -> bool:
    """Would a yes change anything, and is it still the app it was?"""
    from neo.domain import access_requests as ar, org_apps  # noqa: WPS433
    c = _c()
    return (c._sharing_policy(slug) == "approve"  # noqa: SLF001
            and ar._connection_refusal(slug, person) is None  # noqa: SLF001
            and person not in c.connection_approvers(slug)
            and org_apps.same_registration(slug, mark, taken_at)
            and c.shared_session_denial(person, slug) is not None)


def _mark(slug: str) -> str:
    """Which registration ``slug`` is now."""
    from neo.domain import org_apps  # noqa: WPS433
    return org_apps._stamp_mark(slug)  # noqa: SLF001


def _kept_mark(row: sqlite3.Row) -> str | None:
    return row["app_mark"] if "app_mark" in row.keys() else None


def take_stock(*, now: int | None = None) -> list[tuple[str, str]] | None:
    """Fill the list, once per database. None when that was done before; else
    the (slug, person) pairs waiting for an answer."""
    conn = _open(write=True)
    try:
        if _has(conn, TABLE):
            return None
        c = _c()
        found: dict[tuple[str, str], int] = {}
        marks: dict[str, str] = {}
        names = _shared_apps()
        now = int(now or time.time())   # after it: reading them can register one
        for (slug, who), ts in _evidence(conn, names).items():
            person = c.canonical_user(email=who) or who
            if slug not in marks:
                marks[slug] = _mark(slug)
            if _still_open(slug, person, now, marks[slug]):
                found[(slug, person)] = max(found.get((slug, person), 0), ts)
        conn.execute("BEGIN IMMEDIATE")
        if _has(conn, TABLE):       # another process was quicker
            conn.execute("ROLLBACK")
            return None
        conn.execute(f"CREATE TABLE {TABLE} (slug TEXT NOT NULL, person TEXT NOT NULL,"
                     " last_used INTEGER, taken_at INTEGER NOT NULL,"
                     " status TEXT NOT NULL DEFAULT 'waiting', answered_by TEXT,"
                     " answered_at INTEGER, app_mark TEXT, PRIMARY KEY (slug, person))")
        conn.executemany(f"INSERT INTO {TABLE} (slug, person, last_used, taken_at, app_mark)"  # noqa: S608
                         " VALUES (?, ?, ?, ?, ?)",
                         [(s, p, ts, now, marks[s]) for (s, p), ts in sorted(found.items())])
        conn.execute("COMMIT")
        return sorted(found)
    finally:
        conn.close()


def _waiting() -> list[sqlite3.Row]:
    try:
        conn = _open()
    except sqlite3.Error:
        return []
    try:
        if not _has(conn, TABLE):
            return []
        return conn.execute(f"SELECT * FROM {TABLE} WHERE status = 'waiting'"  # noqa: S608
                            " ORDER BY slug, person").fetchall()
    finally:
        conn.close()


def waiting_for(me: str) -> list[dict]:
    """What waits for ``me``, read against who owns each sign-in now."""
    from neo.domain import access_requests as ar  # noqa: WPS433
    return [{"slug": r["slug"], "label": ar._label_for("connection", r["slug"]),  # noqa: SLF001
             "person": r["person"], "last_used": r["last_used"]}
            for r in _waiting()
            if me in _c().connection_approvers(r["slug"])
            and _still_open(r["slug"], r["person"], r["taken_at"], _kept_mark(r))]


def answer(store, *, me: str, slug: str, person: str, yes: bool) -> None:
    """The owner's tap. Raises ``access_requests.AccessRequestError``."""
    from neo.domain import access_requests as ar  # noqa: WPS433
    if me not in _c().connection_approvers(slug):
        raise ar.AccessRequestError("not_owner", "Only this connection's owner can answer.", 403)
    with ar._decide_lock:  # noqa: SLF001
        row = next((r for r in _waiting() if (r["slug"], r["person"]) == (slug, person)), None)
        mark = _mark(slug)              # before the check: the yes is for the app checked here
        if row is None or not _still_open(slug, person, row["taken_at"], _kept_mark(row)):
            raise ar.AccessRequestError("not_found", "There is nothing left to answer here.", 404)
        if yes:
            ar._grant(store, {"resource": "connection", "rid": slug}, person, me, mark)  # noqa: SLF001
        conn = _open(write=True)
        try:
            conn.execute(f"UPDATE {TABLE} SET status = ?, answered_by = ?, answered_at = ?"  # noqa: S608
                         " WHERE slug = ? AND person = ?",
                         ("approved" if yes else "refused", me, int(time.time()), slug, person))
        finally:
            conn.close()
    if not waiting_for(me):
        base = getattr(store, "_base", store)
        rows = [int(n["id"]) for n in base.list_open_notifications(me, limit=500)
                if n.get("ref") == "past-use"]
        if rows:
            base.resolve_notifications(me, ids=rows, reason="answered", now=int(time.time()))


def tell(store, pairs: list[tuple[str, str]]) -> None:
    """One message to each owner and one to each person, however many apps."""
    from neo.core import notify_user  # noqa: WPS433
    from neo.domain import access_requests as ar  # noqa: WPS433
    from neo.web.routes import push  # noqa: WPS433
    base = getattr(store, "_base", store)
    owners: dict[str, set[str]] = {}
    people: dict[str, set[str]] = {}
    for slug, person in pairs:
        people.setdefault(person, set()).add(ar._label_for("connection", slug))  # noqa: SLF001
        for o in _c().connection_approvers(slug):
            owners.setdefault(o, set()).add(person)
    url = "/app/integrations"
    out = [(o, "request", f"{len(who)} {'person needs' if len(who) == 1 else 'people need'} your answer",
            "They used shared sign-ins before this update. Their Neo can't use them "
            "until you approve it on the Integrations page.") for o, who in owners.items()]
    out += [(p, "mention", "Some shared sign-ins now need a yes",
             f"{', '.join(sorted(apps))}: your Neo can't use the shared sign-in until its "
             "owner approves you. They have been told.") for p, apps in people.items()]
    for to, kind, title, body in out:
        try:
            notify_user.persist_inapp(store, to_email=to, kind=kind, title=title, body=body,
                                      url=url, task_number=None, channels=[], ref="past-use")
            push.notify_user(base, to, title, body[:140], url=url)
        except Exception:  # noqa: BLE001 — the list itself is on the page
            log.warning("past use: could not tell %s", to, exc_info=True)


def at_startup(store) -> None:
    """Never raises. A failed run leaves no table, so the next start tries again."""
    try:
        pairs = take_stock()
        if pairs:
            log.warning("past use: %d uses of shared sign-ins wait for their owner's answer",
                        len(pairs))
            tell(store, pairs)
    except Exception:  # noqa: BLE001
        log.warning("past use: could not list who used shared sign-ins", exc_info=True)
