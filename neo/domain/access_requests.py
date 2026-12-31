"""Access requests: a blocked turn asks the resource's OWNER, who taps Approve.

A super admin signed in under a second, personal login hit "'<app>' is not shared with <that login>"
and an empty device list (every Mac was paired to the primary login), and the
only way forward was "switch logins". A share card (``share_cards``) already lets an
owner grant access with one tap, but it lives in the REQUESTER's thread, which
the owner usually cannot open, and nothing told the blocked task when the owner
said yes.

An access request is the handshake around that grant:

1. The blocked turn calls ``POST /api/access-requests`` with its turn token.
   The REQUESTER is the token's principal and the REQUESTING TASK is the
   token's task: neither comes from the body, so an agent cannot ask on
   someone else's behalf or aim the wake at a task it isn't in.
2. ``create`` resolves the owner from the store (``share_cards.sharers_of``,
   never the request text), files a row, and posts an ``access_request`` card
   into the OWNER's own "Access requests" thread, ringing their bell.
3. The owner taps Approve (this run only, or a standing share) or Deny.
   ``decide`` re-checks that the clicker owns the resource, then runs the
   existing grant (``org_apps.share_app`` / ``devices.share_device``).
4. ``sweep`` (the ~90s reconcile loop, and kicked right after a decision)
   wakes the requesting task with a real turn on approve, posts the refusal
   into it on deny, and revokes "this run only" grants when they expire.

A run-scoped grant is time-boxed (``NEO_ACCESS_RUN_GRANT_SECS``, default 2h)
and only ever revokes a share THIS request created: approving a run for
someone who already had a standing share leaves that share alone.

CROSS-USER REQUESTS. When one person's agent needs a decision from another
member, a bare Slack DM leaves no card, no bell and nothing in Neo. The same
handshake covers anything one person's agent needs from ANOTHER org member:

  app / device   a share (as above; run-only or standing)
  app_owner      co-ownership of an app (add_owner + share_app; standing)
  thread         a share of a task thread (standing)
  vault          a share of a vault entry (standing; values are never read,
                 only the redacted entry's label and owner)
  decision       a free-form question to a NAMED org member; Approve/Deny
                 grants nothing and the decider's optional reply is relayed
                 into the requesting task's wake turn (approve OR deny)

A BUNDLE (``items``) carries several of these to ONE recipient as one card:
approve all, deny all, or approve a subset. The recipient of an owned
resource is always resolved server-side; for a decision it is the email the
agent names, which must be an existing org member.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import sqlite3
import threading
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import time
import uuid
from typing import Any, Callable

log = logging.getLogger("neo.access_requests")

# What a single request (or a bundle item) can ask for. "bundle" is the row
# kind for several items; it is never an item itself.
ITEM_RESOURCES = ("app", "device", "app_owner", "thread", "vault",
                  "connection", "decision")
RESOURCES = ITEM_RESOURCES + ("bundle",)
# Only these grants are time-boxable ("this run only"); every other grant is
# standing and a decision grants nothing.
RUN_SCOPED = ("app", "device")
SCOPES = ("run", "standing")
DECISIONS = ("approve", "deny")
CARD_TYPE = "access_request"
# One requester cannot ring an owner's bell without bound.
MAX_PENDING_PER_REQUESTER = 10
MAX_BUNDLE_ITEMS = 8
MAX_REPLY_CHARS = 2000
MAX_QUESTION_CHARS = 1000

_WHAT = {"app": "app", "device": "device", "app_owner": "co-ownership of the app",
         "thread": "thread", "vault": "vault entry", "connection": "shared sign-in",
         "decision": "decision"}
# A slug these name can be deleted and registered again by somebody else.
_BY_SLUG = ("app", "app_owner", "connection")
_decide_lock = threading.Lock()
DECIDE_WAIT_SECS = 20.0


@contextlib.contextmanager
def _one_answer():
    """One answer at a time on this server, whichever process it comes in by.

    The grants are written by other modules on connections of their own, so one
    database transaction cannot hold an answer together; a lock on a file next
    to that database does, and the system drops it if the holder dies."""
    end = time.monotonic() + DECIDE_WAIT_SECS
    busy = AccessRequestError(
        "busy", "Another answer is being saved; try again in a moment.", 503)
    if not _decide_lock.acquire(timeout=DECIDE_WAIT_SECS):
        raise busy
    try:
        try:
            fd = os.open(f"{_org_apps()._db_path()}.answers.lock",  # noqa: SLF001
                         os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        except OSError as e:
            log.error("the lock for answers could not be opened", exc_info=True)
            raise AccessRequestError(
                "not_saved", "The answer couldn't be saved on this server.", 503) from e
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise busy from None
                    time.sleep(0.02)
            yield
        finally:
            os.close(fd)
    finally:
        _decide_lock.release()


def run_grant_secs() -> int:
    try:
        return max(300, int(os.environ.get("NEO_ACCESS_RUN_GRANT_SECS") or 7200))
    except ValueError:
        return 7200


class AccessRequestError(Exception):
    """A request that cannot be filed or decided. ``code`` is machine-readable;
    the message is shown to whoever acted."""

    def __init__(self, code: str, message: str, status: int = 400,
                 extra: dict | None = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.extra = extra or {}


def _norm(email: Any) -> str:
    return str(email or "").strip().lower()


def _org_apps():
    from neo.domain import org_apps  # noqa: WPS433
    return org_apps


def _devices():
    from neo.core import devices  # noqa: WPS433
    return devices


def _share_cards():
    from neo.domain import share_cards  # noqa: WPS433
    return share_cards


def _vault():
    from neo.core import vault  # noqa: WPS433
    return vault


def _vault_shares():
    from neo.core import vault_shares  # noqa: WPS433
    return vault_shares


def _conns():
    from neo.core import connections  # noqa: WPS433
    return connections


def _connection(slug: str, viewer: str | None = None):
    """The integration ``slug`` names, as ``viewer`` may see it, or None."""
    from neo.core import integrations_registry  # noqa: WPS433
    return integrations_registry.get_integration(slug, viewer=viewer)


def _connection_refusal(slug: str, who: str) -> tuple[str, str, int] | None:
    """Why ``who`` cannot be given the shared sign-in for ``slug`` whatever its
    owner says: (code, message, status), or None. Read when asking and again
    when approving, since any of it can change in between."""
    c = _conns()
    if not is_org_member(who):
        return ("not_org_member", "Shared sign-ins are for members of this org.", 403)
    name = _label_for("connection", slug)
    if c.identity_mode(slug) == "personal":
        return ("connect_your_own", f"{name} has no shared sign-in to ask for: "
                "each person connects their own account.", 409)
    if c._sharing_policy(slug) == "personal":  # noqa: SLF001
        return ("not_shared", f"The owner of {name} keeps this sign-in to themselves.", 409)
    if not c.has_org_credential(slug):
        return ("not_connected", f"Nobody has connected a shared {name} sign-in yet.", 409)
    return None


def _is_primary(email: str | None) -> bool:
    if not _norm(email):
        return False
    try:
        from neo.core import connections  # noqa: WPS433
        return bool(connections.is_primary(_norm(email)))
    except Exception:  # noqa: BLE001
        return False


def _primary_email() -> str:
    try:
        from neo.core import connections  # noqa: WPS433
        return _norm(connections.PRIMARY_USER)
    except Exception:  # noqa: BLE001
        return ""


def is_org_member(email: str | None) -> bool:
    """A current, non-guest org member (a ``users`` row with a member role).
    The one test for who may be ASKED for a decision."""
    try:
        return bool(_vault_shares().is_member(_norm(email)))
    except Exception:  # noqa: BLE001
        return False


def _base(store):
    return store._base if hasattr(store, "_base") else store  # noqa: SLF001


def _system_store():
    """The state.db Store when a caller (draft_send) has none to hand.
    Mirrors browser_recorder._store, NEO_STATE_DB override included."""
    try:
        from pathlib import Path
        from neo.core.paths import state_db_path  # noqa: WPS433
        from neo.core.storage import Store  # noqa: WPS433
        db = state_db_path()
        if not Path(db).exists():
            return None
        return Store.system(Path(db), reason="access request grant")
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------
# Storage (same database as org_apps: the shares themselves live there)
# --------------------------------------------------------------------------

_COLS = ("id", "requester", "task_number", "resource", "rid", "label", "owner",
         "reason", "scope_requested", "status", "scope", "decided_by",
         "decided_at", "granted_new", "expires_at", "revoked_at",
         "wake_pending", "inbox_task", "draft_id", "created_at",
         "items_json", "reply")
# Added after the table first shipped: migrated in place.
# Internal: ``opening`` is what an answer under way is opening (``_open_note``),
# ``app_marks`` which registration of each app was asked for (``_same_app``).
_LATE_COLS = {"items_json": "TEXT", "reply": "TEXT", "opening": "TEXT",
              "app_marks": "TEXT"}


def _conn() -> sqlite3.Connection:
    conn = _db_connect(str(_org_apps()._db_path()), timeout=15)  # noqa: SLF001
    conn.execute("PRAGMA busy_timeout=15000")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS access_requests ("
        " id TEXT PRIMARY KEY,"
        " requester TEXT NOT NULL,"
        " task_number INTEGER NOT NULL,"
        " resource TEXT NOT NULL,"
        " rid TEXT NOT NULL,"
        " label TEXT,"
        " owner TEXT NOT NULL,"
        " reason TEXT,"
        " scope_requested TEXT,"
        " status TEXT NOT NULL DEFAULT 'pending',"  # pending|approved|denied
        " scope TEXT,"
        " decided_by TEXT,"
        " decided_at INTEGER,"
        " granted_new INTEGER NOT NULL DEFAULT 0,"
        " expires_at INTEGER,"
        " revoked_at INTEGER,"
        " wake_pending INTEGER NOT NULL DEFAULT 0,"
        " inbox_task INTEGER,"
        " draft_id TEXT,"
        " created_at INTEGER NOT NULL,"
        " items_json TEXT,"
        " reply TEXT)")
    have = {r[1] for r in conn.execute("PRAGMA table_info(access_requests)")}
    for col, typ in _LATE_COLS.items():
        if col not in have:
            try:
                conn.execute(f"ALTER TABLE access_requests ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:  # a concurrent opener added it
                pass
    conn.execute("CREATE INDEX IF NOT EXISTS access_requests_open"
                 " ON access_requests(requester, resource, rid, status)")
    return conn


def _row(r: sqlite3.Row | None) -> dict | None:
    return {k: r[k] for k in _COLS} if r is not None else None


def get(request_id: str) -> dict | None:
    conn = _conn()
    try:
        return _row(conn.execute("SELECT * FROM access_requests WHERE id = ?",
                                 (str(request_id or ""),)).fetchone())
    finally:
        conn.close()


def list_for(email: str, *, limit: int = 50) -> list[dict]:
    """Requests this person made or must decide. Nobody else's."""
    me = _norm(email)
    conn = _conn()
    try:
        rows = conn.execute(
            "SELECT * FROM access_requests WHERE requester = ? OR owner = ?"
            " ORDER BY created_at DESC LIMIT ?", (me, me, int(limit))).fetchall()
    finally:
        conn.close()
    return [_row(r) for r in rows]


