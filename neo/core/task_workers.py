"""What is working on ONE task right now: the worker panel's single source.

Avery: "tasks have browser tabs and devices which can
be viewed per thread, and they have workers. There should be an icon to open
a worker panel in a task and it can look like the Neo bot team cards."

``GET /api/tasks/{n}/workers`` already answered "which neo_worker pids carry
this task". This module adds the union a person actually means by
"workers":

* ``turn``  — the turn running in this thread (the in-flight row and/or the
  live ``neo_worker`` processes ``_live_worker_ages`` finds in /proc);
* ``job``   — ``tools/detach.py`` jobs whose ``job.json`` names THIS task;
* ``pane``  — the requester's background Pane Pilot run for this task (the
  in-process ``_BG_PILOTS`` registry in routes/browser_session.py), with
  the device and tab the run recorded off its own driver, and the site
  that tab is on now.

It is polled every few seconds, so it reads /proc and small files only: no
subprocess, no ``ps`` (CLAUDE.md: ``ps`` returned None inside the async app).
Job liveness is ``neo.core.job_liveness`` — the same answer a progress card's
truth line gives — never a second implementation.

SCOPING (the guard the tests mutation-check): a job is listed under task N
only when its own ``job.json`` says ``task_number == N``. A job found in N's
workspace that names another task is NOT N's; a job with no task number is
N's only if it sits in N's own workspace. The global job roots are filtered
by the same equality, so task A's job can never surface under task B.

STOP (the second guarded path): a job is signalled only through the pid in
its OWN pid file, and only after /proc confirms that pid is still that job's
detach runner (``job_liveness._is_runner``). A recycled pid, a finished job,
or a pid owned by someone else is refused, never "best-effort" killed.

LAST LINE OF A RUNNING JOB (polish): a detach job running
``claude -p`` writes nothing to its log until it ends, so its tile showed
only an age. When the task's attachments dir holds a progress-card feed
whose ``"job"`` names that job, a LIVE job's line is the feed's headline
(else its running stage's label); the log line is the fallback, and for a
finished job the log line comes first.

Every ``last_line`` passes ``stream_scrubber.scrub_secrets`` plus a
``key=value`` rule (``token=…``, ``Authorization: Bearer …``) before it
leaves the server.
"""
from __future__ import annotations

import json
import os
import re
import signal
import time
from pathlib import Path
from typing import Any, Iterable

from . import job_liveness as _jl
from . import safe_files
from .stream_scrubber import REDACTED, scrub_secrets

KEEP_FINISHED_SECS = 24 * 3600
LAST_LINE_MAX = 200
TAIL_BYTES = 16 * 1024
# A turn whose transcript has not moved in this long is "possibly hung".
TURN_HUNG_SECS = _jl.HUNG_AFTER_SECS
# Global job roots hold hundreds of dirs; index them by task at most this often.
_ROOT_INDEX_TTL = 15.0
_MAX_ROOT_ENTRIES = 2000

STATUSES = ("queued", "running", "waiting_you", "done", "failed", "possibly_hung")
LIVE = ("queued", "running", "waiting_you", "possibly_hung")

# Secret-shaped values the pattern list in stream_scrubber does not cover:
# anything introduced by a credential-ish key. The VALUE is replaced, the key
# stays so the line still reads.
_KV_SECRET = re.compile(
    r"(?i)\b((?:[a-z0-9_.-]*(?:token|secret|passw(?:or)?d|api[_-]?key|apikey|"
    r"auth(?:orization)?|cookie|session|credential|private[_-]?key|sig))"
    r"\s*[=:]\s*)(?:bearer\s+|basic\s+)?(\"[^\"]*\"|'[^']*'|[^\s,;&\"']+)")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")
# Long opaque runs (hex/base64ish 32+ chars) are treated as secrets too.
_OPAQUE = re.compile(r"\b[A-Za-z0-9_+/=-]{40,}\b")
# A selfmod branch name is long and slashed but is not a secret: lowercase
# words joined by hyphens under selfmod/ (detail: the ship section
# would otherwise read "branch [REDACTED]").
_BRANCH_NAME = re.compile(r"selfmod/[a-z0-9]+(?:-[a-z0-9]+)*")


# A server filesystem path (CLAUDE.md security policy: never transmit a path
# under the root, home, etc, var or opt trees). Shown as "…/<last name>" so a line
# still reads ("wrote …/RESULT_X.md") without naming where it lives. Not
# preceded by a word char, ':' or '/' so a URL's path is left alone.
_SERVER_PATH = re.compile(
    r"(?<![\w:/.~-])/(?:root|home|etc|var|opt|srv|tmp|usr|proc|run|mnt)(?![\w.-])(?:/[^\s'\"`)\]>,;]*)?")


def _short_path(m: re.Match) -> str:
    tail = m.group(0).rstrip("/").rsplit("/", 1)[-1]
    return "…/" + tail if tail and m.group(0).count("/") > 1 else "…"


def redact(text: str | None) -> str | None:
    if text is None:
        return None
    out = scrub_secrets(str(text))
    # Paths first: a long path is otherwise eaten whole by _OPAQUE below.
    out = _SERVER_PATH.sub(_short_path, out)
    out = _KV_SECRET.sub(lambda m: m.group(1) + REDACTED, out)
    out = _BEARER.sub(lambda m: m.group(1) + " " + REDACTED, out)
    out = _OPAQUE.sub(lambda m: m.group(0) if _BRANCH_NAME.fullmatch(m.group(0)) else REDACTED, out)
    return out


def _clip(text: str | None) -> str | None:
    if not text:
        return None
    t = " ".join(str(text).split())
    if not t:
        return None
    t = redact(t) or ""
    return t if len(t) <= LAST_LINE_MAX else t[: LAST_LINE_MAX - 1] + "…"


def _tail_lines(path: Path, nbytes: int = TAIL_BYTES) -> list[str]:
    try:
        with safe_files.open_read(path) as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - nbytes))
            raw = fh.read()
    except OSError:
        return []
    lines = raw.decode("utf-8", "replace").splitlines()
    if size > nbytes and lines:
        lines = lines[1:]  # first one is probably cut mid-line
    return [ln for ln in lines if ln.strip()]


# The detach runner's closing marker, ``=== 2026-12-15T04:19:00Z exit=0``.
# Bookkeeping, never the job's own words (finished tiles showed it).
_EXIT_MARKER = re.compile(r"^=== \S+ exit=-?\d+$")
# A ``claude -p`` job ends on Neo's turn trailers ([TITLE: ...], [TOOLS: ...])
# and card markers: metadata for the parser, not the job's last word.
_TRAILER = re.compile(r"^\[(?:TOOLS|SUMMARY|TITLE|BLOCKED|DRAFT_CARD|CONNECT_CARD|SECRET_CARD):.*\]$")


# Lines that are never a person's sentence (readable): a lone
# bracket or punctuation run (the tail of a JSON blob, a rule, a code fence)
# and raw JSON or a JSON fragment (an object/array opener, a quoted key, a
# quoted array item).
_PUNCT_ONLY = re.compile(r"^[^A-Za-z0-9]+$")
_JSON_FRAG = re.compile(
    r"""^(?:[\w-]+:\s*[\[{]|\{|\[\s*(?:$|[\[{"\d\]-]|true\b|false\b|null\b)|"(?:[^"\\]|\\.)*"\s*(?::|,?$))""")
