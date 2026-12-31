"""What a person was shown on a draft card, as the service served it.

A turn may change a draft at any moment, also between the last look at the card
and the tap on Send. The text and the people are safe: the browser sends back
what it displayed. The files are not in that, so the service remembers the list
it last served to each person and the send compares (``draft_send._same_files``).

Some ways to say yes send nothing back at all: a typed "send it", a spoken one,
the plain page, a tab from before an update. For those the service remembers
the card it last served to each person (``saw``) and refuses any other one.

A card holds only the names of the thread's files. Which files those were goes
to the browser with the card (``look_files``) and comes back with the tap.

Kept in memory: after a restart those ways, and a card with files, ask for one
more look. A
request signed in with a turn's token never counts as a person looking.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any
from urllib.parse import unquote

from neo.core.claude_tools import SERVICE_NOTES
from neo.domain.draft_send import SEEN, _norm_subject, _user_footer, _viewer_body, file_marks

log = logging.getLogger(__name__)

_MAX = 5000
_LOCK = threading.Lock()
_FILES: OrderedDict = OrderedDict()
_LIVE: OrderedDict = OrderedDict()      # -> mark of the card whose text the mailbox's draft covered
_CARDS: OrderedDict = OrderedDict()     # -> (row id, mark of what is on the card, look_files)
_TEXT: OrderedDict = OrderedDict()      # -> the text put in place of the card's own, for this person
_IN_FRONT = "_in_front_of"              # on a row: the person it is being served to

#: Fields the service itself writes on a card without changing what is sent.
_NOT_CONTENT = {"sent", "sent_at", "body_at_compose", "body_source", "edited_outside_echo",
                "staged_at", "revised_at", "revised_by", "recipients_revised", "sent_rich_checked",
                "dismissed", "dismissed_by", SEEN, "item_status", "auto_ship_hold",
                "refusal_notified_at", "buffer_unknown", "youtube_unknown"} | SERVICE_NOTES


def is_turn(request: Any) -> bool:
    from .turn_auth import from_turn
    try:
        user = request.session.get("user")
    except (AttributeError, AssertionError):    # no session at all, says starlette
        return True         # nobody is signed in: not a person looking
    return from_turn(user)


def _who(user: Any) -> str:
    return str((user.get("email") if isinstance(user, dict) else user) or "").strip().lower()


def remember(request: Any, user: Any, task_number: int, draft_id: str, rows: Any) -> None:
    who = _who(user)
    if not who or is_turn(request) or not isinstance(rows, list):
        return
    key = (who, int(task_number), str(draft_id))
    with _LOCK:
        _FILES[key] = file_marks(rows)
        _FILES.move_to_end(key)
        while len(_FILES) > _MAX:
            _FILES.popitem(last=False)


def files(who: str, task_number: int, draft_id: str) -> list:
    """The files this person last saw on the card; none when they never saw any."""
    with _LOCK:
        return list(_FILES.get((_who(who), int(task_number), str(draft_id))) or [])


def _content(row: dict) -> dict:
    try:
        meta = json.loads(row.get("draft_meta_json") or "{}")
    except (ValueError, TypeError):
        meta = {}
    return {k: v for k, v in meta.items() if k not in _NOT_CONTENT} if isinstance(meta, dict) else {}


def _put_card(key: tuple, row: dict, task: dict) -> None:
    files = look_files(task, _content(row))
    with _LOCK:
        had = _CARDS.get(key)
        if had and had[0] > int(row.get("id") or 0):
            return      # an older page of the thread: a later card replaced this one
        _CARDS[key] = (int(row.get("id") or 0), _mark(row), files)
        _CARDS.move_to_end(key)
        while len(_CARDS) > _MAX:
            _CARDS.popitem(last=False)


def _mark(row: dict) -> str:
    return json.dumps(_content(row), sort_keys=True, default=str)


def _plain(text: Any) -> str:
    """The text without what only the way through HTML adds: an address made
    into a link of itself, and bold marks. A link behind other words stays."""
    def link(m: re.Match) -> str:
        label, to = m[1].strip(), m[2]
        same = {f"{way}{label}{end}" for way in ("", "http://", "https://", "mailto:") for end in ("", "/")}
        return label if to in same else f"{label} ({to})"
    text = re.sub(r"\[([^\]\n]*)\]\(((?:[^()\s]|\([^()\s]*\))*)\)", link, str(text or ""))
    return re.sub(r"(?<![\w*])(\*{1,2})(?=\S)([^*\n]+)(?<=\S)\1(?![\w*])", r"\2", text)


#: Where a mail program starts the mail that is being answered.
_QUOTED = re.compile(r"\s*(?:On [^\n]{4,200} wrote:\s|_{10,}\s|-{3,} ?(?:Original|Forwarded) [Mm]essage ?-{3,}"
                     r"|From: [^\n]+\n\s*(?:Sent|Date): )")


def _after(text: str, start: str) -> str | None:
    """What follows ``start`` in ``text``, or None when it does not begin with
    it, word for word, up to the end of a line. Only spacing may differ."""
    m = re.match(r"\s*" + r"\s+".join(map(re.escape, start.split())) + r"[^\S\n]*(?=\n|$)", text)
    return text[m.end():] if m else None


def _shows(live: str, text: str, footer: Any) -> bool:
    """Does the page's text say what goes, and nothing else of the sender's?"""
    rest = _after(_plain(live), _plain(text))
    if rest is None:
        return False
    if rest.strip() and not _QUOTED.match(rest):
        foot = _plain(footer())
        rest = _after(rest, foot) if foot.strip() else None
    return rest is not None and (not rest.strip() or bool(_QUOTED.match(rest)))


def covered(request: Any, user: Any, task_number: int, row: dict, live: Any, to_text: Any) -> None:
    """The page puts the text of the mailbox's own draft (``live``) over the
    card. When that leaves out something the card would send, a bare yes to it
    is no yes to the card. Only the person's own footer and the quoted mail
    may follow; any other words could turn the sense round."""
    if is_turn(request) or not isinstance(live, dict):
        return
    card = _content(row)

    def people(d: dict) -> set:
        return set(re.findall(r"[^\s<>\"',;:]+@[^\s<>\"',;:]+", json.dumps(
            [d.get("to"), d.get("cc")], ensure_ascii=False).lower()))
    own = _viewer_body({"task_number": task_number}, row, _who(user))      # what goes when this person says yes
    text = own or (to_text(card["body_html"]) if card.get("body_html") else card.get("body"))
    same = (_shows(str(live.get("body") or ""), str(text or ""),
                   lambda: to_text(_user_footer({**card, "_sender_email": _who(user)})))
            and _norm_subject(card.get("subject")) in ("", _norm_subject(live.get("subject")))
            and people(card) <= people(live))
    key = (_who(user), int(task_number), str(row.get("draft_id") or ""))
    with _LOCK:
        _LIVE.pop(key, None)
        if not same:
            _LIVE[key] = _mark(row)
            while len(_LIVE) > _MAX:
                _LIVE.popitem(last=False)


def saw(request: Any, user: Any, rows: list, tasks: dict | None = None) -> list:
    """These rows are being put in front of this person. Returns them. ``tasks``:
    the rows' tasks by number, when the caller has read them already."""
    who = _who(user)
    if not who or is_turn(request):
        return rows
    out, tasks = [], dict(tasks or {})
    for r in rows:
        if r.get("kind") == "draft" and r.get("draft_id") and r.get("task_number") is not None:
            n = int(r["task_number"])
            if n not in tasks:
                store = request.app.state.store
                tasks[n] = getattr(store, "_base", store).get_task(n) or {"task_number": n}
            key = (who, n, str(r["draft_id"]))
            _put_card(key, r, tasks[n])
            with _LOCK:
                _TEXT.pop(key, None)
            r = {**r, _IN_FRONT: who}
        out.append(r)
    return out