def connection_requests(email: str) -> tuple[list[dict], list[dict]]:
    """(waiting for my answer, asked by me) for shared sign-ins. "Waiting" goes
    by who owns the connection NOW, so a request outlives its first owner."""
    me = _norm(email)
    conn = _conn()
    try:
        rows = [_row(r) for r in conn.execute(
            "SELECT * FROM access_requests WHERE resource = 'connection' AND"
            " (status = 'pending' OR requester = ?) ORDER BY created_at DESC",
            (me,)).fetchall()]
    finally:
        conn.close()
    return ([r for r in rows if r["status"] == "pending" and r["requester"] != me
             and me in deciders_of("connection", r["rid"]) and not _app_replaced(r)],
            [r for r in rows if r["requester"] == me])


def latest_for(requester: str, resource: str, rid: str) -> dict | None:
    """The newest request ``requester`` filed for this exact resource, or None.
    What the no-access screen shows on load ("Request sent to ..." / declined),
    so reopening the page never offers a second ask for a pending one."""
    me = _norm(requester)
    if not me:
        return None
    conn = _conn()
    try:
        return _row(conn.execute(
            "SELECT * FROM access_requests WHERE requester = ? AND resource = ?"
            " AND rid = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (me, str(resource), str(rid))).fetchone())
    finally:
        conn.close()


def has_requesting_task(row: dict) -> bool:
    """False for a request a person filed from a screen rather than from a
    turn (the "You don't have access to this thread" page): there
    is no blocked task to post into or wake, so the answer goes to the
    requester's bell instead."""
    try:
        return int(row.get("task_number") or 0) > 0
    except (TypeError, ValueError):
        return False


def _update(request_id: str, *, only_pending: bool = False, **fields) -> bool:
    """Whether a row changed. ``only_pending``: an answer never replaces one."""
    if not fields:
        return False
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn = _conn()
    try:
        n = conn.execute(
            f"UPDATE access_requests SET {cols} WHERE id = ?"  # noqa: S608 — keys are ours
            + (" AND status = 'pending'" if only_pending else ""),
            (*fields.values(), request_id)).rowcount
        conn.commit()
        return n > 0
    finally:
        conn.close()


def items_of(row: dict) -> list[dict]:
    """The request's items: a bundle's list, or the single request as one."""
    raw = row.get("items_json")
    if raw:
        try:
            items = json.loads(raw)
            if isinstance(items, list) and items:
                return items
        except (TypeError, ValueError):
            pass
    return [{"resource": row["resource"], "rid": row["rid"], "label": row["label"],
             "owner": row["owner"],
             **({"question": row.get("reason") or ""} if row["resource"] == "decision" else {})}]


# --------------------------------------------------------------------------
# Who owns / can see what (always read live, never from the request text)
# --------------------------------------------------------------------------

def _task_owner(store, rid: str) -> tuple[dict | None, str]:
    try:
        n = int(str(rid).lstrip("#"))
    except (TypeError, ValueError):
        return None, ""
    st = store if store is not None else _system_store()
    if st is None:
        return None, ""
    task = _base(st).get_task(n)
    return task, _norm((task or {}).get("owner_email"))


def _vault_entry(rid: str) -> dict | None:
    try:
        return _vault().get_entry_safe(str(rid))  # REDACTED: no secret values
    except Exception:  # noqa: BLE001
        log.info("vault entry %s unreadable", rid, exc_info=True)
        return None


def _vault_owner(entry: dict | None) -> str:
    if not entry:
        return ""
    # An unowned (pre-per-user) entry belongs to the PRIMARY user alone.
    return _norm(entry.get("owner")) or _primary_email()


def deciders_of(kind: str, rid: str, *, store=None, owner: str = "") -> list[str]:
    """Everyone whose tap can decide this item, read live. [] = unknown."""
    try:
        if kind in ("app", "device"):
            return _share_cards().sharers_of(kind, rid)
        if kind == "app_owner":
            # add_owner is the RECORD owner's call (co-owners can't appoint).
            o = _norm(_org_apps()._owner_of(rid))  # noqa: SLF001
            return _org_apps().who_may_share(rid, [o]) if o else []
        if kind == "thread":
            _, o = _task_owner(store, rid)
            return [o] if o else []
        if kind == "vault":
            o = _vault_owner(_vault_entry(rid))
            return [o] if o else []
        if kind == "connection":
            return _conns().connection_approvers(rid) if _connection(rid) else []
        if kind == "decision":
            o = _norm(owner)
            return [o] if o and is_org_member(o) else []
    except Exception:  # noqa: BLE001
        log.info("deciders_of failed kind=%s rid=%s", kind, rid, exc_info=True)
    return []


def has_access(kind: str, rid: str, email: str, *, store=None) -> bool:
    """Same test the runtime choke points apply (app_runner, devices,
    task visibility, the vault read gate). A decision is never 'had'."""
    who = _norm(email)
    if not who:
        return False
    try:
        if kind == "app":
            return bool(_org_apps().can_view(rid, who))
        if kind == "device":
            return rid in (_devices().visible_device_ids(who) or set())
        if kind == "app_owner":
            oa = _org_apps()
            return who in [_norm(o) for o in (oa._owner_of(rid), *(oa.list_owners(rid) or []))]  # noqa: SLF001
        if kind == "thread":
            task, o = _task_owner(store, rid)
            if not task:
                return False
            st = store if store is not None else _system_store()
            return who == o or bool(_base(st).task_shared_with(int(task["task_number"]), who))
        if kind == "vault":
            entry = _vault_entry(rid)
            return bool(entry) and _vault_shares().can_view(
                entry, who, is_primary=_is_primary(who))
        if kind == "connection":
            return _conns().shared_session_denial(who, rid) is None
        return False
    except Exception:  # noqa: BLE001 — unknown = no access; the request still files
        log.info("has_access check failed kind=%s rid=%s", kind, rid, exc_info=True)
        return False


def _resolve_device(owner_hint: str, label_hint: str) -> tuple[str, str]:
    """A requester cannot list someone else's devices, so it names the owner
    (and, when they have several, a label like "Mac mini"). Exactly one match
    or a refusal that lists the labels to choose from."""
    owner = _norm(owner_hint)
    if "@" not in owner:
        raise AccessRequestError(
            "device_unspecified",
            "Name the device (its device_id) or its owner's email to request it.")
    owned = [d for d in (_devices().visible_devices(owner) or [])
             if _norm(d.get("owner_email")) == owner]
    hint = (label_hint or "").strip().lower()
    picks = [d for d in owned if hint and hint in str(d.get("label") or "").lower()] if hint else owned
    if len(picks) == 1:
        d = picks[0]
        return str(d.get("device_id")), str(d.get("label") or d.get("device_id"))
    labels = sorted({str(d.get("label") or "unnamed device") for d in owned})
    if not owned:
        raise AccessRequestError("no_such_device",
                                 f"{owner} has no paired devices to share.", 404)
    raise AccessRequestError(
        "device_ambiguous",
        f"{owner} has {len(owned)} devices; say which one (label).", 409,
        {"labels": labels})


def _resolve_vault(owner_hint: str, label_hint: str) -> tuple[str, str]:
    """By owner + label when the agent can't see the entry id. Unlike a
    device, an ambiguous match does NOT list the owner's entry labels back to
    the requester: those are the owner's to disclose."""
    owner = _norm(owner_hint)
    hint = (label_hint or "").strip().lower()
    if "@" not in owner or not hint:
        raise AccessRequestError(
            "vault_unspecified",
            "Name the vault entry (its id) or its owner's email plus the entry's label.")
    entries = _vault().list_entries(owner=owner, owner_is_primary=_is_primary(owner))
    picks = [e for e in entries if hint in str(e.get("label") or "").lower()]
    if len(picks) == 1:
        return str(picks[0].get("id")), str(picks[0].get("label") or picks[0].get("id"))
    if not picks:
        raise AccessRequestError("no_such_vault_entry",
                                 f"{owner} has no vault entry matching {label_hint!r}.", 404)
    raise AccessRequestError(
        "vault_ambiguous",
        f"{len(picks)} of {owner}'s vault entries match {label_hint!r}; use a more "
        "specific label.", 409)


def _label_for(kind: str, rid: str) -> str:
    """Its own stored name, never one the asker made up: the owner says yes to
    these words, and the yes shares what ``rid`` names."""
    try:
        if kind in ("app", "app_owner"):
            spec = _org_apps().get_spec(rid) or {}
            return str(spec.get("display_name") or rid)
        if kind == "device":
            row = _devices().get_device(rid) or {}
            return str(row.get("label") or rid)
        if kind == "thread":
            return f"thread #{str(rid).lstrip('#')}"
        if kind == "vault":
            return str((_vault_entry(rid) or {}).get("label") or rid)
        if kind == "connection":
            return str(getattr(_connection(rid), "display_name", "") or rid)
    except Exception:  # noqa: BLE001
        pass
    return rid


def _resolve_item(store, me: str, spec: dict, *, allow_self: bool = False) -> dict:
    """One requested thing -> ``{resource, rid, label, owner, ...}`` with the
    owner resolved from the store, never from the request. Raises."""
    kind = _norm(spec.get("resource"))
    if kind not in ITEM_RESOURCES:
        raise AccessRequestError(
            "bad_resource", f"resource must be one of {ITEM_RESOURCES}, not {kind!r}.")
    rid = str(spec.get("rid") or spec.get("id") or "").strip()
    owner_hint = str(spec.get("owner") or spec.get("to") or spec.get("recipient") or "")
    label = str(spec.get("label") or "")
    item: dict = {"resource": kind}

    if kind == "decision":
        to = _norm(owner_hint)
        question = str(spec.get("question") or spec.get("reason") or "").strip()
        if "@" not in to:
            raise AccessRequestError(
                "no_recipient", "A decision names who must decide: \"to\": <their email>.")
        if to == me and not allow_self:
            raise AccessRequestError("self_decision", "You can't ask yourself for a decision.", 409)
        if not is_org_member(to):
            raise AccessRequestError(
                "not_org_member",
                f"{to} isn't a member of this org; a decision can only be asked of an org member.",
                404)
        if not question:
            raise AccessRequestError(
                "no_question", "Say what needs deciding (\"question\"): one or two lines.")
        question = question[:MAX_QUESTION_CHARS]
        import hashlib  # noqa: WPS433
        item.update(rid="q-" + hashlib.sha1(f"{to}\n{question}".encode()).hexdigest()[:16],
                    label=(label or question)[:80], owner=to, question=question)
        return item

    if kind == "device" and not rid:
        rid, _ = _resolve_device(owner_hint, label)
    if kind == "vault" and not rid:
        rid, _ = _resolve_vault(owner_hint, label)
    if kind == "thread":
        rid = rid.lstrip("#")
        if not rid.isdigit():
            raise AccessRequestError("no_resource", "Say which thread (its task number) to request.")
    if kind == "connection":
        rid = rid.lower()
        if rid and _connection(rid, me) is None:
            raise AccessRequestError("no_such_resource",
                                     f"No {_WHAT[kind]} {rid!r} exists.", 404)
    if not rid:
        raise AccessRequestError("no_resource", f"Say which {_WHAT[kind]} to request (its id).")

    owners = deciders_of(kind, rid, store=store)
    if not owners:
        raise AccessRequestError("no_such_resource", f"No {_WHAT[kind]} {rid!r} exists.", 404)
    if kind != "app_owner" and me in owners:
        raise AccessRequestError("already_owner", f"You already own this {_WHAT[kind]}.", 409)
    if kind == "vault" and not is_org_member(me):
        raise AccessRequestError(
            "not_org_member", "Vault entries can only be shared with org members.", 403)
    if kind == "connection":
        no = _connection_refusal(rid, me)
        if no:
            raise AccessRequestError(*no)
    item.update(rid=rid, label=_label_for(kind, rid), owner=owners[0])
    if kind == "thread":
        task, _ = _task_owner(store, rid)
        item["title"] = str((task or {}).get("title") or (task or {}).get("user_message") or "")[:120]
    return item


def _mark(slug: str) -> str:
    """Which registration ``slug`` is now, naming nobody."""
    return _org_apps()._stamp_mark(slug)  # noqa: SLF001


def _resolve_marked(store, me: str, spec: dict, *, allow_self: bool) -> tuple[dict, str | None]:
    """``_resolve_item``, and which registration of the app it is about. Looking
    an app up can be what registers it (``app_seed``), so the clock cannot tell:
    it has to be the same one before and after its owner was read."""
    slug = str(spec.get("rid") or spec.get("id") or "").strip()
    if _norm(spec.get("resource")) == "connection":
        slug = slug.lower()
    if _norm(spec.get("resource")) not in _BY_SLUG or not slug:
        return _resolve_item(store, me, spec, allow_self=allow_self), None
    for _ in range(3):
        mark = _mark(slug)
        item = _resolve_item(store, me, spec, allow_self=allow_self)
        if _mark(slug) == mark:
            return item, mark
    raise AccessRequestError("app_changing", f"{slug!r} is being changed right now; "
                             "try again in a moment.", 409)


def _card_meta(row: dict) -> dict:
    items = items_of(row)
    return {
        "type": CARD_TYPE, "request_id": row["id"], "resource": row["resource"],
        "id": row["rid"], "label": row["label"], "requester": row["requester"],
        "owner": row["owner"],
        "task_number": row["task_number"] if has_requesting_task(row) else None,
        "reason": row["reason"] or "", "scope": row["scope_requested"] or "run",
        "run_grant_secs": run_grant_secs(), "draft_id": row["draft_id"],
        "items": [{"resource": it["resource"], "id": it["rid"], "label": it.get("label") or "",
                   **({"question": it["question"]} if it.get("question") else {}),
                   **({"title": it["title"]} if it.get("title") else {})}
                  for it in items],
        "run_capable": any(it["resource"] in RUN_SCOPED for it in items),
    }


INBOX_TITLE = "Access requests waiting on you"


def inbox_task_for(store, owner: str, *, now: int) -> int:
    """The owner's own thread for access requests: one per owner, owned by
    them, so the card is somewhere they can always open."""
    key = f"access-inbox-{_norm(owner)}"
    tn, _ = store.get_or_create_task(
        thread_ts=key, session_uuid=key, conversation_id=key, local_task_id=key,
        user_message=INBOX_TITLE, now=now, task_kind="dm_claude",
        owner_email=_norm(owner))
    return int(tn)


def _describe(item: dict) -> str:
    if item["resource"] == "decision":
        return f"a decision: {item.get('question') or item.get('label')}"
    name, rid = item.get("label") or item["rid"], item["rid"]
    return f"{_WHAT[item['resource']]} {name}" + ("" if item["resource"] == "thread" or name == rid else f" ({rid})")


# --------------------------------------------------------------------------
# File
# --------------------------------------------------------------------------

def create(store, *, requester: str, task_number: int, resource: str = "",
           rid: str = "", owner_hint: str = "", label: str = "",
           reason: str = "", scope: str = "run", now: int | None = None,
           items: list[dict] | None = None, question: str = "",
           notify: Callable[[dict, dict], Any] | None = None,
           allow_self: bool = False) -> dict:
    """File a request and put the card in front of the person it's for.

    ``items`` (a list of ``{resource, id, owner, label, question}``) files a
    BUNDLE: one card, one recipient. ``notify(row, meta)`` rings the
    recipient (injected so this module needs no web context). Returns the
    stored row plus ``duplicate`` / ``already`` flags. Raises
    AccessRequestError.

    ``allow_self`` lets PLATFORM code (never a turn: the HTTP route does not
    pass it) put a "decision" card in front of the same person who started
    the flow -- the SMS turn-on's charge approval, where the person who
    started the request may also be the one who decides it, as
    a separate, recorded tap."""
    now = int(now or time.time())
    me = _norm(requester)
    if "@" not in me:
        raise AccessRequestError("no_requester", "An access request needs a signed-in requester.", 401)
    scope = _norm(scope) or "run"
    if scope not in SCOPES:
        raise AccessRequestError("bad_scope", f"scope must be one of {SCOPES}.")

    if items:
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise AccessRequestError("bad_items", "items must be a list of objects.")
        if len(items) > MAX_BUNDLE_ITEMS:
            raise AccessRequestError(
                "too_many_items", f"A request carries at most {MAX_BUNDLE_ITEMS} items.")
        specs = [dict(i) for i in items]
    else:
        specs = [{"resource": resource, "rid": rid, "owner": owner_hint,
                  "label": label, "question": question or reason}]
    for s in specs:
        if _norm(s.get("resource")) == "bundle":
            raise AccessRequestError("bad_resource", "A bundle item can't itself be a bundle.")
        if _norm(s.get("resource")) == "decision" and not (s.get("question") or s.get("reason")):
            s["question"] = reason

    resolved: list[dict] = []
    seen: set = set()
    marks: dict[str, str] = {}
    for s in specs:
        it, mark = _resolve_marked(store, me, s, allow_self=allow_self)
        if mark and marks.setdefault(it["rid"], mark) != mark:
            raise AccessRequestError("app_changing", f"{it['rid']!r} is being changed right "
                                     "now; try again in a moment.", 409)
        key = (it["resource"], it["rid"])
        if key not in seen:
            seen.add(key)
            resolved.append(it)
    recipients = sorted({it["owner"] for it in resolved})
    if len(recipients) > 1:
        raise AccessRequestError(
            "bundle_mixed_recipients",
            "One request goes to one person; these items belong to "
            f"{', '.join(recipients)}. File one request per person.", 409,
            {"recipients": recipients})
    owner = recipients[0]

    # Drop what the requester already has; a decision is always open.
    todo = [it for it in resolved if not has_access(it["resource"], it["rid"], me, store=store)]
    if not todo:
        first = resolved[0]
        return {"already": True, "resource": first["resource"], "rid": first["rid"],
                "label": first["label"], "owner": owner, "status": "approved"}

    if len(todo) == 1:
        it = todo[0]
        kind, rid, label = it["resource"], it["rid"], it["label"]
        items_json = (json.dumps(todo) if (it.get("title") or len(resolved) > 1) else None)
        why = (it.get("question") if kind == "decision" else reason) or ""
    else:
        kind = "bundle"
        rid = "b-" + "+".join(sorted(f"{i['resource']}:{i['rid']}" for i in todo))[:180]
        label = "; ".join(i["label"] for i in todo)[:80]
        items_json = json.dumps(todo)
        why = reason

    conn = _conn()
    try:
        dup = conn.execute(
            "SELECT * FROM access_requests WHERE requester = ? AND resource = ?"
            " AND rid = ? AND status = 'pending'", (me, kind, rid)).fetchone()
        if dup is not None and _app_replaced(_row(dup)):
            old, dup = _row(dup), None      # it can no longer be approved: ask anew
        else:
            old = None
        if dup is not None:
            out = _row(dup)
            out["duplicate"] = True
            return out
        n_open = conn.execute(
            "SELECT COUNT(*) FROM access_requests WHERE requester = ?"
            " AND status = 'pending'", (me,)).fetchone()[0]
    finally:
        conn.close()
    if old:
        with _one_answer():
            _update(old["id"], only_pending=True, status="denied", decided_at=now)
        settle_card(store, get(old["id"]))
        n_open -= 1
    if n_open >= MAX_PENDING_PER_REQUESTER:
        raise AccessRequestError(
            "too_many_pending",
            f"You already have {n_open} access requests waiting; wait for those first.", 429)

    rq_id = "ar_" + uuid.uuid4().hex[:16]
    inbox = inbox_task_for(store, owner, now=now)
    row = {
        "id": rq_id, "requester": me, "task_number": int(task_number),
        "resource": kind, "rid": rid, "label": label, "owner": owner,
        "reason": (why or "").strip()[:MAX_QUESTION_CHARS if kind == "decision" else 500],
        "scope_requested": scope if any(i["resource"] in RUN_SCOPED for i in todo) else "standing",
        "status": "pending", "scope": None, "decided_by": None,
        "decided_at": None, "granted_new": 0, "expires_at": None,
        "revoked_at": None, "wake_pending": 0, "inbox_task": inbox,
        "draft_id": f"access-{rq_id}", "created_at": now,
        "items_json": items_json, "reply": None,
    }
    conn = _conn()
    try:
        conn.execute(f"INSERT INTO access_requests ({', '.join(_COLS)}, app_marks)"  # noqa: S608
                     f" VALUES ({', '.join('?' for _ in _COLS)}, ?)",
                     (*(row[c] for c in _COLS), json.dumps(marks)))
        conn.commit()
    finally:
        conn.close()

    meta = _card_meta(row)
    if kind == "decision":
        owner_line = f"{me} needs your decision: {row['reason']}"
        asker_line = (f"❓ Asked {owner} to decide: **{row['reason'][:200]}**. This thread "
                      "picks the work back up as soon as they answer.")
    elif kind == "bundle":
        owner_line = (f"{me} is asking you for {len(todo)} things: "
                      + "; ".join(_describe(i) for i in todo)
                      + (f". Why: {row['reason']}" if row["reason"] else "."))
        asker_line = (f"🔐 Asked {owner} for {len(todo)} things ("
                      + "; ".join(_describe(i) for i in todo)
                      + "). This thread picks the work back up as soon as they decide.")
    else:
        owner_line = (f"{me} is asking for access to your {_WHAT[kind]} {label}"
                      + (f": {row['reason']}" if row["reason"] else "."))
        if kind == "connection":
            owner_line += ("\n\nIf you approve, their Neo can act through this sign-in "
                           "until you take it back on the Integrations page.")
        asker_line = (f"🔐 Asked {owner} for access to the {_WHAT[kind]} **{label}**. "
                      "This thread picks the work back up as soon as they approve.")
    store.append_vulcan_message(
        task_number=inbox, author="echo", source="vulcan", kind="draft",
        body=owner_line, draft_id=row["draft_id"], draft_meta_json=json.dumps(meta), now=now)
    if has_requesting_task(row):
        store.append_vulcan_message(
            task_number=int(task_number), author="echo", source="vulcan",
            body=asker_line, now=now)
    if notify is not None:
        try:
            notify(row, meta)
        except Exception:  # noqa: BLE001 — the card is already in their thread
            log.warning("access request %s: notify failed", rq_id, exc_info=True)
    log.warning("access request %s: %s asks %s for %s %s (task %s)",
                rq_id, me, owner, kind, rid, task_number)
    return row


# --------------------------------------------------------------------------
# Decide
# --------------------------------------------------------------------------

def close_pending(store, requester: str, *, now: int | None = None) -> int:
    """Close what a removed person was still asking for, so a later tap on an
    old card gives them nothing. How many that was. An answer already being
    saved is waited for: what it opened is there for the caller to take away."""
    with _one_answer():
        return _close_pending(store, requester, now)


def _close_pending(store, requester: str, now: int | None) -> int:
    conn = _conn()
    try:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM access_requests WHERE requester = ? AND status = 'pending'",
            (_norm(requester),))]
    finally:
        conn.close()
    failed = None
    for rq_id in ids:
        try:
            _take_back(store, rq_id)
        except AccessRequestError as e:     # closed all the same
            failed = e
        _update(rq_id, only_pending=True, status="denied",
                decided_at=int(now or time.time()))
        settle_card(store, get(rq_id))
    if failed:
        raise failed
    return len(ids)


