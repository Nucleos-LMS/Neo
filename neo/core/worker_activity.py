"""Which model a worker runs, whether it is doing anything, and what it is
saying right now: the worker panel's model chip, heartbeat and live stream.

Avery: "I wanna know what model each worker is running
too" and "something akin to a heartbeat graph is it doing something? That can
be the background with I dont know, seeing its prompt stream does it have
one?"

MODEL -- NEVER GUESSED. Sources, best first:

1. A detach job that ran Claude through its own ``claude`` shim: the models
   its tagged session transcripts say ANSWERED (assistant ``message.model``),
   deduped by message id, most-used first (``job_cost`` ties the sessions to
   the job; this module reads the same files).
2. Otherwise a ``--model X`` / ``--model=X`` on the job's command line or in
   its wrapper script: shown as "Requested: X" until a transcript confirms
   it. An alias ("opus") is shown as written -- there is no alias table in
   code, so none is invented here.
3. The turn: the model its own stream-json result file says answered (else
   the ``system/init`` model it was spawned with).
4. Pane Pilot: its run record carries no model, so no chip (see
   ``PANE_PILOT_GAP``). A job that never ran Claude: no chip.

Friendly names are READ OFF the id, never looked up in a table of ids
(model ids live only in the engine's tier constants and the catalogues):
``claude-<family>-<major>[-<minor>][-YYYYMMDD]`` for a known family reads
as "Family major.minor". Any other shape is shown raw.

HEARTBEAT -- REAL EVENTS ONLY. Per-minute counts of: transcript entries
(assistant messages, tool calls, tool results -- by their own timestamps,
so the history is complete), and what the panel's own polls OBSERVE: log
growth, watched-path writes, and a progress feed whose content changed
(its bare ``updated`` refresh is not motion). A minute nobody could have
seen is ``None`` (a gap), never 0: flat means genuinely idle. The newest
of all of those is the worker's last activity, and the panel's alive /
possibly-hung line is derived from that SAME number, so the graph and the
line cannot disagree.

STREAM -- what the worker is saying: assistant text and tool calls (tool
name + a short argument summary), newest last, ~100 entries, every string
through the panel's redaction. Thinking blocks are never shown.

Everything is read incrementally: per file (inode, offset, partial line),
so a 5-second poll reads only what was appended since the last one.
"""
from __future__ import annotations

import functools
import json
import math
import os
import re
import threading
import time
from collections import Counter, deque
from pathlib import Path
from typing import Any, Callable, Iterable

# ------------------------------------------------------------------ names

#: Model families Anthropic ships. Only these get a friendly name.
MODEL_FAMILIES: dict[str, str] = {
    "opus": "Opus", "sonnet": "Sonnet", "haiku": "Haiku", "fable": "Fable",
    "mythos": "Mythos",
}

#: claude-<family>-<major>[-<minor>][-YYYYMMDD]; nothing else is named.
_MODEL_ID = re.compile(r"^claude-([a-z]+)-(\d{1,2})(?:-(\d{1,2}))?(?:-\d{8})?$")

#: What a Pane Pilot run would need to record for the chip to exist.
PANE_PILOT_GAP = ("Pane Pilot runs record no model: the run dict in "
                  "routes/browser_session._BG_PILOTS carries id/goal/state/started/"
                  "tab/runtime/device/site only. pane_pilot would need to write the "
                  "model that actually answered (its response's model, not "
                  "pane_pilot.model()'s configured default) onto run['model'].")

_SYNTHETIC = {"<synthetic>", ""}


def friendly_model(mid: str | None) -> str | None:
    """``claude-opus-5-5`` reads as Opus 5.5, straight off the id. A dated
    id (``claude-opus-5-5-20261101``) gets the same name; an unknown family or
    any other shape is returned exactly as given."""
    if not mid:
        return None
    mid = str(mid)
    m = _MODEL_ID.match(mid)
    if not m or m.group(1) not in MODEL_FAMILIES:
        return mid
    family, major, minor = m.groups()
    return f"{MODEL_FAMILIES[family]} {major}" + (f".{minor}" if minor else "")