# Lines that carry no sentence of their own: a bare file name or path (also
# a bulleted one, a pytest node id, one with a trailing note in brackets or
# k=v tail), an image embed, an engine trace ("[promote] key: k=v",
# "db_lock unit=... proc=..."), or a lead-in that ends in a colon. Walked
# past; when nothing better is in the tail the tile gets the plain verdict.
_PATH_TOKEN = r"[`'\"]?[\w.~$@/-]*(?:/[\w.~$@-]+|\.[A-Za-z][A-Za-z0-9]{0,4})(?:::[\w\[\].-]+)?[`'\"]?"
_FILE_ONLY = re.compile(
    r"^" + _PATH_TOKEN + r"(?:\s*$|\s+\(.*\)\s*$|\s+[\w.-]+=.*$)")
_IMAGE_ONLY = re.compile(r"^(?:!\[[^\]]*\]\([^)]*\)\s*)+$")
_ENGINE_TRACE = re.compile(
    r"^(?:\[[a-z][\w-]*\]\s|==\s|[\w-]+\s+[\w.-]+=\S*\s+[\w.-]+="
    # git push chatter a ship job prints
    r"|remote:|To \S+$|\*?\s*\[new \w+\]|branch '[^']*' set up to track)")
# A bare commit sha / id on its own line.
_BARE_ID = re.compile(r"^[0-9a-f]{7,64}$|^[A-Za-z0-9_+/=-]{24,}$")
# A short lead-in ("Files are in the workspace:") introduces what follows
# and says nothing; a long sentence that happens to end on a colon ("REFUSED:
# 1 test fails ... when re-run:") is kept, minus that colon.
_LEAD_IN = re.compile(r":\s*$")
_LEAD_IN_MAX = 60
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)]|#{1,6})\s+")
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_MD_BOLD = re.compile(r"(\*\*|__)(.+?)\1")
_MD_CODE = re.compile(r"`+([^`]*)`+")


def strip_markdown(text: str | None) -> str | None:
    """A tile is plain text: drop a leading bullet/number/heading mark,
    **bold**, `code` and [text](url) -> text (the URL is dropped, never
    added). Only ever removes characters."""
    if not text:
        return text
    t = _BULLET.sub("", text, count=1)
    t = _MD_IMAGE.sub(lambda m: m.group(1), t)
    t = _MD_LINK.sub(lambda m: m.group(1), t)
    t = _MD_BOLD.sub(lambda m: m.group(2), t)
    t = _MD_CODE.sub(lambda m: m.group(1), t)
    return t.strip()


def _is_noise(raw: str) -> bool:
    """True for a line no person would read as the job's last word."""
    if _PUNCT_ONLY.match(raw) or _JSON_FRAG.match(raw) or _BARE_ID.match(raw):
        return True
    if _IMAGE_ONLY.match(_BULLET.sub("", raw, count=1).strip()):
        return True
    if _ENGINE_TRACE.match(raw):
        return True
    plain = strip_markdown(raw) or ""
    if not plain or _PUNCT_ONLY.match(plain) or _FILE_ONLY.match(plain) \
            or (_LEAD_IN.search(plain) and len(plain) < _LEAD_IN_MAX):
        return True
    return False


def last_log_line(path: Path) -> str | None:
    """Newest line of a plain log that reads like a sentence, markdown
    stripped, redacted and clipped. The runner's own ``=== start: [...]``
    header carries the full command (which may hold a secret argument), so
    it is skipped like any runner bookkeeping (every runner line opens with
    ``=== ``: the auth note, the closing ``=== <utc> exit=N`` marker). JSON, punctuation, bare file names, image
    embeds, engine traces and lead-ins are walked past; None when the tail
    holds nothing readable (the caller then says "Finished")."""
    for ln in reversed(_tail_lines(path)):
        s = ln.strip()
        if s.startswith("=== ") and (" start: " in s or s.startswith("=== auth:")):
            continue
        if _EXIT_MARKER.match(s) or _TRAILER.match(s):
            continue
        if s.startswith("=== ") or _is_noise(s):
            continue
        return _clip(_LEAD_IN.sub("", strip_markdown(s) or "").rstrip())
    return None


def last_transcript_line(path: Path) -> str | None:
    """Newest human-readable beat of a stream-json transcript: the last
    assistant text, else "Using <tool>"."""
    for ln in reversed(_tail_lines(path)):
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(ev, dict) or ev.get("type") != "assistant":
            continue
        content = ((ev.get("message") or {}).get("content")) or []
        if not isinstance(content, list):
            continue
        for block in reversed(content):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and (block.get("text") or "").strip():
                return _clip(strip_markdown(block["text"]))
            if block.get("type") == "tool_use" and block.get("name"):
                return _clip(f"Using {block['name']}")
    return None


# ------------------------------------------------------------------ feeds

FEED_MAX_FILES = 300
FEED_MAX_BYTES = 512 * 1024
_FEED_CACHE: dict[str, tuple] = {}


def _feed_line(feed: dict) -> str | None:
    """What a progress feed says the job is doing now: the headline, else
    the running stage's label (with its note)."""
    head = feed.get("headline")
    if isinstance(head, str) and head.strip():
        return head
    for st in feed.get("stages") or []:
        if isinstance(st, dict) and st.get("state") == "running" and st.get("label"):
            note = st.get("note")
            return f"{st['label']}: {note}" if isinstance(note, str) and note.strip() \
                else str(st["label"])
    return None


def feed_lines(attach_dir: Path | None) -> dict[str, str]:
    """{job name: clipped, redacted line} from the progress feeds (``*.json``
    with a ``"job"`` field) in one task's attachments dir. Regular files
    only (a symlink is never followed out of the dir), small files only, and
    parsed at most once per (mtime, size). Newest ``updated`` wins when two
    feeds name the same job."""
    return {k: v["line"] for k, v in feed_index(attach_dir).items() if v.get("line")}


def feed_index(attach_dir: Path | None) -> dict[str, dict]:
    """{job name: {line, path, watch}} -- feed_lines' scan, also saying WHICH
    feed file names the job (the heartbeat watches its content) and the
    paths it declared under "watch"."""
    if attach_dir is None:
        return {}
    best: dict[str, tuple[float, dict]] = {}
    best_line: dict[str, tuple[float, str]] = {}
    try:
        it = os.scandir(attach_dir)
    except OSError:
        return {}
    with it:
        n = 0
        for de in it:
            if not de.name.endswith(".json"):
                continue
            n += 1
            if n > FEED_MAX_FILES:
                break
            try:
                if not de.is_file(follow_symlinks=False):
                    continue
                stt = de.stat(follow_symlinks=False)
            except OSError:
                continue
            if stt.st_size > FEED_MAX_BYTES:
                continue
            hit = _FEED_CACHE.get(de.path)
            if hit and hit[0] == stt.st_mtime and hit[1] == stt.st_size:
                job, line, upd, watch = hit[2], hit[3], hit[4], hit[5]
            else:
                job, line, upd, watch = None, None, 0.0, ()
                try:
                    with safe_files.open_read(de.path) as fh:
                        feed = json.loads(fh.read(FEED_MAX_BYTES).decode("utf-8", "replace"))
                except (OSError, ValueError):
                    feed = None
                if isinstance(feed, dict) and isinstance(feed.get("job"), str):
                    job = feed["job"]
                    line = _clip(strip_markdown(_feed_line(feed)))
                    try:
                        upd = float(feed.get("updated") or 0)
                    except (TypeError, ValueError):
                        upd = 0.0
                    watch = tuple(w for w in (feed.get("watch") or []) if isinstance(w, str))[:16]
                _FEED_CACHE[de.path] = (stt.st_mtime, stt.st_size, job, line, upd, watch)
            if job and (job not in best or upd > best[job][0]):
                best[job] = (upd, {"line": None, "path": de.path, "watch": list(watch)})
            if job and line and (job not in best_line or upd > best_line[job][0]):
                best_line[job] = (upd, line)
    out = {k: v[1] for k, v in best.items()}
    for k, (_u, line) in best_line.items():
        out[k]["line"] = line
    return out