def _open_note(store, items: list[dict], grantee: str, me: str) -> str:
    """What this yes is about to open that was not open before. Saved before
    anything is, so a yes that fails or dies half way can be taken back
    exactly: all it opened, and nothing the person had by another way."""
    new = []
    for it in items:
        if it["resource"] == "decision" or has_access(
                it["resource"], it["rid"], grantee, store=store):
            continue
        n = {"resource": it["resource"], "rid": it["rid"]}
        if it["resource"] in ("app", "app_owner"):
            n["_app"] = _org_apps().record_stamp(it["rid"])
        if it["resource"] == "app_owner":
            n["_viewed"] = grantee in [_norm(e) for e in _org_apps().list_shares(it["rid"])]
        new.append(n)
    return json.dumps({"by": me, "items": new})


def _stamp(slug: str) -> list | None:
    s = _org_apps().record_stamp(slug)
    return list(s) if s else None


def _take_back(store, request_id: str) -> None:
    """Undo what an unfinished yes to this request opened. Called with the
    answer lock held. The note stays until every part is undone."""
    conn = _conn()
    try:
        r = conn.execute("SELECT requester, opening FROM access_requests WHERE id = ?",
                         (request_id,)).fetchone()
    finally:
        conn.close()
    if r is None or not r["opening"]:
        return
    note = json.loads(r["opening"])
    left = 0
    for it in reversed(note["items"]):
        try:
            if "_app" in it and it["_app"] != _stamp(it["rid"]):
                continue        # that app is gone, and its shares with it
            try:
                _undo(store, it, r["requester"], note["by"])
            except PermissionError:         # it has changed hands since
                now = deciders_of(it["resource"], it["rid"], store=store)
                if not now:
                    raise
                _undo(store, it, r["requester"], now[0])
        except Exception:  # noqa: BLE001 — the others still have to go
            log.error("access request %s: could not take back %s %s",
                      request_id, it["resource"], it["rid"], exc_info=True)
            left += 1
    if left:
        raise AccessRequestError(
            "not_taken_back", "An earlier answer to this request stopped half way "
            "and could not be undone yet; try again in a moment.", 503)
    _update(request_id, opening=None)