def own_text(row: dict, text: Any) -> None:
    """The page shows this person ``text`` where the card has its own words
    (``draft_voice``). Only for a row that came through ``saw``."""
    who = row.get(_IN_FRONT)
    if not who:
        return
    with _LOCK:
        _TEXT[(who, int(row["task_number"]), str(row["draft_id"]))] = str(text or "")
        while len(_TEXT) > _MAX:
            _TEXT.popitem(last=False)


def known(who: str, task: dict, row: dict) -> bool:
    """True only when this very card, with the words that would go out for this
    person, is what the service last put in front of them. For a yes that names
    nothing itself (typed words, the plain page): not knowing is a no."""
    key = (_who(who), int(task["task_number"]), str(row.get("draft_id") or ""))
    with _LOCK:
        had, text = _CARDS.get(key), _TEXT.get(key)
    if had is None or unseen(who, task, row):
        return False
    shared = str(_content(row).get("body") or "")
    goes = _viewer_body(task, row, key[0]) or shared
    return goes == (shared if text is None else text)


def edited(request: Any, user: Any, task: dict, before: dict, after: dict) -> None:
    """The person changed the card themself; what they see is ``after``."""
    key = (_who(user), int(task["task_number"]), str(after.get("draft_id") or ""))
    if not is_turn(request) and key in _CARDS and not unseen(key[0], task, before):
        _put_card(key, after, task)


def unseen(who: str, task: dict, row: dict) -> bool:
    """True when this person was shown this card and it, or a file it names, has
    changed since. False when they never were (another channel, or a restart):
    not known."""
    key = (_who(who), int(task["task_number"]), str(row.get("draft_id") or ""))
    with _LOCK:
        had, live = _CARDS.get(key), _LIVE.get(key)
    now = _mark(row)
    return live == now or (had is not None
                           and (had[1] != now or had[2] != look_files(task, _content(row))))