def _mtime(p: Path | str | None) -> float | None:
    if not p:
        return None
    try:
        return os.stat(p).st_mtime
    except OSError:
        return None


# ------------------------------------------------------------------ turns

def turn_items(task: dict, ages: list | None, inflight: dict | None,
               *, now: float) -> list[dict]:
    """``ages`` is ``_live_worker_ages``' answer: None = the scan FAILED (the
    caller reports scan_failed; no turn item is invented either way)."""
    jsonl = (task or {}).get("result_jsonl_path")
    act = _mtime(jsonl)
    line = last_transcript_line(Path(jsonl)) if jsonl else None

    def _status(started: float | None, last: float | None) -> str:
        ref = last if last is not None else started
        if ref is not None and now - ref > TURN_HUNG_SECS:
            return "possibly_hung"
        return "running"

    def _item(id_: str, started: float | None, pid: int | None) -> dict:
        ta = turn_activity(task, started, live=True, now=now)
        last = max([x for x in (act, ta["last"]) if x] or [0]) or None
        return {
            "id": id_, "kind": "turn", "name": "This turn",
            "status": _status(started, last),
            "started_at": int(started) if started else None,
            "last_activity_at": int(last) if last else None, "last_line": line,
            "cost_usd": None, "device": None, "tab": None, "pid": pid,
            "stoppable": True, "model": ta["model"], "heartbeat": ta["heartbeat"],
        }

    items = []
    for pid, age in (ages or []):
        items.append(_item(f"turn:{int(pid)}", now - float(age), int(pid)))
    if not items and inflight:
        started = inflight.get("started_at")
        items.append(_item("turn:current", float(started) if started else None, None))
    return items


# ------------------------------------------------------------------- jobs

_ROOT_CACHE: dict[str, tuple[float, dict[int, list[str]]]] = {}


def _read_job(jd: Path) -> dict | None:
    try:
        meta = json.loads(safe_files.text(jd / "job.json"))
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def _task_of(meta: dict) -> int | None:
    tn = meta.get("task_number")
    try:
        return int(tn) if tn is not None and str(tn).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _index_root(root: Path, *, now: float) -> dict[int, list[str]]:
    """{task_number: [job names]} for one global ``.echo-jobs`` root, cached
    for _ROOT_INDEX_TTL so a 5s poll does not re-read hundreds of job.json."""
    key = str(root)
    hit = _ROOT_CACHE.get(key)
    if hit and now - hit[0] < _ROOT_INDEX_TTL:
        return hit[1]
    idx: dict[int, list[str]] = {}
    try:
        names = os.listdir(root)
    except OSError:
        names = []
    for name in names[:_MAX_ROOT_ENTRIES]:
        if not _jl.NAME_RE.match(name):
            continue
        meta = _read_job(root / name)
        tn = _task_of(meta) if meta else None
        if tn is not None:
            idx.setdefault(tn, []).append(name)
    _ROOT_CACHE[key] = (now, idx)
    return idx


def job_dirs_for_task(task_number: int, workspace: Path | None,
                      extra_roots: Iterable[Path] = (), *, now: float
                      ) -> list[tuple[Path, Path, dict]]:
    """(owner_dir, job_dir, job.json) for every detach job that belongs to
    ``task_number``. ``owner_dir`` is the directory holding ``.echo-jobs``
    (what job_liveness confines names to)."""
    out: list[tuple[Path, Path, dict]] = []
    seen: set[str] = set()
    tn = int(task_number)
    if workspace is not None:
        root = Path(workspace) / _jl.JOBS_DIRNAME
        try:
            names = os.listdir(root)
        except OSError:
            names = []
        for name in names[:_MAX_ROOT_ENTRIES]:
            if not _jl.NAME_RE.match(name):
                continue
            jd = root / name
            meta = _read_job(jd)
            if meta is None:
                continue
            owner = _task_of(meta)
            # THE SCOPING GUARD: a job naming another task is that task's.
            if owner is not None and owner != tn:
                continue
            out.append((Path(workspace), jd, meta))
            seen.add(os.path.realpath(jd))
    for r in extra_roots:
        root = Path(r)
        if root.name != _jl.JOBS_DIRNAME:
            continue
        for name in _index_root(root, now=now).get(tn, []):
            jd = root / name
            if os.path.realpath(jd) in seen:
                continue
            meta = _read_job(jd)
            # Re-check on the fresh read: the index may be up to TTL old.
            if meta is None or _task_of(meta) != tn:
                continue
            out.append((root.parent, jd, meta))
            seen.add(os.path.realpath(jd))
    return out


def _expired_early(jd: Path, meta: dict, status: str, *, now: float) -> bool:
    """job_items' age-out rules that do NOT depend on job_activity, so an
    expired job is dropped BEFORE its transcripts are scanned. A task with
    hundreds of finished jobs (3950: 304, 297 older than a day) spent 8.5 s
    cold scanning transcripts the panel then threw away.
    job_activity never changes a done/failed/queued status, and
    a set ``finished_at`` is exactly what job_items ages a finished job on,
    so the list is identical; a finished job WITHOUT finished_at still takes
    the full path."""
    if status == "queued":
        made = meta.get("created_at") or _mtime(jd / "job.json")
        return made is not None and now - float(made) > KEEP_FINISHED_SECS
    if status in ("done", "failed"):
        fin = meta.get("finished_at")
        return bool(fin) and now - float(int(fin)) > KEEP_FINISHED_SECS
    return False


def _job_item(owner_dir: Path, jd: Path, meta: dict, *, now: float,
              feed_line: str | None = None, feed: dict | None = None,
              drop_expired: bool = False) -> dict | None:
    try:
        lv = _jl.liveness(owner_dir, jd.name, now=now)
    except _jl.LivenessRefused:
        return None
    st = lv.get("state")
    if st == "running":
        status = "running"
    elif st == "hung":
        status = "possibly_hung"
    elif st == "finished":
        status = "done"
    elif st == "stopped":
        status = "failed"
    else:  # "unknown": no pid recorded yet = not started (queued)
        status = "failed" if meta.get("state") == "done" else "queued"
    if drop_expired and _expired_early(jd, meta, status, now=now):
        return None
    started = meta.get("started_at") or meta.get("created_at")
    finished = meta.get("finished_at")
    act = None
    if lv.get("last_activity_secs") is not None:
        act = int(now - lv["last_activity_secs"])
    elif finished:
        act = int(finished)
    actv = job_activity(owner_dir, jd, meta, lv, status, now=now, feed=feed)
    # ONE activity number drives both the heartbeat and the alive line: a
    # claude -p job whose log is empty but whose transcript moved a minute
    # ago is running, not hung (heartbeat rule).
    if actv["last"] is not None:
        if act is None or actv["last"] > act:
            act = int(actv["last"])
        quiet = now - act > _jl.HUNG_AFTER_SECS
        if status == "possibly_hung" and not quiet:
            status = "running"
        elif status == "running" and quiet:
            status = "possibly_hung"
    return {
        "id": f"job:{jd.name}", "kind": "job", "name": str(meta.get("name") or jd.name),
        "status": status,
        "started_at": int(started) if started else None,
        "finished_at": int(finished) if finished else None,
        "last_activity_at": act,
        "last_line": _job_line(status, jd, feed_line, lv.get("exit"), meta),
        **_job_cost_fields(jd, meta),
        "device": None, "tab": None,
        "exit": lv.get("exit"),
        "stoppable": bool(lv.get("alive")),
        "model": actv["model"],
        "heartbeat": actv["heartbeat"],
    }