def _take_back_unfinished(store) -> set[tuple[str, str]]:
    """The same for every request. Called with the answer lock held, so
    whoever was answering has ended. What is still open: (person, thing)."""
    conn = _conn()
    try:
        rows = [tuple(r) for r in conn.execute(
            "SELECT id, requester, opening FROM access_requests"
            " WHERE opening IS NOT NULL")]
    finally:
        conn.close()
    left: set[tuple[str, str]] = set()
    for rq_id, who, note in rows:
        try:
            _take_back(store, rq_id)
        except Exception:  # noqa: BLE001 — logged there; the next pass tries again
            log.warning("access request %s: an unfinished yes is still open", rq_id)
            left |= {(who, str(it["rid"])) for it in json.loads(note)["items"]}
    return left


def _grant(store, item: dict, grantee: str, me: str, mark: str | None = None) -> int:
    """Run the existing grant primitive for one item, as the decider.
    ``mark``: which registration of the app the yes was about.
    Returns 1 when a NEW grant was made (so expiry may revoke it)."""
    kind, rid = item["resource"], item["rid"]
    if kind == "decision" or has_access(kind, rid, grantee, store=store):
        return 0
    try:
        if kind in ("app", "device"):
            res = _share_cards().execute(
                {"type": "share", "resource": kind, "id": rid, "grantee": grantee,
                 "app_mark": mark}, me)
            return 0 if res.get("already") else 1
        if kind == "app_owner":
            oa = _org_apps()
            # add_owner alone does not grant VIEW: always share too, and first,
            # so a failure in between makes nobody a co-owner.
            viewed = grantee in [_norm(e) for e in oa.list_shares(rid)]
            if not viewed:
                oa.share_app(rid, grantee, actor=me, mark=mark)
            try:
                oa.add_owner(rid, grantee, actor=me, mark=mark)
            except Exception:
                if not viewed:
                    oa.revoke_share(rid, grantee, actor=me)
                raise
            return 1
        if kind == "thread":
            st = store if store is not None else _system_store()
            if st is None:
                raise AccessRequestError("store_unavailable",
                                         "The thread share couldn't be saved; try again.", 503)
            _base(st).share_task(int(rid), grantee, shared_by=me, via="access_request")
            return 1
        if kind == "vault":
            entry = _vault_entry(rid)
            if not entry:
                raise AccessRequestError("no_such_resource", "That vault entry is gone.", 404)
            _vault_shares().share_entry(entry, email=grantee, actor=me,
                                        actor_is_primary=_is_primary(me))
            return 1
        if kind == "connection":
            no = _connection_refusal(rid, grantee)
            if no:
                raise AccessRequestError(*no)
            st = store if store is not None else _system_store()
            if st is None:
                raise AccessRequestError("store_unavailable",
                                         "The yes couldn't be saved; try again.", 503)
            _base(st).grant_connection(me, grantee, rid, granted_by=me, app_mark=mark)
            if not has_access(kind, rid, grantee, store=store):
                _base(st).revoke_connection_grant(me, grantee, rid)
                raise AccessRequestError(
                    "grant_failed", f"{grantee} still can't use this sign-in: "
                    f"{_conns().shared_session_denial(grantee, rid)}", 409)
            return 1
    except AccessRequestError:
        raise
    except PermissionError as e:
        raise AccessRequestError("not_owner", "Only the owner can grant this.", 403) from e
    except ValueError as e:
        raise AccessRequestError("grant_failed", f"The grant was refused: {e}", 409) from e
    except _share_cards().ShareCardError as e:
        raise AccessRequestError("grant_failed", str(e), 409) from e
    return 0