def model_field(ids: list[str], source: str) -> dict | None:
    """The ``model`` field on a worker item: every id most-used first, the
    first one's name as the chip label, and whether it is only requested."""
    ids = [i for i in ids if i]
    if not ids:
        return None
    return {"ids": ids, "label": friendly_model(ids[0]),
            "labels": [friendly_model(i) for i in ids],
            "source": source, "requested": source == "requested"}


_MODEL_VALUE = re.compile(r"[A-Za-z0-9][\w.\-\[\]:/]{0,80}")
_HEREDOC = re.compile(r"<<-?\s*([\"']?)([A-Za-z_][\w]*)\1")
_SEPS = {";", "&&", "||", "|", "&", "(", ")", "$(", "`"}
# Words that run the NEXT word as the command: `timeout 300 claude ...`.
_WRAPPERS = {"exec", "nohup", "timeout", "env", "sudo", "time", "command", "setsid",
             "stdbuf", "nice", "ionice", "xargs"}


def _code_lines(text: str) -> Iterable[str]:
    """Lines of shell that RUN, not text it carries: heredoc bodies are
    skipped (a brief appended with `cat <<EOF` is prose about claude, not a
    claude call)."""
    end = None
    for line in (text or "").splitlines():
        if end is not None:
            if line.strip() == end:
                end = None
            continue
        m = _HEREDOC.search(line)
        if m:
            end = m.group(2)
        yield line


def _tokens(line: str) -> list[str]:
    import shlex
    try:
        lex = shlex.shlex(line, posix=True, punctuation_chars=";&|()`")
        lex.whitespace_split = True
        return list(lex)          # comments (#...) are dropped here
    except ValueError:            # unbalanced quote: plain words, comment cut
        return line.split("#", 1)[0].split()


def claude_calls(texts: Iterable[str]) -> list[str | None]:
    """One entry per ``claude`` RUN in ``texts`` (claude in command position,
    after any wrappers like ``timeout 300`` / ``env X=1``), each the value of
    that call's own ``--model`` or None. Prose, comments and heredoc bodies
    that merely mention claude are not calls.

    Memoised on the texts themselves: a pure function of its input, and a
    finished job's command/script never changes, so a 200-job panel stops
    re-tokenising every one of them on every 5 s poll."""
    return list(_claude_calls_cached(tuple(t if isinstance(t, str) else str(t or "")
                                           for t in texts)))


@functools.lru_cache(maxsize=2048)
def _claude_calls_cached(texts: tuple[str, ...]) -> tuple[str | None, ...]:
    calls: list[str | None] = []
    for text in texts:
        for line in _code_lines(text):
            cmdpos, in_claude = True, False
            toks = _tokens(line)
            for i, t in enumerate(toks):
                if t in _SEPS or (t and set(t) <= set(";&|()`")):
                    cmdpos, in_claude = True, False
                    continue
                if in_claude:
                    val = None
                    if t == "--model" and i + 1 < len(toks):
                        val = toks[i + 1]
                    elif t.startswith("--model="):
                        val = t.split("=", 1)[1]
                    if val is not None and calls[-1] is None:
                        calls[-1] = val if _MODEL_VALUE.fullmatch(val) else None
                    continue
                if not cmdpos:
                    continue
                if os.path.basename(t) == "claude":
                    calls.append(None)
                    in_claude, cmdpos = True, False
                elif (t in _WRAPPERS or t.startswith("-") or re.fullmatch(r"[A-Za-z_]\w*=.*", t)
                      or re.fullmatch(r"\d+(\.\d+)?[smhd]?", t)):
                    continue      # still in command position
                else:
                    cmdpos = False
    return tuple(calls)


def requested_model(texts: Iterable[str]) -> str | None:
    """The model a ``claude`` RUN in ``texts`` asked for with ``--model``
    (see claude_calls). None if no call says, or the value is not a literal
    (``--model "$M"`` is not guessed)."""
    for m in claude_calls(list(texts)):
        if m:
            return m
    return None


# --------------------------------------------------------- transcript scan

STREAM_MAX = 100
STREAM_TEXT_MAX = 300
STREAM_ARG_MAX = 120
READ_CAP = 32 * 1024 * 1024        # per file per poll; the rest comes next poll
RESOLVE_EVERY = 30.0               # re-find subagent transcripts while running
_ARG_KEYS = ("command", "file_path", "path", "pattern", "url", "query",
             "description", "prompt", "skill", "notebook_path")