# ---------------------------------------------- model / heartbeat / stream

def _job_transcripts(jd: Path, cwd: str | None = None) -> tuple[Any, Any]:
    """(transcript, since) for every session this job's claude shim tagged,
    and a signature that changes when the sessions file does. ``cwd`` (the
    job's launch dir) lets job_cost find the CLI's project dir directly."""
    from . import job_cost
    sig = None
    try:
        st = os.stat(Path(jd) / job_cost.SESSIONS_FILE)
        sig = (st.st_ino, st.st_size, st.st_mtime)
    except OSError:
        return (lambda: []), None

    def files():
        out: list[tuple[Path, float | None]] = []
        for s in job_cost.read_sessions(jd):
            sid = str(s.get("id") or "")
            if s.get("mode") == "untracked" or not job_cost._UUID.match(sid):
                continue
            since = s.get("since") if s.get("mode") == "resumed" else None
            since = float(since) if isinstance(since, (int, float)) else None
            for p in job_cost._transcripts(str(s.get("config_dir") or ""), sid, cwd):
                out.append((p, since))
        return out
    return files, sig


def _cmd_text(meta: dict) -> str:
    """The launch command as shell text, each argument's OWN newlines kept
    (a ``bash -c`` body stays multi-line, so its heredocs stay heredocs)."""
    cmd = meta.get("cmd") or []
    if isinstance(cmd, str):
        return cmd
    return " ".join(str(c) for c in cmd)


def _is_claude_job(meta: dict, script_text: str) -> bool:
    """A job that RUNS claude: in its command or its wrapper script, in
    command position. A brief that only talks about claude is not one."""
    from . import worker_activity as wa
    return bool(wa.claude_calls([_cmd_text(meta), script_text or ""]))


def job_activity(owner_dir: Path, jd: Path, meta: dict, lv: dict, status: str,
                 *, now: float, feed: dict | None = None) -> dict:
    """model, heartbeat, last activity and the transcript Activity for one
    detach job. See neo.core.worker_activity for the rules."""
    from . import worker_activity as wa
    live = status in LIVE
    started = meta.get("started_at") or meta.get("created_at")
    finished = meta.get("finished_at")
    files_fn, sig = _job_transcripts(jd, str(_job_cwd(meta, owner_dir)))
    act = None
    if sig is not None:
        act = wa.scan(f"job:{os.path.realpath(jd)}", files_fn, lambda t: redact(t) or "",
                      live=live, now=now, sig=sig)
    model = None
    if act is not None and act.models():
        model = wa.model_field(act.models(), "transcript")
    else:
        script = _wrapper_script_text(meta)
        if _is_claude_job(meta, script):
            req = wa.requested_model([_cmd_text(meta), script])
            if req:
                model = wa.model_field([req], "requested")
    # What the polls can see of a non-transcript worker: log growth, watched
    # writes, feed content changes. Sampled only while the job is live.
    obs = None
    key = f"job:{os.path.realpath(jd)}"
    if live:
        signals = {"log": wa.file_signal(Path(jd) / "log")}
        log_mt = signals["log"][1]
        if log_mt and started and log_mt <= float(started) + _jl.LOG_HEADER_GRACE_SECS:
            signals["log"] = (None, None)  # the runner's own start header is not work
        if feed:
            signals["feed"] = wa.feed_signal(Path(feed["path"])) if feed.get("path") else (None, None)
            for i, w in enumerate((feed.get("watch") or [])[:_jl.MAX_WATCH]):
                try:
                    wp = _jl.watch_path(Path(owner_dir), w)
                except _jl.LivenessRefused:
                    continue
                signals[f"watch{i}"] = wa.file_signal(wp)
        obs = wa.observe(key, signals, now)
    else:
        obs = wa._OBS.get(key)
    hb = wa.heartbeat(act, obs, live=live, started=started, finished=finished, now=now,
                      transcript_covered=act is not None)
    last = wa.last_activity(act.last if act else None, obs.last if obs else None)
    return {"model": model, "heartbeat": hb, "last": last, "activity": act,
            "has_sessions": act is not None}


def turn_activity(task: dict, started: float | None, *, live: bool, now: float) -> dict:
    """The turn's model and heartbeat from its own stream-json result file
    -- only when that file was written during THIS turn (an older file is
    the previous turn's, and its model is not this one's)."""
    from . import worker_activity as wa
    path = (task or {}).get("result_jsonl_path")
    mt = _mtime(path)
    if not path or mt is None or (started and mt < float(started) - 5):
        return {"model": None, "heartbeat": None, "last": None, "activity": None}
    try:
        st = os.stat(path)
        sig = (st.st_ino,)
    except OSError:
        return {"model": None, "heartbeat": None, "last": None, "activity": None}
    act = wa.scan(f"turn:{os.path.realpath(path)}", lambda: [(Path(path), started)],
                  lambda t: redact(t) or "", live=live, now=now, sig=sig)
    ids = act.models() or ([act.init_model] if act.init_model else [])
    model = wa.model_field(ids, "turn")
    hb = wa.heartbeat(act, None, live=live, started=started, finished=None, now=now,
                      transcript_covered=True)
    return {"model": model, "heartbeat": hb, "last": act.last, "activity": act}


def stream_entries(act) -> list[dict]:
    return [dict(e) for e in (act.stream if act is not None else [])]


def _job_cost_fields(jd: Path, meta: dict) -> dict:
    """``cost_usd`` + the words that say what it is, from the ``cost.json``
    the runner writes when a job ends (neo.core.job_cost). A job
    without one (every job before it, a non-Claude job, a running job)
    stays blank -- never estimated here."""
    blank = {"cost_usd": None, "cost_lower_bound": None, "cost_note": None}
    try:
        from . import job_cost
        c = job_cost.read_cost(jd)
    except Exception:  # noqa: BLE001 -- a bad cost file never breaks the panel
        return blank
    if not c:
        return blank
    cmd = meta.get("cmd") or []
    bare = bool(cmd) and os.path.basename(str(cmd[0])) == "claude"
    # Only a job that IS one bare claude, with every launch tagged and priced,
    # is the whole figure. Anything else may have spent through a path the
    # shim never saw (an absolute-path or SDK-bundled claude): at least this.
    lower = not (bare and c.get("complete"))
    parts = ["Claude calls made through this job's claude, priced at API rates"]
    if c.get("untracked"):
        parts.append(f"{int(c['untracked'])} launch(es) could not be tracked")
    if c.get("unpriced_models"):
        parts.append("unpriced (no rate on file): " + ", ".join(map(str, c["unpriced_models"]))[:120])
    if lower:
        parts.append("a lower bound: Claude started any other way is not counted")
    if c.get("meter") == "seat":
        parts.append("run on a seat, so this is the API-rate equivalent, not money billed")
    return {"cost_usd": round(float(c["usd"]), 4), "cost_lower_bound": lower,
            "cost_note": "; ".join(parts) + "."}