def decide(request_id: str, **kw) -> dict:
    """The recipient's tap. See ``_decide``. One at a time, so a yes and a no
    pressed together cannot both read "pending" and leave a grant behind a
    request that says it was declined."""
    with _one_answer():
        return _decide(request_id, **kw)


def _decide(request_id: str, *, clicker: str | None, decision: str,
           scope: str | None = None, now: int | None = None, reply: str = "",
           items: list[int] | None = None, store=None) -> dict:
    """The recipient's tap. Only a CURRENT owner of every item (read live from
    the store; for a decision, the person it was asked of) may decide.
    ``items`` (indices) approves just those items of a bundle and denies the
    rest. ``reply`` is relayed to the requesting task. Returns the row."""
    now = int(now or time.time())
    row = get(request_id)
    if not row:
        raise AccessRequestError("not_found", "That access request doesn't exist.", 404)
    decision = _norm(decision)
    if decision not in DECISIONS:
        raise AccessRequestError("bad_decision", f"decision must be one of {DECISIONS}.")
    me = _norm(clicker)
    if not me:
        raise AccessRequestError(
            "no_clicker", "An access request is decided in the Neo app by the "
            "person it was sent to.", 401)
    if row["status"] != "pending":
        raise AccessRequestError(
            "already_decided", f"This request was already {row['status']}.", 409,
            {"status": row["status"]})
    its = items_of(row)
    marks = _marks_of(request_id)
    # Read before the check: what is granted below is for the app checked here.
    now_marks = {it["rid"]: _mark(it["rid"]) for it in its if it["resource"] in _BY_SLUG}
    for it in its:
        owners = deciders_of(it["resource"], it["rid"], store=store, owner=it.get("owner") or "")
        if me not in owners:
            who = owners[0] if owners else row["owner"]
            if it["resource"] == "decision":
                msg = f"Only {who} can answer this - it was asked of them."
            else:
                msg = f"Only {who} can decide this - it's their {_WHAT[it['resource']]}."
            raise AccessRequestError("not_owner", msg, 403)
        if decision == "approve" and not _same_app(it, row, marks):
            raise AccessRequestError(
                "app_replaced", f"This request was for an earlier app called {it['rid']!r}, "
                "which was deleted. It has to be asked for again.", 409)
    reply = (reply or "").strip()[:MAX_REPLY_CHARS] or None

    picked: set[int] = set(range(len(its)))
    if decision == "approve" and items is not None:
        try:
            picked = {int(i) for i in items}
        except (TypeError, ValueError):
            raise AccessRequestError("bad_items", "items must be item numbers.") from None
        if not picked.issubset(range(len(its))):
            raise AccessRequestError("bad_items", f"items must be between 0 and {len(its) - 1}.")
    # A yes that died half way left what it had opened but no answer. This is
    # the answer now, so it starts from what there was before. Those of other
    # requests go first too, or this yes would take what they left for its own.
    left = _take_back_unfinished(store)
    _take_back(store, request_id)
    if decision == "approve" and any(
            (row["requester"], str(its[i]["rid"])) in left for i in picked):
        raise AccessRequestError(
            "not_taken_back", "An earlier answer about the same thing stopped half "
            "way and could not be undone yet; try again in a moment.", 503)
    if decision == "deny" or not picked:
        for it in its:
            it["status"] = "denied"
        _update(request_id, only_pending=True, status="denied", decided_by=me,
                decided_at=now, wake_pending=1, reply=reply,
                items_json=json.dumps(its) if row.get("items_json") else None)
        return get(request_id)

    scope = _norm(scope) or row["scope_requested"] or "run"
    if scope not in SCOPES:
        raise AccessRequestError("bad_scope", f"scope must be one of {SCOPES}.")
    if not any(its[i]["resource"] in RUN_SCOPED for i in picked):
        scope = "standing"  # nothing time-boxable was approved
    grantee = row["requester"]
    granted_new = 0
    _update(request_id, only_pending=True, opening=_open_note(
        store, [its[i] for i in sorted(picked)], grantee, me))
    try:
        for i, it in enumerate(its):
            if i not in picked:
                it["status"] = "denied"
                continue
            g = _grant(store, it, grantee, me, now_marks.get(it["rid"]))
            it["status"], it["granted_new"] = "approved", g
            if it["resource"] in RUN_SCOPED:
                granted_new |= g
        if not _update(request_id, only_pending=True, status="approved", scope=scope,
                       decided_by=me, decided_at=now, granted_new=granted_new,
                       expires_at=(now + run_grant_secs()) if scope == "run" else None,
                       wake_pending=1, reply=reply, opening=None,
                       items_json=json.dumps(its) if row.get("items_json") else None):
            raise AccessRequestError(
                "already_decided", "This request was already answered.", 409)
    except Exception:
        # Nothing was approved, so no part of it may stay open. What cannot be
        # taken back now is tried again by the sweep.
        try:
            _take_back(store, request_id)
        except Exception:  # noqa: BLE001 — the first failure is the one to tell
            log.error("access request %s: still partly open", request_id, exc_info=True)
        raise
    log.warning("access request %s approved (%s, %d/%d items) by %s",
                request_id, scope, len(picked), len(its), me)
    return get(request_id)


