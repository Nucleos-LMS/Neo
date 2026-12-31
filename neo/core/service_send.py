"""Send for a turn, inside the service, after the person said yes.

A turn holds no key that sends. It posts what it wants sent to
``/internal/turn/send``; this module resolves it, freezes it, asks the person
who started the turn, and sends the frozen copy once. Everything here runs in
the Neo service. The turn's side is ``neo/core/turn_send.py``.

The rules every path gets from this module and need not repeat:

* What is sent is what was stored when the question was asked, never what the
  turn holds now. One digest covers path, task, person, account, recipients,
  content, attachment bytes and the text shown; the press names that digest.
* Anything in ``content`` the lane did not show is added to the question.
* Only the token's own person can answer, once, before it expires.
* ``pending -> sending`` is one conditional UPDATE, and nothing leads back.
  A send cut off by a restart ends as ``unknown`` and is never tried again.
* No answer, no key to seal with, any error before the send: nothing is sent.

A lane adds a path with ``register(SendPath(...))`` and reads with
``register_read(ReadPath(...))``. See CONTRACT.md of the send-core job.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from neo.core.transmit import TransmitRefused, host_armed_identity, transmit

log = logging.getLogger("neo.service_send")

ASK_FOR_S = 3600                # an unanswered question ends after this
MAX_ASK_FOR_S = 24 * 3600
SENDING_FOR_S = 900             # longer than any provider call; then "unknown"
MAX_OPEN_PER_TASK = 5
MAX_OPEN_PER_PERSON = 20
MAX_ASKED_PER_HOUR = 30         # per person, so a turn cannot wear them down
MAX_FILES = 25
MAX_FILE_BYTES = 25_000_000     # all files of one send together
MAX_SHOWN_CHARS = 200_000
OPEN = ("pending", "sending")


class Refused(Exception):
    """This will not be sent. ``code`` is stable; the text is for the turn."""

    def __init__(self, code: str, message: str = "", status: int = 400):
        self.code, self.status = code, status
        super().__init__(message or code)


class NotSent(Exception):
    """Raised by ``perform`` when it is CERTAIN that nothing went out. Any
    other exception is recorded as ``unknown``: it may have gone out."""


@dataclass(frozen=True)
class File:
    name: str
    data: bytes


@dataclass(frozen=True)
class Caller:
    """Who asks. From the turn's token, never from the request."""
    store: Any
    requester: str
    task_number: int


@dataclass
class Prepared:
    """What ``prepare`` made of the turn's request, with the service's keys.

    ``recipients`` are resolved ones ("Jordan Example <jordan@example.org>",
    "#general (C0123)"), ``content`` is everything ``perform`` needs, as JSON.
    ``show`` is the question: (label, full text) pairs, nothing shortened.
    ``context`` is shown too and is NOT sent (the message being answered, the
    text being replaced, who gets a notice); it never counts as showing content.
    ``no_yes_needed`` is filled ONLY from facts the service looked up: the
    person's own chat with Neo, or a standing approval they set by hand.
    """
    account: str
    recipients: list[str]
    content: dict
    show: list[tuple[str, str]]
    title: str = "Send a message"
    files: list[File] = field(default_factory=list)
    no_yes_needed: str = ""
    ask_for_s: int = ASK_FOR_S
    context: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class Held:
    """The frozen send that ``perform`` gets. Send this and nothing else."""
    id: str
    path: str
    store: Any
    requester: str
    task_number: int
    account: str
    recipients: list[str]
    content: dict
    files: list[File]


@dataclass(frozen=True)
class SendPath:
    name: str                                                   # "slack.post"
    prepare: Callable[[Caller, dict, list[File]], Prepared]     # no side effects
    perform: Callable[[Held], dict]                             # ONE send
    channel: str = ""                                           # for transmit()'s audit


@dataclass(frozen=True)
class ReadPath:
    name: str                                                   # "slack.search_messages"
    run: Callable[[Caller, dict], Any]                          # JSON, never a key


_paths: dict[str, SendPath] = {}
_reads: dict[str, ReadPath] = {}


def _same(old, new) -> bool:
    """The very same path, or the same module loaded once more. Other code
    under a name that is taken is refused."""
    def of(f):
        return getattr(f, "__module__", ""), getattr(f, "__code__", f)
    if old is None or old == new:
        return True
    fns = [("prepare", "perform"), ("run",)][isinstance(old, ReadPath)]
    return (getattr(old, "channel", "") == getattr(new, "channel", "")
            and all(of(getattr(old, f)) == of(getattr(new, f)) for f in fns))


