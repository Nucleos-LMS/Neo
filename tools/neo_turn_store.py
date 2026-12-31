#!/usr/bin/env python3
"""The store a running turn is allowed to see — scoped to the turn's requester.

Inside a Neo turn ``NEO_TURN_TOKEN`` names the task and the requester the
host dispatched it for (neo/core/turn_principal). This CLI verifies the token
and answers from a ``ScopedStore`` for that requester: their own tasks, the
legacy primary-only rows if they are the primary user, and what is shared
with them. A bare ``Store(...)`` opened inside a turn is refused
(storage.InTurnUnscopedStore); this is the door.

    tools/neo_turn_store.py search "topic words"      # tasks by topic
    tools/neo_turn_store.py task 12                   # one task (None if not yours)
    tools/neo_turn_store.py messages 3128 --limit 40  # its thread
    tools/neo_turn_store.py whoami                    # the principal

``--all-owners`` widens ``search`` across the org — only when the token's
requester is a super admin, and it writes a ``turn_audit`` row every time.
Output is JSON lines. From Python (the reminders snippet):

    from neo_turn_store import turn_store, principal
    s = turn_store()                     # ScopedStore for this turn
    principal()["requester"]             # the requester's email

Outside a turn (no token) every entry point exits 2 with a plain message;
nothing here ever falls back to an unscoped store.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.core import turn_principal as tp  # noqa: E402


def _primary_email() -> str:
    """The instance's primary user from org settings ("" when unconfigured)."""
    from neo.web.org_settings import primary_user_email
    return primary_user_email()


class NotATurn(RuntimeError):
    pass


class TurnStoreUnreachable(NotATurn, ConnectionError):
    """The turn store never judged the token: nothing answered (the web
    service is restarting) or it failed with a 5xx. Worth trying again, unlike
    a refusal. ``maybe_sent`` is False only when the connection was refused,
    so the request certainly did not land."""
    turn_store_unreachable = True

    def __init__(self, msg: str, maybe_sent: bool = True):
        super().__init__(msg)
        self.maybe_sent = maybe_sent


def refusal_hint(err: str) -> str:
    """What to DO about a refused turn token, from the server's reason.
    "" when there is nothing actionable to add."""
    if "(expired)" in err:
        return (". This NEO_TURN_TOKEN has expired: turn tokens live 6h from "
                "when the session (or detached job) got them. A new message in "
                "the thread starts a turn with a fresh token; a detached job "
                "picks one up from `neo detach rearm <job>` run in a live turn.")
    if "(bad_signature)" in err:
        return (". The token was not signed with this host's session secret "
                "(another box, or a secret that changed since it was minted). "
                "Run the command from a turn on this host.")
    if "(malformed)" in err:
        return ". NEO_TURN_TOKEN is not a turn token; do not set it by hand."
    return ""


def principal() -> dict:
    """The turn's verified principal: {task_number, requester, expires_at}.

    Local verification needs VULCAN_SESSION_SECRET, which scrub_turn_env
    strips from member turns (phase 3). When the local check cannot verify
    but the loopback store URL is present, the SERVER is the verifier: its
    ``whoami`` answers only for a token signed with the real secret, so a
    successful round-trip IS the verification."""
    p = tp.from_env()
    if p:
        return p
    token = (os.environ.get(tp.ENV) or "").strip()
    url = (_url_env() or "").strip()
    if token and url:
        try:
            who = RemoteTurnStore(url, token).whoami()
        except TurnStoreUnreachable:
            raise  # an outage is not a verdict on the token
        except (PermissionError, OSError, ValueError) as e:
            raise NotATurn(f"turn token refused by the turn store: {e}"
                           + refusal_hint(str(e))) from e
        if isinstance(who, dict) and who.get("task_number") is not None:
            return who
    # Only this process's own verdict when it holds the real secret: without
    # it, check() signs with a random boot key and would call every genuine
    # token a bad signature.
    why = (tp.check(token)[1]
           if token and (os.environ.get("VULCAN_SESSION_SECRET") or "").strip() else "")
    if why in ("expired", "malformed", "bad_signature"):
        raise NotATurn(f"turn token refused locally: turn_token_invalid ({why})"
                       + refusal_hint(f"({why})"))
    raise NotATurn("not inside a Neo turn (no valid NEO_TURN_TOKEN); "
                   "this store is only for turns")


def _db_path() -> Path:
    from neo.core.storage import default_state_db  # noqa: WPS433
    return Path(default_state_db())


def _base():
    from neo.core.storage import Store  # noqa: WPS433
    return Store.system(_db_path(), reason="turn-scoped store (neo_turn_store)")


URL_ENV = "NEO_TURN_STORE_URL"  # legacy ECHO_TURN_STORE_URL read as fallback


def _url_env() -> str | None:
    from neo.core.config import env_get  # noqa: WPS433
    return env_get(URL_ENV)