def _marks_of(request_id: str) -> dict | None:
    """Which registrations this request was about, or None for a request filed
    before that was kept."""
    conn = _conn()
    try:
        r = conn.execute("SELECT app_marks FROM access_requests WHERE id = ?",
                         (request_id,)).fetchone()
    finally:
        conn.close()
    return json.loads(r["app_marks"]) if r and r["app_marks"] else None


def _same_app(item: dict, row: dict, marks: dict | None) -> bool:
    """Whether the app now called this is the one that was asked for."""
    if item["resource"] not in _BY_SLUG:
        return True
    return _org_apps().same_registration(
        item["rid"], None if marks is None else marks.get(item["rid"]) or "none", row["created_at"])


def _app_replaced(row: dict) -> bool:
    """Whether an app this request asks for is another one than when it was filed."""
    marks = _marks_of(row["id"])
    return any(not _same_app(it, row, marks) for it in items_of(row))


def settle_card(store, row: dict) -> None:
    """Mark the recipient's card decided, so it stops asking and the bell closes."""
    if not row or not row.get("inbox_task") or not row.get("draft_id"):
        return
    try:
        d = store.get_vulcan_draft(int(row["inbox_task"]), row["draft_id"])
        meta = json.loads((d or {}).get("draft_meta_json") or "{}")
        meta["decision"] = row["status"]
        meta["decided_scope"] = row.get("scope")
        if row.get("reply"):
            meta["reply"] = row["reply"]
        meta["item_status"] = [it.get("status") or row["status"] for it in items_of(row)]
        if row["status"] == "approved":
            meta["sent"] = True
        else:
            meta["dismissed"] = True
        store.update_vulcan_draft(int(row["inbox_task"]), row["draft_id"],
                                  draft_meta_json=json.dumps(meta))
    except Exception:  # noqa: BLE001
        log.warning("access request %s: settle card failed", row.get("id"), exc_info=True)