def register(path: SendPath) -> None:
    if not _same(_paths.get(path.name), path):
        raise ValueError(f"send path {path.name} is registered twice")
    _paths[path.name] = path


def register_read(read: ReadPath) -> None:
    if not _same(_reads.get(read.name), read):
        raise ValueError(f"read {read.name} is registered twice")
    _reads[read.name] = read


#: Modules that register paths. A lane adds its module here, nothing else.
PATH_MODULES: tuple[str, ...] = (
    "neo.channels.slack.send_paths",
    "neo.channels.slack.send_ask",      # asks the person
    "neo.domain.app_sends",
    "neo.domain.git_push",
    "neo.domain.held_graph",
    "neo.domain.held_google",
    "neo.core.neo_change",
    "neo.web.turn_routes",
    "neo.domain.browser_rule",
)


def load_paths() -> None:
    from importlib import import_module
    for name in PATH_MODULES:
        import_module(name)


# --- asking ----------------------------------------------------------------

def _nobody_to_ask(store: Any, question: dict) -> None:
    """No asker is loaded: the question waits on /api/held-sends."""


_ask: Callable[[Any, dict], None] = _nobody_to_ask


def set_asker(fn: Callable[[Any, dict], None]) -> None:
    """``fn(store, question(...))`` puts the question before the person, or
    raises. It returns nothing: a yes only ever comes through ``decide``."""
    global _ask
    _ask = fn


# --- binding ---------------------------------------------------------------

def _canon(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def _seal(digest: str) -> str:
    """Only a holder of the service's secret can make a row that may be sent."""
    secret = (os.environ.get("VULCAN_SESSION_SECRET") or "").strip()
    if not secret:
        raise Refused("no_secret", "Neo has no session secret, so nothing can be approved", 503)
    key = hmac.new(secret.encode(), b"neo-held-send-v1", hashlib.sha256).digest()
    return hmac.new(key, digest.encode(), hashlib.sha256).hexdigest()


def _files_id(files: list[File]) -> list:
    return [[f.name, len(f.data), hashlib.sha256(f.data).hexdigest()] for f in files]


def _digest(send_id: str, expires_at: int, frozen: dict, files: list[File]) -> str:
    return hashlib.sha256(_canon([send_id, expires_at, frozen, _files_id(files)])).hexdigest()


#: Letters and marks that Unicode counts as ordinary and that show as nothing.
#: U+FE0E and U+FE0F stay: they belong to everyday emoji.
_BLANK = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\uffa0"
                    "\ufe00-\ufe0d\U000e0100-\U000e01ef]")


def visible(text: Any) -> str:
    """Text as the person must see it: characters that hide or reorder text,
    or look like nothing at all, are written out."""
    return "".join(
        c if c in "\n\t" or (unicodedata.category(c) not in ("Cc", "Cf", "Co", "Cs", "Cn", "Zl", "Zp")
                             and not _BLANK.match(c))
        else f"[U+{ord(c):04X}]" for c in str(text))


def _leaves(value: Any, at: str = "") -> Iterator[tuple[str, Any]]:
    """Every value in ``content``. "Off", zero and empty count too: they can
    switch something off or clear a field."""
    if value in ("", None) or value == [] or value == {}:
        if at:
            yield at, None
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _leaves(v, f"{at}.{k}" if at else str(k))
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            yield from _leaves(v, f"{at}[{i}]")
    else:
        yield at, value


def _shown(p: Prepared) -> list[list[str]]:
    out = [["Account", p.account], ["To", ", ".join(p.recipients)]]
    out += [[str(a), str(b)] for a, b in p.show]
    out += [["Attachment", f"{f.name} ({len(f.data)} bytes, "
                           f"sha256 {hashlib.sha256(f.data).hexdigest()[:16]})"] for f in p.files]
    # Only what is shown AS PART OF THE SEND counts as shown. A text that also
    # stands in the message being answered would otherwise go out unmentioned.
    seen = {str(b) for _a, b in p.show}
    out += [[f"Also: {at}", v if isinstance(v, str) else "(empty)" if v is None else json.dumps(v)]
            for at, v in _leaves(p.content) if not (isinstance(v, str) and v in seen)]
    out += [[str(a), str(b)] for a, b in p.context]
    out = [[visible(a), visible(b)] for a, b in out]
    if sum(len(a) + len(b) for a, b in out) > MAX_SHOWN_CHARS:
        raise Refused("too_big", "this is too long to show in full, so it cannot be approved")
    return out