#: Where the served card carries ``look_files``.
FILES = "_files"

CHANGED = {"error": "card_changed", "status": 409,
           "detail": "Nothing was sent. This card changed since you last saw it. "
                     "Look at it again, then press Send on the card."}


NOT_SHOWN = {"error": "card_not_seen", "status": 409,
             "detail": "Nothing was sent, because I can't be sure you saw this version of the "
                       "card. Look at it, then press Send on the card."}


def refusal(who: str, task: dict, row: dict) -> dict | None:
    """Why a yes that carries no picture of the card does not count, or None."""
    if unseen(who, task, row):
        return dict(CHANGED)
    return None if known(who, task, row) else dict(NOT_SHOWN)


_SUMS: OrderedDict = OrderedDict()      # (path, stat) -> sha256


#: Reading more than this would hold up every other send. A larger file is told
#: apart by its place on disk, size and times (``stat_mark``).
_READ_ONE, _READ_ALL = 64 << 20, 256 << 20

#: Files flushed since they last changed, as (path, stat); those being flushed.
_FLUSHED: OrderedDict = OrderedDict()
_FLUSHING: dict = {}
#: How long a look waits for the disk; the longest step of the disk's clock.
_FLUSH_WAIT, _CLOCK_STEP = 2.0, 20_000_000


def _times(path: Any) -> tuple:
    st = path.stat()
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _flush(path: Any, done: threading.Event) -> None:
    try:
        for _ in range(50):
            was = _times(path)
            if abs(time.time_ns() - was[3]) <= _CLOCK_STEP:
                time.sleep(_CLOCK_STEP / 1e9)       # a write now could get the same time
                continue
            with open(path, "rb") as f:
                os.fsync(f.fileno())
            if _times(path) == was:     # nothing was written while flushing
                with _LOCK:
                    _FLUSHED[(str(path), *was)] = True
                    while len(_FLUSHED) > _MAX:
                        _FLUSHED.popitem(last=False)
                return
    except OSError:
        log.info("card file: not flushed", exc_info=True)
    finally:
        with _LOCK:
            _FLUSHING.pop(str(path), None)
        done.set()


def stat_mark(path: Any) -> tuple:
    """Place, size and times of a file, such that any later write changes them.

    The times alone do not do that. Two writes in one step of the clock get the
    same time, and a program that has the file mapped into memory moves its time
    only with the first write after a flush, so for half a minute it could
    change the file unseen. So the file is flushed first, once per change. Until
    that is done (a slow disk) the mark equals no other: one more look is needed."""
    now = _times(path)
    if (str(path), *now) in _FLUSHED:
        return now
    with _LOCK:
        done = _FLUSHING.get(str(path))
        if done is None:
            done = _FLUSHING[str(path)] = threading.Event()
            threading.Thread(target=_flush, args=(path, done), daemon=True, name="card-file-flush").start()
    done.wait(_FLUSH_WAIT)
    now = _times(path)
    return now if (str(path), *now) in _FLUSHED else (*now[:3], "not flushed yet " + uuid.uuid4().hex)


def _sum(path: Any) -> str:
    key = (str(path), *stat_mark(path))
    with _LOCK:
        if key in _SUMS:
            return _SUMS[key]
    with open(path, "rb") as f:
        got = hashlib.file_digest(f, "sha256").hexdigest()
    with _LOCK:
        _SUMS[key] = got
        while len(_SUMS) > _MAX:
            _SUMS.popitem(last=False)
    return got


def _strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [value] if isinstance(value, str) else []


def _thread_file(task: dict, name: str) -> Any:
    """The file the send would take for this name, or None."""
    from .routes.tasks import _resolve_workspace
    if not name or name in (".", "..") or "\0" in name or len(name.encode(errors="replace")) > 255:
        return None
    for sub in ("attachments", "slack_attachments"):
        folder = (_resolve_workspace(task) / sub).resolve()
        path = (folder / name).resolve()
        if path.is_relative_to(folder) and path.is_file():
            return path
    return None


def _named_paths(task: dict, card: dict) -> dict:
    """The thread's files that the card names. The card holds only their names,
    and a turn can put another file under the same name."""
    from .routes.tasks import _resolve_workspace
    there: set = set()
    for sub in ("attachments", "slack_attachments"):
        with contextlib.suppress(OSError):
            there.update(os.listdir(_resolve_workspace(task) / sub))
    found: dict = {}
    if not there:
        return found
    for text in _strings(card):
        names = re.findall(r"/attachments/([^/?#\s\"'<>)]+)", text)
        names.append(re.split(r"[/\\]", text.strip().split("?")[0])[-1])
        for name in {n for raw in names for n in (raw, unquote(raw))}:
            path = _thread_file(task, name) if name.split("/")[0] in there else None
            if path is not None:
                found[name] = path
    return found