# --------------------------------------------------------------------------
# Sweep: wake the blocked task, post refusals, expire run-scoped grants
# --------------------------------------------------------------------------

def _scope_text(row: dict) -> str:
    if row.get("scope") == "standing":
        return "standing share"
    hrs = max(1, round(run_grant_secs() / 3600))
    return f"this run only, about {hrs}h"


def _reply_text(row: dict) -> str:
    r = (row.get("reply") or "").strip()
    if not r:
        return ""
    quoted = "\n".join("> " + ln for ln in r.splitlines())
    return f"\n\n{row['decided_by']} replied (their words, quoted):\n{quoted}"


def _is_legacy_single(row: dict) -> bool:
    return row["resource"] in RUN_SCOPED and not row.get("items_json")


def wakes_on_deny(row: dict) -> bool:
    """A refused DECISION is an answer the work must act on (do it the other
    way, stop, ask someone else), so it wakes the task like an approval.
    A refused access grant stays a note."""
    return any(it["resource"] == "decision" for it in items_of(row))


def wake_body(row: dict) -> str:
    rid = f" (access request {row['id']})"
    if _is_legacy_single(row):
        what = _WHAT[row["resource"]]
        return (f"🔓 **Access approved**: {row['decided_by']} approved the {what} "
                f"**{row['label']}** for {row['requester']} ({_scope_text(row)}). "
                "Pick the work that was blocked back up now"
                + (f": {row['reason']}" if row.get("reason") else ".")
                + _reply_text(row) + rid)
    its = items_of(row)
    approved = row["status"] == "approved"
    if row["resource"] == "decision":
        q = its[0].get("question") or row.get("reason") or row["label"]
        verdict = "approved" if approved else "declined"
        head = "✅" if approved else "⛔"
        return (f"{head} **Decision {verdict}**: {row['decided_by']} {verdict} "
                f"the request from {row['requester']}: \"{q}\"."
                + _reply_text(row)
                + "\n\nContinue the work that was waiting on this decision, following "
                  "their answer" + (" and reply." if row.get("reply") else ".") + rid)
    lines = []
    for it in its:
        st = it.get("status") or row["status"]
        mark = "✅ approved" if st == "approved" else "⛔ declined"
        lines.append(f"- {mark}: {_describe(it)}")
    head = ("🔓 **Request answered**" if approved else "⛔ **Request declined**")
    tail = ("Pick the work that was blocked back up now with what was approved; "
            "don't re-file what was declined." if approved else
            "Nothing was granted; continue without it or ask them directly.")
    return (f"{head}: {row['decided_by']} decided {row['requester']}'s request"
            + (f" ({_scope_text(row)})" if approved and any(
                i["resource"] in RUN_SCOPED and i.get("status") == "approved" for i in its) else "")
            + ":\n" + "\n".join(lines)
            + (f"\n\nWhy it was asked: {row['reason']}" if row.get("reason") else "")
            + _reply_text(row) + "\n\n" + tail + rid)