# --- hold ------------------------------------------------------------------

def _files(raw: Any) -> list[File]:
    """Files come as bytes. A turn never names a path for the service to read."""
    if not raw:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_FILES:
        raise Refused("bad_files", f"files must be a list of at most {MAX_FILES}")
    out, total = [], 0
    for f in raw:
        name = f.get("name") if isinstance(f, dict) else None
        if not isinstance(name, str) or not name.strip() or "/" in name or len(name) > 255:
            raise Refused("bad_files", "each file needs a plain name and data_b64")
        try:
            data = base64.b64decode(f.get("data_b64") or "", validate=True)
        except (binascii.Error, TypeError, ValueError):
            raise Refused("bad_files", f"{name}: data_b64 is not base64") from None
        total += len(data)
        if total > MAX_FILE_BYTES:
            raise Refused("too_big", "the files are too large", 413)
        out.append(File(name, data))
    return out


def hold(caller: Caller, path_name: str, request: dict, raw_files: Any = None,
         *, now: float | None = None) -> dict:
    """Freeze what the turn asks for and ask. Returns ``view(...)``."""
    path = _paths.get(path_name)
    if path is None:
        raise Refused("unknown_path", f"there is no send path {path_name!r}", 404)
    if host_armed_identity(caller.requester) is None:
        raise Refused("requester_unknown", "nobody is known who could say yes", 403)
    t = int(time.time() if now is None else now)
    files = _files(raw_files)
    try:
        _canon([request, [f.name for f in files]])
    except ValueError:                  # half a character, or a number that is none
        raise Refused("bad_call", "the request holds text or a number that cannot be written down") from None
    p = path.prepare(caller, request, files)
    if not p.account or not p.recipients:
        raise Refused("unresolved", "the account or the recipient could not be resolved")
    frozen = json.loads(_canon({
        "path": path.name, "task": int(caller.task_number), "requester": caller.requester,
        "account": p.account, "recipients": list(p.recipients), "content": p.content,
        "title": visible(p.title), "show": _shown(p), "no_yes_needed": p.no_yes_needed}))
    same = hashlib.sha256(_canon([frozen, _files_id(p.files)])).hexdigest()
    send_id = uuid.uuid4().hex
    expires = t + max(60, min(int(p.ask_for_s), MAX_ASK_FOR_S))
    digest = _digest(send_id, expires, frozen, p.files)
    seal = _seal(digest)
    store = caller.store
    _settle_old(store, t)
    with store._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        again = c.execute("SELECT id FROM held_sends WHERE same = ? AND status = 'pending'",
                          (same,)).fetchone()
        if again:
            send_id = again[0]
        else:
            def count(where: str, *args) -> int:
                return c.execute(f"SELECT COUNT(*) FROM held_sends WHERE {where}", args).fetchone()[0]
            who = caller.requester
            if not p.no_yes_needed and (
                    count("status = 'pending' AND task_number = ?", caller.task_number) >= MAX_OPEN_PER_TASK
                    or count("status = 'pending' AND requester = ?", who) >= MAX_OPEN_PER_PERSON
                    or count("requester = ? AND created_at > ? AND no_yes = 0", who, t - 3600)
                    >= MAX_ASKED_PER_HOUR):
                raise Refused("too_many", "too many sends are waiting for an answer", 429)
            c.execute(
                "INSERT INTO held_sends (id, task_number, requester, path, digest, seal, same, frozen,"
                " status, no_yes, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,'pending',?,?,?)",
                (send_id, int(caller.task_number), who, path.name, digest, seal, same,
                 _canon(frozen).decode(), int(bool(p.no_yes_needed)), t, expires))
            c.executemany("INSERT INTO held_send_files (send_id, idx, name, data) VALUES (?,?,?,?)",
                          [(send_id, i, f.name, f.data) for i, f in enumerate(p.files)])
    if p.no_yes_needed:
        try:        # again: the first call is at it, or it was cut off before it began
            _send(store, send_id, _row(store, send_id)["digest"], by=caller.requester,
                  via=f"no yes needed: {p.no_yes_needed}", now=t)
        except Refused:                 # the other call has it
            pass
        return view(store, send_id, caller)
    if _first_time(send_id):
        try:
            _ask(store, question(store, send_id, caller.requester))
        except Exception as e:  # noqa: BLE001 - not asked is not a yes
            log.warning("held send %s: could not ask: %s", send_id, type(e).__name__)
            give_up(store, send_id, "Neo could not put the question to the person.")
    return view(store, send_id, caller)