def _ts(raw) -> float | None:
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str):
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _one_line(s: str) -> str:
    return " ".join(str(s).split())


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def tool_summary(name: str, args: Any, redact: Callable[[str], str]) -> str:
    """'Bash: pytest -q' -- the tool and a short, redacted argument."""
    arg = ""
    if isinstance(args, dict):
        for k in _ARG_KEYS:
            v = args.get(k)
            if isinstance(v, str) and v.strip():
                arg = v
                break
    arg = _clip(_one_line(redact(arg) or ""), STREAM_ARG_MAX) if arg else ""
    return f"{name}: {arg}" if arg else str(name)


class _File:
    __slots__ = ("ino", "offset", "partial")

    def __init__(self):
        self.ino = None
        self.offset = 0
        self.partial = b""


class Activity:
    """Everything one worker's transcripts said, kept up to date by
    ``scan``: model counts, event minutes, the stream ring, first/last
    event time."""

    def __init__(self):
        self.files: dict[str, _File] = {}
        self.since: dict[str, float | None] = {}
        self.msg_model: dict[str, str] = {}
        self.minutes: Counter = Counter()
        self.stream: deque = deque(maxlen=STREAM_MAX)
        self.first: float | None = None
        self.last: float | None = None
        self.init_model: str | None = None
        self.resolved_at = 0.0
        self.sessions_sig = None

    # -- model
    def models(self) -> list[str]:
        c = Counter(m for m in self.msg_model.values() if m not in _SYNTHETIC)
        return [m for m, _ in sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))]

    # -- reading
    def _event(self, t: float | None, n: int = 1) -> None:
        if t is None or n <= 0:
            return
        self.minutes[int(t // 60)] += n
        self.first = t if self.first is None else min(self.first, t)
        self.last = t if self.last is None else max(self.last, t)

    def feed(self, e: dict, since: float | None, redact) -> None:
        typ = e.get("type")
        if typ == "system" and e.get("subtype") == "init" and isinstance(e.get("model"), str):
            self.init_model = e["model"]
            return
        if typ not in ("assistant", "user"):
            return
        t = _ts(e.get("timestamp"))
        if since is not None and (t is None or t < since - 1):
            return  # a resumed session's earlier history is not this job
        m = e.get("message")
        if not isinstance(m, dict):
            return
        content = m.get("content")
        blocks = content if isinstance(content, list) else []
        if typ == "assistant":
            mid = m.get("id") or e.get("requestId") or e.get("uuid")
            if mid and isinstance(m.get("model"), str):
                self.msg_model[str(mid)] = m["model"]
            n = 0
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and str(b.get("text") or "").strip():
                    n += 1
                    txt = _clip(_one_line(redact(str(b["text"])) or ""), STREAM_TEXT_MAX)
                    if txt:
                        self.stream.append({"t": int(t) if t else None, "kind": "text", "text": txt})
                elif bt == "tool_use":
                    n += 1
                    self.stream.append({"t": int(t) if t else None, "kind": "tool",
                                        "text": tool_summary(str(b.get("name") or "tool"),
                                                             b.get("input"), redact)})
                elif bt in ("thinking", "redacted_thinking"):
                    n += 1  # real work, never shown
            if isinstance(content, str) and content.strip():
                n += 1
            self._event(t, max(n, 1))
        else:
            # Tool results and prompts: activity, not shown in the stream.
            n = sum(1 for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result")
            self._event(t, max(n, 1))

    def scan_file(self, path: Path, since: float | None, redact) -> None:
        key = str(path)
        st_file = self.files.get(key)
        try:
            st = os.stat(path)
        except OSError:
            return
        if st_file is None:
            st_file = self.files[key] = _File()
        if st_file.ino is not None and (st.st_ino != st_file.ino or st.st_size < st_file.offset):
            raise _Reset()
        st_file.ino = st.st_ino
        if st.st_size <= st_file.offset:
            return
        try:
            with open(path, "rb") as fh:
                fh.seek(st_file.offset)
                chunk = fh.read(min(READ_CAP, st.st_size - st_file.offset))
        except OSError:
            return
        st_file.offset += len(chunk)
        data = st_file.partial + chunk
        lines = data.split(b"\n")
        st_file.partial = lines.pop()
        for raw in lines:
            if b'"assistant"' not in raw and b'"user"' not in raw and b'"init"' not in raw:
                continue
            try:
                e = json.loads(raw)
            except ValueError:
                continue  # a bad line is skipped, never fatal
            if isinstance(e, dict):
                self.feed(e, since, redact)


class _Reset(Exception):
    """A file was truncated or replaced: rebuild this worker from scratch."""


# _LOCK guards only the dicts (_CACHE, _OBS, _KEY_LOCKS) and is never held
# across file I/O. Each key's Activity is brought up to date under that key's
# OWN lock, so a slow resolve for one worker never stalls another task's poll
# (one cold task held the global lock for 4-9 s and every other
# /workers poll in the threadpool queued behind it).
_LOCK = threading.Lock()
_CACHE: dict[str, Activity] = {}
_CACHE_MAX = 400
_KEY_LOCKS: dict[str, list] = {}   # key -> [lock, holders]


def _get(key: str) -> Activity:
    act = _CACHE.get(key)
    if act is None:
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.pop(next(iter(_CACHE)))
        act = _CACHE[key] = Activity()
    return act


class _KeyLock:
    """Exclusive per key; the entry is dropped when its last holder leaves."""

    def __init__(self, key: str):
        self.key = key

    def __enter__(self):
        with _LOCK:
            ent = _KEY_LOCKS.get(self.key)
            if ent is None:
                ent = _KEY_LOCKS[self.key] = [threading.Lock(), 0]
            ent[1] += 1
        self.ent = ent
        ent[0].acquire()
        return self

    def __exit__(self, *exc):
        self.ent[0].release()
        with _LOCK:
            self.ent[1] -= 1
            if self.ent[1] <= 0 and _KEY_LOCKS.get(self.key) is self.ent:
                del _KEY_LOCKS[self.key]
        return False


def scan(key: str, files_fn: Callable[[], list[tuple[Path, float | None]]],
         redact: Callable[[str], str], *, live: bool, now: float,
         sig: Any = None) -> Activity:
    """Bring ``key``'s Activity up to date. ``files_fn`` lists (transcript,
    since) pairs; it is re-run when ``sig`` changes, and every RESOLVE_EVERY
    seconds while ``live`` (subagent transcripts appear mid-run)."""
    with _KeyLock(key):
        with _LOCK:
            act = _get(key)
        for _attempt in range(2):
            if (act.sessions_sig != sig or not act.resolved_at
                    or (live and now - act.resolved_at >= RESOLVE_EVERY)):
                act.since = {str(p): s for p, s in files_fn()}
                act.sessions_sig = sig
                act.resolved_at = now
            try:
                for p, s in list(act.since.items()):
                    act.scan_file(Path(p), s, redact)
                return act
            except _Reset:
                fresh = Activity()
                with _LOCK:
                    _CACHE[key] = fresh
                act = fresh
        return act


def reset_cache() -> None:
    with _LOCK:
        _CACHE.clear()
        _OBS.clear()


# --------------------------------------------------------------- observer

OBS_GAP_SECS = 120          # two polls this close apart saw everything between
HEARTBEAT_MINUTES = 30
HEARTBEAT_BUCKETS = 30


class Observed:
    """What the panel's polls have SEEN of a worker's non-transcript
    activity: which minutes were watched, and the events in them."""

    def __init__(self):
        self.sig: dict[str, Any] = {}
        self.minutes: Counter = Counter()
        self.covered: set[int] = set()
        self.last_poll: float | None = None
        self.last: float | None = None

    def sample(self, signals: dict[str, tuple[Any, float | None]], now: float) -> None:
        """``signals``: name -> (value, mtime). A value that changed since the
        previous poll is one event at its mtime's minute. The first sight of
        a signal counts its mtime once (a write did happen then)."""
        for name, (val, mt) in signals.items():
            if val is None:
                continue
            prev = self.sig.get(name, _MISSING)
            if prev is _MISSING or prev != val:
                self.sig[name] = val
                if mt:
                    self.minutes[int(mt // 60)] += 1
                    self.last = mt if self.last is None else max(self.last, mt)
        cur = int(now // 60)
        if self.last_poll is not None and now - self.last_poll <= OBS_GAP_SECS:
            for m in range(int(self.last_poll // 60), cur + 1):
                self.covered.add(m)
        else:
            self.covered.add(cur)
        self.last_poll = now
        if len(self.covered) > 4 * 24 * 60:  # bound: four days of minutes
            keep = sorted(self.covered)[-24 * 60:]
            self.covered = set(keep)


_MISSING = object()
_OBS: dict[str, Observed] = {}


def observe(key: str, signals: dict[str, tuple[Any, float | None]], now: float) -> Observed:
    with _LOCK:
        o = _OBS.get(key)
        if o is None:
            if len(_OBS) >= _CACHE_MAX:
                _OBS.pop(next(iter(_OBS)))
            o = _OBS[key] = Observed()
        o.sample(signals, now)
        return o


def file_signal(p: Path | str | None) -> tuple[Any, float | None]:
    """(size, mtime) of a file -- size growth is the event."""
    try:
        st = os.stat(p) if p else None
    except OSError:
        st = None
    if st is None:
        return (None, None)
    return ((st.st_size, st.st_mtime), st.st_mtime)


def feed_signal(path: Path | None) -> tuple[Any, float | None]:
    """A progress feed's CONTENT minus its ``updated`` stamp: a refresh loop
    rewriting the same stages every 20s is not motion."""
    if path is None:
        return (None, None)
    try:
        st = os.stat(path)
        with open(path, "rb") as fh:
            feed = json.loads(fh.read(512 * 1024).decode("utf-8", "replace"))
    except (OSError, ValueError):
        return (None, None)
    if not isinstance(feed, dict):
        return (None, None)
    body = {k: v for k, v in feed.items() if k != "updated"}
    return (json.dumps(body, sort_keys=True, default=str), st.st_mtime)


# -------------------------------------------------------------- heartbeat

def heartbeat(act: Activity | None, obs: Observed | None, *, live: bool,
              started: float | None, finished: float | None, now: float,
              transcript_covered: bool) -> dict | None:
    """Buckets for the tile background.

    Running: the last HEARTBEAT_MINUTES minutes, one bucket each. Finished:
    the whole run in ~HEARTBEAT_BUCKETS buckets. A bucket is the count of
    real events in it, or None when nothing was in a position to see it
    (no transcript covering it, no poll watching it)."""
    if live:
        end_min = int(now // 60)
        start_min = end_min - HEARTBEAT_MINUTES + 1
        step = 1
    else:
        if not started:
            return None
        end = finished or (act.last if act and act.last else None) or (obs.last if obs else None)
        if not end or end < started:
            return None
        start_min = int(float(started) // 60)
        end_min = int(float(end) // 60)
        span = end_min - start_min + 1
        step = max(1, math.ceil(span / HEARTBEAT_BUCKETS))
    tr_lo = int(float(started) // 60) if started else None
    tr_hi = int((finished or now) // 60)
    counts: list[int | None] = []
    seen_any = False
    m = start_min
    while m <= end_min:
        total, covered = 0, False
        for mm in range(m, min(m + step, end_min + 1)):
            if transcript_covered and act is not None and tr_lo is not None and tr_lo <= mm <= tr_hi:
                covered = True
            if obs is not None and mm in obs.covered:
                covered = True
            if act is not None and act.minutes.get(mm):
                total += act.minutes[mm]
                covered = True
            if obs is not None and obs.minutes.get(mm):
                total += obs.minutes[mm]
                covered = True
        if started and m + step - 1 < int(float(started) // 60):
            covered = False  # before the worker existed: not idle, just absent
        counts.append(total if covered else None)
        seen_any = seen_any or covered
        m += step
    if not seen_any:
        return None
    return {"start": start_min * 60, "step": step * 60, "counts": counts}


def last_activity(*cands: float | None) -> float | None:
    vals = [float(c) for c in cands if c]
    return max(vals) if vals else None