def _job_line(status: str, jd: Path, feed_line: str | None,
              exit_rc: int | None = None, meta: dict | None = None) -> str | None:
    """A live job's own progress feed says more than its (often empty) log;
    a finished job's log tail is its real last word. A finished job with
    nothing to say gets a plain verdict, never a runner marker."""
    if status in LIVE:
        line = feed_line or last_log_line(jd / "log")
        # A running job with no feed and nothing readable yet (a promotion
        # check waiting on CI) still says SOMETHING (live check).
        return line or ("Running" if status == "running" else None)
    # A ship / promotion job's real last word is its verdict, not the
    # voice-gate pytest summary or "Finished" (live check).
    if meta is not None:
        ship = ship_outcome(jd, meta, status, exit_rc)
        if ship and ship.get("summary"):
            return _clip(ship["summary"])
    line = last_log_line(jd / "log") or feed_line
    if line:
        return line
    if status == "done":
        return "Finished"
    if status == "failed":
        return f"Failed (exit {exit_rc})" if exit_rc is not None else "Failed"
    return None


def job_items(task_number: int, workspace: Path | None,
              extra_roots: Iterable[Path] = (), *, now: float) -> list[dict]:
    items = []
    feeds = feed_index(Path(workspace) / "attachments") if workspace is not None else {}
    for owner_dir, jd, meta in job_dirs_for_task(task_number, workspace, extra_roots, now=now):
        fd = feeds.get(jd.name)
        it = _job_item(owner_dir, jd, meta, now=now, feed_line=(fd or {}).get("line"), feed=fd,
                       drop_expired=True)
        if it is None:
            continue
        if it["status"] == "queued":
            made = meta.get("created_at") or _mtime(jd / "job.json")
            if made is not None and now - float(made) > KEEP_FINISHED_SECS:
                continue  # never started in a day: a dead launch, not a queue
        if it["status"] in ("done", "failed"):
            end = it.get("finished_at") or it.get("last_activity_at") or _mtime(jd / "exit") \
                or _mtime(jd / "log") or it.get("started_at")
            if end is None or now - float(end) > KEEP_FINISHED_SECS:
                continue
        items.append(it)
    return items


def find_job(task_number: int, job_name: str, workspace: Path | None,
             extra_roots: Iterable[Path] = (), *, now: float | None = None
             ) -> tuple[Path, Path, dict] | None:
    now = time.time() if now is None else now
    for owner_dir, jd, meta in job_dirs_for_task(task_number, workspace, extra_roots, now=now):
        if jd.name == job_name:
            return owner_dir, jd, meta
    return None


class StopRefused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def stop_job(jd: Path, *, sig: int = signal.SIGTERM) -> dict:
    """Signal the process group of the runner named by THIS job's pid file,
    only if /proc still says it is this job's runner. Raises StopRefused."""
    txt = safe_files.text(Path(jd) / "pid", 100).strip()  # "": queued or never started
    if not txt.isdigit():
        raise StopRefused("no_pid")
    pid = int(txt)
    st = _jl._proc_state(pid)
    if not st or st in ("Z", "X"):
        raise StopRefused("not_running")
    # THE STOP GUARD: the pid must still be this job's detach runner.
    if not _jl._is_runner(pid, Path(jd).resolve()):
        raise StopRefused("pid_not_this_job")
    try:
        pgid = os.getpgid(pid)
    except OSError:
        raise StopRefused("not_running")
    try:
        if pgid == pid:
            os.killpg(pgid, sig)  # runner is a session leader (start_new_session)
        else:
            os.kill(pid, sig)  # never signal a group the runner merely joined
    except ProcessLookupError:
        raise StopRefused("not_running")
    except PermissionError:
        raise StopRefused("not_permitted")
    try:
        (Path(jd) / "stopped").write_text(f"{int(time.time())}\n")
    except OSError:
        pass
    return {"pid": pid, "group": pgid == pid}


# ------------------------------------------------------------------ panes

def pane_items(runs: Iterable[dict], *, now: float) -> list[dict]:
    """Background Pane Pilot runs (browser_session._bg_pilot_view shape)."""
    items = []
    for run in runs:
        if not isinstance(run, dict) or not run.get("id"):
            continue
        st = run.get("state")
        status = {"running": "running", "retrying": "running", "resumed": "running",
                  "waiting_on_you": "waiting_you", "done": "done",
                  "failed": "failed"}.get(st, "running")
        result = run.get("result") or {}
        ended = run.get("ended")
        if status in ("done", "failed") and ended and now - float(ended) > KEEP_FINISHED_SECS:
            continue
        line = result.get("summary") or result.get("needs_human") or result.get("error") \
            or run.get("status")
        dev = run.get("device") if isinstance(run.get("device"), (str, dict)) else None
        items.append({
            "id": f"pane:{run['id']}", "kind": "pane",
            "name": "Pane Pilot: " + (" ".join(str(run.get("goal") or "browser").split())[:80]),
            "status": status,
            "started_at": run.get("started"), "finished_at": ended,
            "last_activity_at": ended or run.get("started"),
            "last_line": _clip(line),
            "cost_usd": None,
            "device": dev if isinstance(dev, str) else ((dev or {}).get("label") if dev else None),
            # The chip shows the SITE the run's tab is on (read live off the
            # thread's tab registry by _bg_pilot_view), not an opaque target id.
            "tab": run.get("site") if isinstance(run.get("site"), str) else None,
            "run": str(run["id"]),
            # Stoppable from the panel while it holds the pane; the route
            # re-checks (task, requester, run id) before cancelling anything.
            "stoppable": status in ("running", "waiting_you"),
            # Pane Pilot records no model on its run (worker_activity.
            # PANE_PILOT_GAP): no chip rather than a guessed default.
            "model": None, "heartbeat": None,
        })
    return items


# ------------------------------------------------------------------ union

def sort_items(items: list[dict]) -> list[dict]:
    """Live first (needs-you first among them), newest activity first; then
    finished, most recently finished first."""
    rank = {"waiting_you": 0, "possibly_hung": 1, "running": 2, "queued": 3,
            "failed": 4, "done": 5}

    def key(it):
        live = 0 if it.get("status") in LIVE else 1
        t = it.get("last_activity_at") or it.get("finished_at") or it.get("started_at") or 0
        return (live, rank.get(it.get("status"), 9) if live == 0 else 0, -float(t))
    return sorted(items, key=key)