def give_up(store: Any, send_id: str, why: str) -> None:
    """Close a question nobody can answer any more. Nothing was sent."""
    with store._conn() as c:
        c.execute("UPDATE held_sends SET status = 'failed', decided_at = ?, note = ? "
                  "WHERE id = ? AND status = 'pending'", (int(time.time()), why, send_id))


_asked: set[str] = set()
_asked_lock = threading.Lock()


def _first_time(send_id: str) -> bool:
    """A question is put once per run of the service: a restart loses it."""
    with _asked_lock:
        new = send_id not in _asked
        _asked.add(send_id)
        return new


# --- reading ---------------------------------------------------------------

_COLS = ("id", "task_number", "requester", "path", "digest", "seal", "frozen", "status",
         "no_yes", "created_at", "expires_at", "decided_at", "decided_by", "via", "result", "note")


def _row(store: Any, send_id: str) -> dict | None:
    with store._conn() as c:
        r = c.execute(f"SELECT {', '.join(_COLS)} FROM held_sends WHERE id = ?",
                      (str(send_id),)).fetchone()
    return dict(zip(_COLS, r)) if r else None


def closed_as(store: Any, send_id: str) -> str | None:
    """How a question ended, None while it still waits for the person."""
    _settle_old(store, int(time.time()))
    r = _row(store, send_id)
    return "gone" if r is None else None if r["status"] == "pending" else r["status"]


def _settle_old(store: Any, now: int) -> None:
    with store._conn() as c:
        c.execute("UPDATE held_sends SET status = 'expired', decided_at = ? "
                  "WHERE status = 'pending' AND expires_at <= ?", (now, now))
        c.execute("UPDATE held_sends SET status = 'unknown', note = 'Neo stopped while sending' "
                  "WHERE status = 'sending' AND decided_at <= ?", (now - SENDING_FOR_S,))
        c.execute("DELETE FROM held_send_files WHERE send_id IN "
                  "(SELECT id FROM held_sends WHERE status NOT IN ('pending', 'sending'))")


SAYS = {
    "pending": "Waiting for the person's yes. Nothing has been sent.",
    "sending": "Approved; being sent now.",
    "sent": "Sent.",
    "denied": "The person said no. Nothing was sent.",
    "expired": "Nobody answered in time. Nothing was sent.",
    "failed": "Nothing was sent.",
    "unknown": "It may or may not have gone out. Do not send it again; tell the person.",
}


def view(store: Any, send_id: str, caller: Caller) -> dict:
    """What the TURN may know: the outcome. Never the digest."""
    _settle_old(store, int(time.time()))
    r = _row(store, send_id)
    if (r is None or r["requester"] != caller.requester
            or int(r["task_number"]) != int(caller.task_number)):
        raise Refused("no_such_send", status=404)
    says = SAYS[r["status"]] + (f" {r['note']}" if r["note"] else "")
    if r["status"] == "pending" and send_id not in _asked:
        says = ("Neo restarted, so the question can no longer be answered. Nothing has been sent. "
                "Ask for the same send once more to put the question again.")
    return {"id": r["id"], "path": r["path"], "status": r["status"], "message": says,
            "result": json.loads(r["result"]) if r["result"] else None,
            "expires_at": r["expires_at"]}


def question(store: Any, send_id: str, person: str) -> dict:
    """What the PERSON sees, whole. ``digest`` goes back with the press."""
    _settle_old(store, int(time.time()))
    r = _row(store, send_id)
    if r is None or not person or r["requester"] != person.strip().lower():
        raise Refused("no_such_send", status=404)
    f = json.loads(r["frozen"])
    return {"id": r["id"], "digest": r["digest"], "status": r["status"], "path": r["path"],
            "task_number": r["task_number"], "requester": r["requester"], "title": f["title"],
            "show": f["show"], "created_at": r["created_at"], "expires_at": r["expires_at"],
            "note": r["note"] or ""}


def questions(store: Any, person: str) -> list[dict]:
    with store._conn() as c:
        ids = [x[0] for x in c.execute(
            "SELECT id FROM held_sends WHERE requester = ? AND status = 'pending' "
            "ORDER BY created_at", ((person or "").strip().lower(),))]
    got = [question(store, i, person) for i in ids]
    return [q for q in got if q["status"] == "pending"]