def deny_body(row: dict) -> str:
    if row["resource"] == "bundle":
        what = "these items"
    else:
        what = f"the {_WHAT[row['resource']]} **{row['label']}**"
    return (f"⛔ **Access denied**: {row['decided_by']} declined access to {what} "
            f"for {row['requester']}. Neo won't retry this; "
            f"ask {row['owner']} directly if it's still needed." + _reply_text(row))


def _revoke_one(kind: str, rid: str, who: str, owner: str) -> None:
    if kind == "app":
        oa = _org_apps()
        try:
            oa.revoke_share(rid, who, actor=owner)
        except PermissionError:
            # Ownership moved since the grant: remove exactly the row we made.
            conn = oa._conn()  # noqa: SLF001
            try:
                conn.execute("DELETE FROM org_app_shares WHERE slug = ? AND email = ?",
                             (rid, who))
                conn.commit()
            finally:
                conn.close()
            oa._bump_registry_cache()  # noqa: SLF001
    elif kind == "device":
        _devices().revoke_device_share(rid, who)


def _undo(store, item: dict, who: str, me: str) -> None:
    """Take back one grant, whatever its kind; no harm if it was never made."""
    kind, rid = item["resource"], item["rid"]
    if kind in RUN_SCOPED:
        _revoke_one(kind, rid, who, me)
    elif kind == "app_owner":
        _org_apps().remove_owner(rid, who, actor=me)
        if not item.get("_viewed"):
            _revoke_one("app", rid, who, me)
    elif kind == "vault":
        entry = _vault_entry(rid)
        if entry:
            _vault_shares().unshare_entry(entry, email=who, actor=me,
                                          actor_is_primary=_is_primary(me))
    elif kind in ("thread", "connection"):
        st = store if store is not None else _system_store()
        if st is None:
            raise AccessRequestError("store_unavailable",
                                     "The change couldn't be saved; try again.", 503)
        if kind == "thread":
            _base(st).unshare_task(int(rid), who)
        else:
            _base(st).revoke_connection_grant(me, who, rid)


def _revoke(row: dict) -> None:
    """Undo only the run-scoped grants THIS request created."""
    if _is_legacy_single(row):
        _revoke_one(row["resource"], row["rid"], row["requester"], row["owner"])
        return
    for it in items_of(row):
        if it["resource"] in RUN_SCOPED and it.get("granted_new") and it.get("status") == "approved":
            _revoke_one(it["resource"], it["rid"], row["requester"], row["owner"])


def sweep(store, *, wake: Callable[[dict], bool], now: int | None = None) -> dict:
    """One pass. ``wake(row) -> bool`` dispatches the requesting task's turn;
    False leaves the row for the next pass (a wake that didn't become a turn
    hasn't happened)."""
    now = int(now or time.time())
    out = {"woken": 0, "denied": 0, "revoked": 0}
    conn = _conn()
    try:
        due = [_row(r) for r in conn.execute(
            "SELECT * FROM access_requests WHERE wake_pending = 1 ORDER BY decided_at").fetchall()]
        expired = [_row(r) for r in conn.execute(
            "SELECT * FROM access_requests WHERE status = 'approved' AND scope = 'run'"
            " AND granted_new = 1 AND revoked_at IS NULL AND expires_at <= ?",
            (now,)).fetchall()]
        unfinished = conn.execute(
            "SELECT 1 FROM access_requests WHERE opening IS NOT NULL").fetchone()
    finally:
        conn.close()
    if unfinished:
        try:
            with _one_answer():
                _take_back_unfinished(store)
        except AccessRequestError:      # one is being saved: the next pass
            log.info("access requests: an answer is still being saved")
    for row in due:
        settle_card(store, row)
        try:
            if not has_requesting_task(row):
                # Filed from a screen, not a turn: nothing to post into or
                # wake. ``wake`` tells the requester the outcome instead.
                if not wake(row):
                    continue
                out["woken" if row["status"] == "approved" else "denied"] += 1
            elif row["status"] == "denied" and not wakes_on_deny(row):
                store.append_vulcan_message(
                    task_number=int(row["task_number"]), author="echo",
                    source="vulcan", body=deny_body(row), now=now)
                out["denied"] += 1
            elif not wake(row):
                continue
            else:
                out["woken"] += 1
            _update(row["id"], wake_pending=0)
        except Exception:  # noqa: BLE001
            log.warning("access request %s: wake failed", row["id"], exc_info=True)
    for row in expired:
        try:
            _revoke(row)
            _update(row["id"], revoked_at=now)
            if not has_requesting_task(row):
                out["revoked"] += 1
                continue
            store.append_vulcan_message(
                task_number=int(row["task_number"]), author="echo", source="vulcan",
                body=(f"⌛ The run-only access {row['owner']} gave {row['requester']} "
                      f"to **{row['label']}** has ended. File a new access request "
                      "if it's needed again."), now=now)
            out["revoked"] += 1
        except Exception:  # noqa: BLE001
            log.warning("access request %s: revoke failed", row["id"], exc_info=True)
    return out