def collect(task: dict, *, ages: list | None, inflight: dict | None,
            workspace: Path | None, extra_roots: Iterable[Path] = (),
            pilot_runs: Iterable[dict] = (), now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    tn = int(task["task_number"])
    items = turn_items(task, ages, inflight, now=now)
    items += job_items(tn, workspace, extra_roots, now=now)
    items += pane_items(pilot_runs, now=now)
    return sort_items(items)


def default_job_roots() -> list[Path]:
    """Where detach jobs land outside a task workspace: ``~/.echo-jobs`` (the
    service user's) and the repo's ``.echo-jobs``. Overridable for tests and
    other layouts with NEO_WORKER_JOB_ROOTS (os.pathsep-separated)."""
    env = os.environ.get("NEO_WORKER_JOB_ROOTS")
    if env is not None:
        return [Path(p) for p in env.split(os.pathsep) if p]
    roots = [Path(os.path.expanduser("~")) / _jl.JOBS_DIRNAME,
             Path(__file__).resolve().parents[2] / _jl.JOBS_DIRNAME]
    # job_liveness confines a name to <owner>/.echo-jobs/<name>, so a root
    # is only usable when it IS a ".echo-jobs" directory.
    return [r for r in roots if r.name == _jl.JOBS_DIRNAME and r.is_dir()]


# ------------------------------------------------------------ ship verdict

SHIP_TAIL_BYTES = 64 * 1024
_SHA = r"[0-9a-f]{7,40}"
_RE_PROMOTED = re.compile(r"^\[promote\] promoted: branch=(\S+) sha=(" + _SHA + r")")
_RE_REFUSED = re.compile(r"^REFUSED:\s*(.+)$")
_RE_ALREADY = re.compile(r"^ALREADY SHIPPED:\s*(.+)$")
_RE_ALREADY_SHA = re.compile(r"\bas (" + _SHA + r")\b")
_RE_CARD_LINE = re.compile(r"^\[promote\] approval_card: branch=(\S+) task=(\d+)(?: sha=(\S+))?")
_RE_CARD_MARKER = re.compile(r"^\[DRAFT_CARD:\s*(\{.*\})\s*\]$")
_RE_BRANCH_KV = re.compile(r"\bbranch=(selfmod/[\w./-]+)")


def _cmd_words(meta: dict) -> list[str]:
    cmd = meta.get("cmd") or []
    if isinstance(cmd, str):
        cmd = [cmd]
    words: list[str] = []
    for c in cmd:
        words += str(c).split()
    return words


def _wrapper_script_text(meta: dict) -> str:
    """The text of a ``bash X.sh`` / ``sh X.sh`` / ``./X.sh`` job's script
    (regular file, no symlink, <=64KB, inside the job's cwd); else ''."""
    cmd = meta.get("cmd") or []
    if not isinstance(cmd, list) or not cmd:
        return ""
    if os.path.basename(str(cmd[0])) in ("bash", "sh") and len(cmd) >= 2 \
            and not str(cmd[1]).startswith("-"):
        rel = str(cmd[1])
    elif str(cmd[0]).endswith(".sh"):
        rel = str(cmd[0])          # executed directly: ./wp-live.sh
    else:
        return ""
    cwd = meta.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return ""
    p = _safe_file(Path(cwd), rel, 64 * 1024)
    return _read_text(p, 64 * 1024) if p is not None else ""


def _ship_kind(words: list[str], meta: dict) -> str | None:
    """Which engine this job runs: its own command, or the wrapper script it
    runs, must call it. A ship JSON that merely appears in some other job's
    log is not a ship (readable-lines rule)."""
    base = [os.path.basename(w) for w in words]
    if "selfmod_ship.py" in base:
        return "ship"
    if "neo_promote.py" in base:
        return "check" if "--check" in words else "promote"
    text = _wrapper_script_text(meta)
    if "selfmod_ship.py" in text:
        return "ship"
    if "neo_promote.py" in text:
        return "check" if "--check" in text else "promote"
    return None


def ship_outcome(jd: Path, meta: dict, status: str, exit_rc: int | None) -> dict | None:
    """The verdict a ship (tools/selfmod_ship.py) or promotion
    (tools/neo_promote.py) job printed, read off the engine's OWN final JSON
    and its REFUSED / ALREADY SHIPPED / ``[promote] promoted:`` lines. Never
    inferred from anything else: no parse = None (detail)."""
    lines = _tail_lines(Path(jd) / "log", SHIP_TAIL_BYTES)
    words = _cmd_words(meta)
    kind = _ship_kind(words, meta)
    if kind is None:
        return None
    out: dict[str, Any] = {"kind": kind, "branch": None, "sha": None,
                           "outcome": None, "reason": None, "card": None,
                           "check_exit": None}
    if "--branch" in words:
        i = words.index("--branch")
        if i + 1 < len(words) and words[i + 1].startswith("selfmod/"):
            out["branch"] = words[i + 1]
    refused = already = promoted = None
    for ln in lines:
        s = ln.strip()
        m = _RE_REFUSED.match(s)
        if m:
            refused = m.group(1)
            continue
        m = _RE_ALREADY.match(s)
        if m:
            already = m.group(1)
            continue
        m = _RE_PROMOTED.match(s)
        if m:
            promoted = (m.group(1), m.group(2))
            continue
        m = _RE_CARD_LINE.match(s)
        if m:
            out["branch"] = out["branch"] or m.group(1)
            out["card"] = {"task": int(m.group(2))}
            if m.group(3) and re.fullmatch(_SHA, m.group(3)):
                out["sha"] = m.group(3)
            continue
        m = _RE_CARD_MARKER.match(s)
        if m:
            try:
                card = json.loads(m.group(1))
            except ValueError:
                card = None
            if isinstance(card, dict) and card.get("type") == "selfmod":
                out["branch"] = card.get("branch") or out["branch"]
                if isinstance(card.get("sha"), str) and re.fullmatch(_SHA, card["sha"]):
                    out["sha"] = card["sha"]
                out["card"] = {**(out["card"] or {}),
                               "draft_id": str(card.get("draft_id") or "")[:120] or None}
            continue
        if s.startswith("{") and '"check_exit"' in s:
            try:
                res = json.loads(s)
            except ValueError:
                res = None
            if isinstance(res, dict):
                out["branch"] = res.get("branch") or out["branch"]
                if isinstance(res.get("sha"), str) and re.fullmatch(_SHA, res["sha"]):
                    out["sha"] = res["sha"]
                ce = res.get("check_exit")
                out["check_exit"] = ce if isinstance(ce, int) else None
            continue
        if not out["branch"]:
            mb = _RE_BRANCH_KV.search(s)
            if mb:
                out["branch"] = mb.group(1)
    finished = status in ("done", "failed")
    if promoted:
        out["outcome"] = "shipped"
        out["branch"] = out["branch"] or promoted[0]
        out["sha"] = promoted[1]
    elif already:
        out["outcome"] = "already_shipped"
        out["reason"] = already
        m = _RE_ALREADY_SHA.search(already)
        if m:
            out["sha"] = m.group(1)
    elif refused:
        out["outcome"] = "refused"
        out["reason"] = refused
    elif out["check_exit"] is not None:
        out["outcome"] = "passed" if out["check_exit"] == 0 else (
            "refused" if out["check_exit"] == 3 else "failed")
    elif not finished:
        out["outcome"] = "running"
    elif kind == "check" and exit_rc == 0 and status == "done":
        out["outcome"] = "passed"
    elif status == "failed" or (exit_rc not in (None, 0)):
        out["outcome"] = "failed"
    if out["reason"]:
        out["reason"] = redact(" ".join(str(out["reason"]).split()))[:300]
    out["summary"] = _ship_summary(out, exit_rc)
    return out


def _ship_summary(o: dict, exit_rc: int | None) -> str | None:
    sha7 = (o.get("sha") or "")[:7]
    oc = o.get("outcome")
    if oc == "shipped":
        return f"Shipped {sha7}" if sha7 else "Shipped"
    if oc == "already_shipped":
        return f"Already shipped {sha7}" if sha7 else "Already shipped"
    if oc == "refused":
        return f"Refused: {o['reason']}" if o.get("reason") else "Refused"
    if oc == "passed":
        if o.get("kind") == "ship":
            return f"Check passed, {sha7} pushed" if sha7 else "Check passed"
        return "Check passed"
    if oc == "failed":
        return f"Failed (exit {exit_rc})" if exit_rc not in (None, 0) else (
            f"Ship failed (check exit {o['check_exit']})" if o.get("check_exit") is not None else "Failed")
    return None


# ------------------------------------------------------------------ detail

DETAIL_LOG_LINES = 200
DETAIL_LOG_BYTES = 96 * 1024
DETAIL_LINE_MAX = 400
BRIEF_LINES = 40
BRIEF_MAX_BYTES = 256 * 1024
RESULT_MAX_BYTES = 128 * 1024
FILES_MAX = 24
_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp")
_CAT_ARG = re.compile(r"""\$\(\s*(?:cat\s+|<\s*)["']?([^"'()\s]+)["']?\s*\)""")
_RESULT_NAME = re.compile(r"\b(RESULT[\w.-]*\.md)\b")
_WRITE_CUE = re.compile(r"(?i)\b(?:write|writes|wrote|written|result\s*(?:->|→|:))")
_ATTACH_NAME = re.compile(r"attachments/([A-Za-z0-9][\w.-]{0,120}\.[A-Za-z0-9]{1,5})\b")


def _inside_dir(root: Path, cand: Path) -> bool:
    try:
        r, c = os.path.realpath(root), os.path.realpath(cand)
        return os.path.commonpath([r, c]) == r
    except ValueError:
        return False


def _safe_file(root: Path, rel: str, max_bytes: int) -> Path | None:
    """``rel`` as a REGULAR file (no symlink) inside ``root``, small enough
    to read; else None. The only way a name from a log/brief becomes a path."""
    if not rel or "\x00" in rel:
        return None
    cand = (Path(root) / rel) if not os.path.isabs(rel) else Path(rel)
    try:
        st = os.lstat(cand)
    except OSError:
        return None
    import stat as _stat
    if not _stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
        return None
    if not _inside_dir(root, cand):
        return None
    return cand


def _read_text(p: Path, max_bytes: int) -> str:
    return safe_files.text(p, max_bytes)


def _redact_line(s: str) -> str:
    s = redact(s.rstrip("\n")) or ""
    return s if len(s) <= DETAIL_LINE_MAX else s[: DETAIL_LINE_MAX - 1] + "…"


def _job_cwd(meta: dict, owner_dir: Path) -> Path:
    cwd = meta.get("cwd")
    return Path(cwd) if isinstance(cwd, str) and cwd else Path(owner_dir)


def launch_brief(meta: dict, owner_dir: Path, workspace: Path | None) -> dict:
    """What the job was asked to do: its command, the wrapper script when that
    script sits in THIS task's workspace, and the brief a ``claude -p
    "$(cat X.md)"`` call reads, when X resolves inside the workspace."""
    cmd = meta.get("cmd") or []
    if isinstance(cmd, str):
        cmd = [cmd]
    import shlex
    try:
        command = shlex.join([str(c) for c in cmd])
    except Exception:  # noqa: BLE001
        command = " ".join(map(str, cmd))
    out: dict[str, Any] = {"command": _redact_line(command) if command else None,
                           "script": None, "brief": None, "_brief_text": "",
                           "_script_text": ""}
    if workspace is None:
        return out
    ws = Path(workspace)
    cwd = _job_cwd(meta, owner_dir)
    script_text = ""
    if cmd and os.path.basename(str(cmd[0])) in ("bash", "sh") and len(cmd) >= 2 \
            and not str(cmd[1]).startswith("-"):
        sp = _safe_file(cwd, str(cmd[1]), 64 * 1024)
        if sp is not None and _inside_dir(ws, sp):
            script_text = _read_text(sp, 64 * 1024)
            lines = script_text.splitlines()
            out["script"] = {"name": sp.name,
                             "lines": [_redact_line(x) for x in lines[:BRIEF_LINES]],
                             "truncated": len(lines) > BRIEF_LINES}
            out["_script_text"] = script_text
    for src in [script_text, *map(str, cmd)]:
        m = _CAT_ARG.search(src or "")
        if not m:
            continue
        bp = _safe_file(cwd, m.group(1), BRIEF_MAX_BYTES)
        if bp is None or not _inside_dir(ws, bp):
            continue
        text = _read_text(bp, BRIEF_MAX_BYTES)
        lines = text.splitlines()
        out["brief"] = {"name": bp.name,
                        "lines": [_redact_line(x) for x in lines[:BRIEF_LINES]],
                        "truncated": len(lines) > BRIEF_LINES}
        out["_brief_text"] = text
        break
    return out


def _is_claude_print(meta: dict, script_text: str) -> bool:
    words = _cmd_words(meta)
    text = " ".join(words) + "\n" + (script_text or "")
    return bool(re.search(r"\bclaude\b[^\n]*\s(?:-p|--print)\b", text))


def log_tail(jd: Path) -> list[str]:
    """Last DETAIL_LOG_LINES lines of the job log, the runner's start header
    and auth note dropped (the command is shown on its own), every line
    through the tile's redaction."""
    out = []
    for ln in _tail_lines(Path(jd) / "log", DETAIL_LOG_BYTES)[-DETAIL_LOG_LINES - 2:]:
        s = ln.strip()
        if s.startswith("=== ") and (" start: " in s or s.startswith("=== auth:")):
            continue
        out.append(_redact_line(ln))
    return out[-DETAIL_LOG_LINES:]


def feed_for_job(attach_dir: Path | None, job: str) -> dict | None:
    """The progress feed whose ``"job"`` names this job (newest ``updated``
    wins), stages redacted. Same file rules as feed_lines."""
    if attach_dir is None:
        return None
    best: tuple[float, dict, str] | None = None
    try:
        it = os.scandir(attach_dir)
    except OSError:
        return None
    with it:
        n = 0
        for de in it:
            if not de.name.endswith(".json"):
                continue
            n += 1
            if n > FEED_MAX_FILES:
                break
            try:
                if not de.is_file(follow_symlinks=False) or \
                        de.stat(follow_symlinks=False).st_size > FEED_MAX_BYTES:
                    continue
                with safe_files.open_read(de.path) as fh:
                    feed = json.loads(fh.read(FEED_MAX_BYTES).decode("utf-8", "replace"))
            except (OSError, ValueError):
                continue
            if not isinstance(feed, dict) or feed.get("job") != job:
                continue
            try:
                upd = float(feed.get("updated") or 0)
            except (TypeError, ValueError):
                upd = 0.0
            if best is None or upd > best[0]:
                best = (upd, feed, de.name)
    if best is None:
        return None
    upd, feed, name = best
    stages = []
    for st in (feed.get("stages") or [])[:40]:
        if not isinstance(st, dict):
            continue
        row = {"label": _clip(str(st.get("label") or st.get("key") or "")),
               "state": str(st.get("state") or "")[:20] or None,
               "note": _clip(str(st["note"])) if st.get("note") else None}
        for k in ("done", "total"):
            if isinstance(st.get(k), (int, float)):
                row[k] = st[k]
        stages.append(row)
    watch = [w for w in (feed.get("watch") or []) if isinstance(w, str)][:16]
    return {"headline": _clip(str(feed.get("headline") or "")) or None,
            "stages": stages, "done": bool(feed.get("done")),
            "updated": int(upd) if upd else None, "_watch": watch}


def _result_report(ws: Path, brief_text: str, log_lines: list[str],
                   started: float | None) -> dict | None:
    """A result report this job wrote, tied to it by name: the job's own log
    tail names it, else its brief names it next to a write cue ("write
    RESULT_X.md", "Result -> RESULT_X.md"); and the file was written after
    the job started. Rendered as markdown, redacted."""
    cands: list[str] = []
    for ln in reversed(log_lines[-60:]):
        cands += _RESULT_NAME.findall(ln)
    for ln in (brief_text or "").splitlines():
        m = _WRITE_CUE.search(ln)
        if m:
            cands += _RESULT_NAME.findall(ln[m.start():])
    for name in cands:
        name = os.path.basename(name)
        p = _safe_file(ws, name, RESULT_MAX_BYTES)
        if p is None:
            continue
        if started and (_mtime(p) or 0) < float(started) - 5:
            continue  # older than the job: not its report
        text = _read_text(p, RESULT_MAX_BYTES)
        return {"name": p.name,
                "markdown": "\n".join(_redact_line(x) if x.strip() else "" for x in text.splitlines())}
    return None


def _named_files(ws: Path, texts: list[str], watch: list[str]) -> list[dict]:
    """Files in the task's attachments dir that the job itself names (brief,
    log or its feed's "watch"). Never a path outside attachments/."""
    attach = ws / "attachments"
    names: list[str] = []
    for t in texts:
        names += _ATTACH_NAME.findall(t or "")
    for w in watch:
        w = w.replace("\\", "/")
        if w.startswith("attachments/") and w.count("/") == 1:
            names.append(w.split("/", 1)[1])
    out, seen = [], set()
    for n in names:
        if n in seen or n.endswith(".json") or n.endswith(".tmp"):
            continue
        seen.add(n)
        p = _safe_file(attach, n, 1 << 40)
        if p is None or p.parent.resolve() != attach.resolve():
            continue
        out.append({"name": n, "image": n.lower().endswith(_IMAGE_EXT),
                    "mtime": int(_mtime(p) or 0)})
        if len(out) >= FILES_MAX:
            break
    return out


def job_detail(task_number: int, item: dict, owner_dir: Path, jd: Path,
               meta: dict, workspace: Path | None, *, now: float) -> dict:
    try:
        lv = _jl.liveness(owner_dir, jd.name, now=now)
    except _jl.LivenessRefused:
        lv = {}
    launch = launch_brief(meta, owner_dir, workspace)
    log = log_tail(jd)
    ws = Path(workspace) if workspace is not None else None
    feed = feed_for_job(ws / "attachments", jd.name) if ws is not None else None
    started = item.get("started_at")
    status = item.get("status")
    ship = ship_outcome(jd, meta, status, lv.get("exit"))
    if ship:
        ship.pop("check_exit", None)
    result = _result_report(ws, launch["_brief_text"], log, started) if ws is not None else None
    files = _named_files(ws, [launch["_brief_text"], launch["_script_text"], *log],
                         (feed or {}).get("_watch") or []) if ws is not None else []
    from urllib.parse import quote
    for f in files:
        f["url"] = f"/api/tasks/{int(task_number)}/attachments/{quote(f['name'])}"
    if feed is not None:
        feed.pop("_watch", None)
    end = item.get("finished_at") or (now if status in LIVE else item.get("last_activity_at"))
    claude_print = _is_claude_print(meta, launch["_script_text"])
    real_log = [x for x in log if not _EXIT_MARKER.match(x.strip())]
    actv = job_activity(owner_dir, jd, meta, lv, status, now=now,
                        feed=feed_index(ws / "attachments").get(jd.name) if ws is not None else None)
    stream = stream_entries(actv["activity"])
    if actv["has_sessions"]:
        stream_kind = "transcript"
    elif _is_claude_job(meta, launch["_script_text"]):
        stream_kind = "none"   # Claude ran untagged: nothing recorded to stream
    else:
        stream_kind = "log"    # a bash-only job: its log tail IS the stream
    if lv:
        lv = dict(lv)
        # The alive line reads the same activity the heartbeat draws.
        if item.get("last_activity_at") is not None:
            lv["last_activity_secs"] = max(0, int(now - item["last_activity_at"]))
        if lv.get("state") in ("hung", "running") and item.get("status") in ("running", "possibly_hung"):
            lv["state"] = "running" if item["status"] == "running" else "hung"
    return {
        "item": item,
        "duration_secs": int(end - started) if started and end and end >= started else None,
        "exit": lv.get("exit"),
        "command": launch["command"],
        "script": launch["script"],
        "brief": launch["brief"],
        "progress": feed,
        "liveness": {k: lv.get(k) for k in ("state", "alive", "exit", "done",
                                            "running_secs", "last_activity_secs")} if lv else None,
        "log": log,
        "log_empty_hint": bool(claude_print and not real_log and status in LIVE),
        "result": result,
        "files": files,
        "ship": ship,
        "pane": None,
        "model": item.get("model"),
        "stream": stream,
        "stream_kind": stream_kind,
    }


def pane_detail(item: dict, run: dict | None) -> dict:
    """A background Pane Pilot run: goal, device, site. No recording id is
    recorded on these runs, so no player link is offered."""
    res = (run or {}).get("result") or {}
    return {
        "item": item,
        "duration_secs": (int(item["finished_at"] - item["started_at"])
                          if item.get("finished_at") and item.get("started_at") else None),
        "exit": None, "command": None, "script": None, "brief": None,
        "progress": None, "liveness": None, "log": [], "log_empty_hint": False,
        "result": None, "files": [], "ship": None,
        "model": None, "stream": [], "stream_kind": None,
        "pane": {"goal": _clip(str((run or {}).get("goal") or "")) or None,
                 "device": item.get("device"), "site": item.get("tab"),
                 "summary": _clip(res.get("summary") or res.get("needs_human") or res.get("error"))},
    }


def detail(task: dict, worker_id: str, *, ages: list | None, inflight: dict | None,
           workspace: Path | None, extra_roots: Iterable[Path] = (),
           pilot_runs: Iterable[dict] = (), now: float | None = None) -> dict | None:
    """One worker's detail, or None. THE ID GUARD: the id must be one the
    task's own list (``collect``) returns right now, compared exactly; the
    job dir is then the one ``find_job`` scopes to this task. A name from
    another task, a path, or a made-up id resolves to nothing."""
    now = time.time() if now is None else now
    runs = list(pilot_runs)
    items = collect(task, ages=ages, inflight=inflight, workspace=workspace,
                    extra_roots=extra_roots, pilot_runs=runs, now=now)
    item = next((i for i in items if i.get("id") == worker_id), None)
    if item is None:
        return None
    if item["kind"] == "job":
        found = find_job(int(task["task_number"]), worker_id.split(":", 1)[1],
                         workspace, extra_roots, now=now)
        if not found:
            return None
        return job_detail(int(task["task_number"]), item, *found, workspace, now=now)
    if item["kind"] == "pane":
        run = next((r for r in runs if isinstance(r, dict)
                    and f"pane:{r.get('id')}" == worker_id), None)
        return pane_detail(item, run)
    started = item.get("started_at")
    ta = turn_activity(task, float(started) if started else None, live=True, now=now)
    return {"item": item, "duration_secs": (int(now - started) if started else None),
            "exit": None, "command": None, "script": None, "brief": None,
            "progress": None, "liveness": None, "log": [], "log_empty_hint": False,
            "result": None, "files": [], "ship": None, "pane": None,
            "model": item.get("model"), "stream": stream_entries(ta["activity"]),
            "stream_kind": "transcript" if ta["activity"] is not None else "none"}