# --- the answer ------------------------------------------------------------

def decide(store: Any, send_id: str, digest: str, *, by: str, yes: bool, via: str,
           now: float | None = None) -> dict:
    """The person's answer; a yes sends before this returns.

    ``by`` is who pressed, as the CALLER verified it (a signed-in session, or
    Slack's signed interaction), and ``digest`` is the one that came with the
    question they saw. Call it only from a route no turn can reach.
    """
    t = int(time.time() if now is None else now)
    who = host_armed_identity(by)
    r = _row(store, send_id)
    if who is None or r is None or r["requester"] != who:
        raise Refused("no_such_send", status=404)
    if not hmac.compare_digest(str(digest or "").encode(), r["digest"].encode()):
        raise Refused("not_what_was_shown", "this is not the send that was shown", 409)
    if yes:
        _send(store, send_id, r["digest"], by=who, via=via, now=t)
    else:
        with store._conn() as c:
            n = c.execute("UPDATE held_sends SET status = 'denied', decided_at = ?, decided_by = ?, "
                          "via = ? WHERE id = ? AND status = 'pending'", (t, who, via, send_id)).rowcount
        if n != 1:
            raise Refused("already_answered", status=409)
        _audit(store, r, "denied", via)
    return question(store, send_id, who)


def _audit(store: Any, r: dict, what: str, detail: str) -> None:
    try:
        store.log_turn_audit("held_send", task_number=r["task_number"], requester=r["requester"],
                             detail=f"{r['path']} {r['id']} {what} ({detail})"[:500])
    except Exception:  # noqa: BLE001 - the row itself is the record
        log.warning("held send %s: no audit row", r["id"], exc_info=True)


def _send(store: Any, send_id: str, digest: str, *, by: str, via: str, now: int) -> None:
    with store._conn() as c:
        n = c.execute(
            "UPDATE held_sends SET status = 'sending', decided_at = ?, decided_by = ?, via = ? "
            "WHERE id = ? AND digest = ? AND requester = ? AND status = 'pending' AND expires_at > ?",
            (now, by, via, send_id, digest, by, now)).rowcount
    if n != 1:
        raise Refused("already_answered", "it was already answered, or it expired", 409)
    status, result, note = "failed", None, ""
    r = _row(store, send_id)
    started = False
    try:
        with store._conn() as c:
            files = [File(a, bytes(b)) for a, b in c.execute(
                "SELECT name, data FROM held_send_files WHERE send_id = ? ORDER BY idx", (send_id,))]
        frozen = json.loads(r["frozen"])
        actual = _digest(send_id, r["expires_at"], frozen, files)
        if not (hmac.compare_digest(actual, digest) and hmac.compare_digest(_seal(actual), r["seal"])):
            raise NotSent("What was stored is not what was approved.")
        path = _paths.get(frozen["path"])
        if path is None:
            raise NotSent("This send path is gone.")
        held = Held(id=send_id, path=path.name, store=store, requester=r["requester"],
                    task_number=int(r["task_number"]), account=frozen["account"],
                    recipients=frozen["recipients"], content=frozen["content"], files=files)

        def go() -> dict:
            nonlocal started
            started = True
            return path.perform(held)

        result = transmit(channel=path.channel or path.name, armed_by=by, send=go,
                          recipients=held.recipients, payload_ref=send_id, approval_id=send_id,
                          task_number=held.task_number)
        json.dumps(result)
        status, note = "sent", str(result.get("note") or "") if isinstance(result, dict) else ""
    except (NotSent, TransmitRefused) as e:
        result, note = None, str(e)
    except Exception as e:  # noqa: BLE001
        # The provider's own words can hold a key or an address: log the type.
        log.error("held send %s (%s) broke: %s", send_id, r["path"], type(e).__name__)
        status, result, note = ("unknown" if started else "failed"), None, type(e).__name__
    with store._conn() as c:
        c.execute("UPDATE held_sends SET status = ?, result = ?, note = ? "
                  "WHERE id = ? AND status IN ('sending', 'unknown')",
                  (status, json.dumps(result) if result is not None else None, note[:500], send_id))
        c.execute("DELETE FROM held_send_files WHERE send_id = ?", (send_id,))
    _audit(store, r, status, via)


# --- reads -----------------------------------------------------------------

def read(caller: Caller, name: str, args: dict) -> Any:
    op = _reads.get(name)
    if op is None:
        raise Refused("unknown_read", f"there is no read {name!r}", 404)
    return op.run(caller, args)