def look_files(task: dict, card: dict) -> dict:
    """{name: mark} for the files a card names, for a look at it. By place, size
    and times, so that opening a thread reads no file; saving the same bytes
    again asks for one more look."""
    out = {}
    for name, path in _named_paths(task, card).items():
        with contextlib.suppress(OSError):      # gone in between
            out[name] = hashlib.sha256(repr(stat_mark(path)).encode()).hexdigest()[:20]
    return out


def files_changed(task: dict, card: dict, shown: dict, sent_back: dict) -> bool:
    """Is a file this card names not the one it was displayed with? A name the
    person typed into the text themself was on no card before."""
    had = shown.get(FILES) if isinstance(shown.get(FILES), dict) else {}
    named = {k: v for k, v in card.items() if k not in _NOT_CONTENT}
    now = look_files(task, named)
    if all(had.get(n) == m for n, m in now.items()):
        return False
    others = _named_paths(task, {k: v for k, v in named.items() if k not in sent_back})
    return any(had[n] != m if n in had else n in others for n, m in now.items())


def _named_files(task: dict, card: dict) -> dict:
    """What is in the files the card names."""
    out, read = {}, 0
    for name, path in sorted(_named_paths(task, card).items()):
        mark = stat_mark(path)
        if mark[1] > _READ_ONE or read + mark[1] > _READ_ALL:
            out[name] = "stat:" + ":".join(map(str, mark))
        else:
            read += mark[1]
            out[name] = _sum(path)
    return out


def _goes_out_from(card: dict, who: str) -> list[str]:
    """The accounts behind the connections this card may leave through. The card
    names the connection; signing in again can put another account behind it."""
    from neo.core import connections
    from .routes.tasks import _DRAFT_TYPE_CONNECTION
    named = str(card.get("send_via") or "").strip().lower()
    usual = _DRAFT_TYPE_CONNECTION.get(str(card.get("type") or "email").lower())
    out = []
    for slug in (named if re.fullmatch(r"\w+", named) else None, usual):
        if not slug or not who:
            continue
        paths = (connections.token_path(who, slug), connections.org_credential_file(slug))
        path = next((p for p in paths if p.exists()), None)
        label = path and (connections._account_label(path) or _pasted_key(path) or _once_more(path))
        out.append(f"{slug}:{(label or '').lower()}")
    return out


def _pasted_key(path: Any) -> str | None:
    """A connection made with a pasted key (Buffer) names no account, so the key
    itself says which one it is. Only its hash, and only inside ``digest``. Not
    for sign-in tokens: those renew themselves while the account stays."""
    try:
        key = json.loads(path.read_text()).get("api_key")
    except (OSError, ValueError, AttributeError):
        return None
    return hashlib.sha256(key.encode()).hexdigest() if isinstance(key, str) and key else None


def _once_more(path: Any) -> str | None:
    """Not every writer replaces the file in one step, so an unreadable one may
    be half written. Many files simply name no account."""
    from neo.core import connections
    time.sleep(0.05)
    return connections._account_label(path)


def digest(task: dict, draft: dict, who: str) -> str:
    """One mark for everything that decides what is sent, to whom, and from
    which account."""
    kept = _content(draft)
    kept["_files"] = _named_files(task, kept)
    kept["_from"] = _goes_out_from(kept, _who(who))
    kept["_as_shown_to_them"] = _viewer_body(task, draft, _who(who))
    return hashlib.sha256(json.dumps(kept, sort_keys=True, default=str).encode()).hexdigest()


def differs(served: dict, shown: dict, sent_back: dict) -> bool:
    """Is the card as it stands not the one the browser says it displayed?

    ``sent_back`` holds the fields the browser returned with the tap; those are
    already on the card, so only the others are compared. A plain ``body`` sent
    back says nothing about a rich one, so ``body_html`` is still compared then.
    """
    skip = _NOT_CONTENT | {k for k in ("to", "cc", "bcc", "subject", "body") if k in sent_back}
    if "body_html" in sent_back:
        skip |= {"body", "body_html"}

    def kept(card: dict) -> dict:
        return {k: v for k, v in card.items()
                if k not in skip and not k.startswith("_") and v not in (None, "", [])}

    def mark(card: dict) -> str:
        return json.dumps(kept(card), sort_keys=True, default=str)
    return mark(served) != mark(shown)


def approval(task: dict, draft: dict, who: str) -> str:
    """What a scheduled send is held to: the card now, and the files they saw."""
    return json.dumps({"card": digest(task, draft, who), "at": int(time.time()),
                       "files": files(who, task["task_number"], draft.get("draft_id") or "")})