class RemoteTurnStore:
    """The same four reads as the in-process ScopedStore, served by the web app's
    ``/internal/turn/store`` over loopback with this turn's token. This is
    the ONLY transport once a turn runs as its own OS user (phase 3): the
    database file is 0640 to the worker and the turn is not the worker."""

    def __init__(self, url: str, token: str):
        self.url, self.token = url, token

    def _call(self, cmd: str, **args):
        import http.client
        import urllib.error
        import urllib.request

        body = json.dumps({"cmd": cmd, **args}).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=body, method="POST",
            headers={"Content-Type": "application/json", tp.HEADER: self.token},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                out = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                out = json.loads(e.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                out = {"ok": False, "error": f"http_{e.code}"}
            if e.code >= 500:
                raise TurnStoreUnreachable(
                    "turn store unreachable: "
                    f"{out.get('error') if isinstance(out, dict) else None} "
                    f"(http {e.code})") from e
        except (OSError, http.client.HTTPException) as e:
            refused = isinstance(getattr(e, "reason", e), ConnectionRefusedError)
            raise TurnStoreUnreachable(f"turn store unreachable: {e}",
                                       maybe_sent=not refused) from e
        if not out.get("ok"):
            err = out.get("error") or "refused"
            why = out.get("reason")
            raise PermissionError(f"turn store: {err}" + (f" ({why})" if why else ""))
        return out.get("result")

    def search_tasks_by_topic(self, topic: str, limit: int = 20, **_ignored):
        return self._call("search", topic=topic, limit=int(limit)) or []

    def get_task(self, task_number: int):
        return self._call("task", task_number=int(task_number))

    def list_vulcan_messages(self, task_number: int, limit: int = 500):
        return self._call("messages", task_number=int(task_number), limit=int(limit)) or []

    def whoami(self):
        return self._call("whoami")

    # ---- the reminders snippet's surface (neo/core/reminders duck-types
    # these four onto whatever turn_store() returned) --------------------

    def get_user_settings(self, user_email=None):
        return self._call("user_settings") or {}

    def create_reminder(self, **kw):
        return int(self._call("create_reminder", **_jsonable(kw)))

    def list_reminders(self, *, user_email=None, status="pending", limit=50):
        if isinstance(status, tuple):
            status = list(status)
        return self._call("list_reminders", status=status, limit=int(limit)) or []

    def cancel_reminder(self, reminder_id, user_email=None):
        return bool(self._call("cancel_reminder", reminder_id=int(reminder_id)))

    # ---- continuations (tools/continuation.py rides these; the server
    # pins the wake to the token's own task) ------------------------------

    def create_continuation(self, **kw):
        return self._call("create_continuation", **_jsonable(kw))

    def list_continuations(self, *, user_email=None, status="pending", limit=50, **_ignored):
        if isinstance(status, tuple):
            status = list(status)
        return self._call("list_continuations", status=status, limit=int(limit)) or []

    def cancel_continuation(self, continuation_id, user_email=None):
        return bool(self._call("cancel_continuation",
                               continuation_id=int(continuation_id)))


def _jsonable(kw: dict) -> dict:
    """Reminder kwargs cross the wire as JSON; datetimes become isoformat."""
    out = {}
    for k, v in kw.items():
        out[k] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


def turn_store():
    """A store scoped to this turn's requester (primary semantics when the
    turn had no resolved requester — exactly the env var's meaning).

    Remote (loopback, token) whenever NEO_TURN_STORE_URL (or legacy ECHO_) is set — every
    turn since phase 3; the server verifies the token, so no local secret
    is needed. In-process only for a turn that can still open the file
    (a super admin's, until they are isolated too)."""
    url = (_url_env() or "").strip()
    if url:
        token = (os.environ.get(tp.ENV) or "").strip()
        if not token:
            raise NotATurn("not inside a Neo turn (no NEO_TURN_TOKEN); "
                           "this store is only for turns")
        return RemoteTurnStore(url, token)
    p = principal()
    base = _base()
    who = p.get("requester") or _primary_email()
    return base.for_owner(who)


def _is_super(base, email: str | None) -> bool:
    if not email:
        return False
    try:
        row = base.get_user(email)
        return bool(row and str(row.get("role") or "").lower() in ("super_admin", "owner"))
    except Exception:  # noqa: BLE001
        return False


def _emit(rows) -> None:
    for r in rows:
        print(json.dumps(r, default=str))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search"); s.add_argument("topic"); s.add_argument("--limit", type=int, default=20)
    t = sub.add_parser("task"); t.add_argument("task_number", type=int)
    m = sub.add_parser("messages"); m.add_argument("task_number", type=int); m.add_argument("--limit", type=int, default=40)
    sub.add_parser("whoami")
    a = ap.parse_args(argv)
    try:
        p = principal()
    except NotATurn as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    if a.cmd == "whoami":
        print(json.dumps(p)); return 0
    store = turn_store()
    if a.cmd == "search":
        rows = store.search_tasks_by_topic(a.topic, limit=a.limit)
        _emit({k: r.get(k) for k in ("task_number", "task_kind", "ai_title", "summary", "user_message", "owner_email", "last_active_at")}
              for r in rows)
        return 0
    if a.cmd == "task":
        row = store.get_task(a.task_number)
        print(json.dumps(row, default=str)); return 0
    if a.cmd == "messages":
        if store.get_task(a.task_number) is None:
            print("null"); return 0
        rows = store.list_vulcan_messages(a.task_number)
        _emit({k: r.get(k) for k in ("id", "author", "kind", "created_at", "body")} for r in rows[-a.limit:])
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
