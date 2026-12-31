"""What a detached job's own Claude sessions cost, from the CLI's own records.

A detached job's ``claude -p`` prints plain text, so
the runner never saw a ``result`` event and booked every such job as ONE
unpriced ("unknown") ledger row: no job log carried a
price. The per-task total missed that work, and a worker tile could show
nothing honest.

The fix rides on the job's ``claude`` shim (``tools/detach.py cmd_shim``),
which every bare ``claude`` the job starts already goes through:

1. The shim tags the session: ``--session-id <uuid4>`` when the args carry no
   session flag of their own, and appends one JSON line per launch to
   ``<jobdir>/claude_sessions.jsonl`` (``tag_args`` / ``record``).
2. When the job ends, ``price_job`` reads those sessions' transcripts
   (``<config dir>/projects/*/<id>.jsonl`` plus ``<id>/subagents/*.jsonl``),
   takes each assistant message ONCE (by ``message.id``, last record wins:
   a streamed message repeats its usage per content block) and prices its
   ``usage`` per model with ``neo.core.model_prices``. A model with no rate
   is UNPRICED, never guessed; so is a fast-mode call (its rate is not on
   the card).

What it never does: read message text, print anything from a transcript,
look at a credential, or guess a session from a time window or a shared cwd
(several jobs on one task overlap in both).

What the figure is: the Claude calls made through THIS job's ``claude``.
A Claude started by absolute path, through the Agent SDK's bundled CLI, or
with ``--continue`` / ``--fork-session`` / ``--no-session-persistence`` (no
knowable id) is not in it -- ``untracked`` counts those launches the shim
saw, and the figure is then a lower bound. On a seat-metered run it is the
API-rate equivalent, not money billed.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

from neo.core import model_prices

SESSIONS_FILE = "claude_sessions.jsonl"
COST_FILE = "cost.json"

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# CLI subcommands: never a model session, never tagged.
_SUBCOMMANDS = {"mcp", "config", "update", "upgrade", "install", "doctor", "setup-token",
                "plugin", "plugins", "migrate-installer", "auth", "agents", "login", "logout"}
_UNTRACKABLE = {"--continue", "-c", "--fork-session", "--no-session-persistence"}
# A 1-hour cache write bills at 2x input (5-minute writes: 1.25x, model_prices).
_CACHE_1H_FACTOR = 2.0
_MAX_TRANSCRIPT_BYTES = 512 * 1024 * 1024


def _flag(tok: str) -> str:
    return tok.split("=", 1)[0]


def _short_cluster(tok: str) -> str | None:
    """The letters of a short-flag cluster (``-pc`` -> ``pc``), else None."""
    if tok.startswith("-") and not tok.startswith("--") and re.fullmatch(r"-[A-Za-z]+", tok):
        return tok[1:]
    return None


def tag_args(args: list[str]) -> tuple[list[str], dict | None]:
    """``(args to exec, the record to write)`` for one ``claude`` launch.

    Adds ``--session-id`` ONLY to a print-mode model run whose args carry no
    session flag at all. Any token that so much as LOOKS like a session flag
    (even as a value) means: never add a second one. Returns ``(args, None)``
    when the launch is not a model session (a subcommand, ``--version``)."""
    args = [str(a) for a in args]
    head = args[: args.index("--")] if "--" in args else args
    if not head and not args:
        return args, None
    if head and not head[0].startswith("-") and head[0] in _SUBCOMMANDS:
        return args, None
    flags = {_flag(a) for a in head if a.startswith("--")}
    clusters = "".join(c for c in (_short_cluster(a) for a in head) if c)
    printing = "--print" in flags or "p" in clusters
    if not printing or "--version" in flags or "-v" in head or "--help" in flags or "-h" in head:
        return args, None
    now = time.time()
    if (flags & _UNTRACKABLE) or "c" in clusters:
        return args, {"id": None, "mode": "untracked", "since": now}
    for i, a in enumerate(head):
        f = _flag(a)
        if f in ("--session-id", "--resume") or a == "-r" or (_short_cluster(a) or "").endswith("r"):
            val = a.split("=", 1)[1] if "=" in a else (head[i + 1] if i + 1 < len(head) else "")
            if _UUID.match(val or ""):
                # A resume appends to an existing transcript: price only what
                # this launch added. A given --session-id is a fresh session.
                return args, {"id": val, "mode": "resumed" if f != "--session-id" else "given",
                              "since": now}
            return args, {"id": None, "mode": "untracked", "since": now}
    if "r" in clusters:
        return args, {"id": None, "mode": "untracked", "since": now}
    sid = str(uuid.uuid4())
    return ["--session-id", sid, *args], {"id": sid, "mode": "tagged", "since": now}


def config_dir(env: dict) -> str:
    """Where the CLI writes transcripts: CLAUDE_CONFIG_DIR if non-empty,
    else ``$HOME/.claude``."""
    cfg = (env.get("CLAUDE_CONFIG_DIR") or "").strip()
    if cfg:
        return cfg
    return os.path.join(env.get("HOME") or os.path.expanduser("~"), ".claude")


def record(job_dir: str | Path, rec: dict, env: dict) -> None:
    """Append one launch to the job's session list. Raises on failure (the
    shim then launches the ORIGINAL args, untagged)."""
    line = dict(rec, config_dir=config_dir(env))
    p = Path(job_dir) / SESSIONS_FILE
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(line) + "\n").encode())
    finally:
        os.close(fd)


def _lines(job_dir: str | Path) -> list[dict]:
    out = []
    try:
        with open(Path(job_dir) / SESSIONS_FILE, encoding="utf-8", errors="replace") as f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    out.append(r)
    except FileNotFoundError:
        return []
    return out


def read_sessions(job_dir: str | Path) -> list[dict]:
    """Every launch the shim recorded (``settled`` marker lines excluded)."""
    return [r for r in _lines(job_dir) if SETTLED_KEY not in r]


# ---------------------------------------------- settled by the shim itself
#
# A claude call that hits a credential limit is
# resumed by the shim on another meter. The shim then ledgers EACH attempt
# of that call itself (seat row, org row) -- it is the only one that knows
# which meter ran which part -- and appends ``{"settled": <ref>}`` for each
# launch record it booked. The runner's end-of-job settle prices only the
# records NOT so marked, so no attempt is ledgered twice.
SETTLED_KEY = "settled"


def mark_settled(job_dir: str | Path, ref: str) -> None:
    """Append a marker: launch ``ref`` is on the ledger already."""
    p = Path(job_dir) / SESSIONS_FILE
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps({SETTLED_KEY: str(ref)}) + "\n").encode())
    finally:
        os.close(fd)


def read_settled(job_dir: str | Path) -> set[str]:
    return {str(r[SETTLED_KEY]) for r in _lines(job_dir)
            if SETTLED_KEY in r and r[SETTLED_KEY]}


def session_message_ids(config_dir: str, sid: str, cwd: str | None = None) -> set[str]:
    """The assistant message ids session ``sid`` holds right now (ids only)."""
    into: dict = {}
    for p in _transcripts(config_dir, sid, cwd):
        _messages(p, None, into)
    return set(into)


def session_bytes(config_dir: str, sid: str, cwd: str | None = None) -> int:
    """Total size of session ``sid``'s transcripts (0 when there are none):
    grew during an attempt = that attempt reached the model."""
    total = 0
    for p in _transcripts(config_dir, sid, cwd):
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return total


# (config dir, session id) -> the project dir holding that session's main
# transcript. A transcript never moves once written, so a hit is reused for
# the life of the process (re-checked: a vanished file drops the entry).
_PROJECT_MEMO: dict[tuple[str, str], Path] = {}
_PROJECT_MEMO_MAX = 4096


def project_dir_name(cwd: str) -> str:
    """The CLI's project folder name for a working directory: every
    character outside [A-Za-z0-9] becomes '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def _in_project(proj: Path, sid: str) -> list[Path]:
    found: list[Path] = []
    main = proj / f"{sid}.jsonl"
    if main.is_file():
        found.append(main)
    sub = proj / sid / "subagents"
    if sub.is_dir():
        found.extend(sorted(p for p in sub.glob("*.jsonl") if p.is_file()))
    return found


def _transcripts(cfg: str, sid: str, cwd: str | None = None) -> list[Path]:
    """Every transcript file of session ``sid`` under ``cfg``/projects.

    Fast path (a cold /workers poll spent 8 of 9 s here, scanning
    ~2700 project dirs per session): the memoised project dir, else the dir
    the CLI derives from the launch ``cwd``. Either is used only when it
    holds the session's MAIN transcript; otherwise the full scan runs, so
    the result is the same as the scan's whenever a session lives in one
    project dir (the CLI writes it under the cwd it ran in)."""
    projects = Path(cfg) / "projects"
    key = (cfg, sid)
    cands: list[Path] = []
    memo = _PROJECT_MEMO.get(key)
    if memo is not None:
        cands.append(memo)
    if cwd:
        guess = projects / project_dir_name(str(cwd))
        if guess not in cands:
            cands.append(guess)
    for proj in cands:
        try:
            if (proj / f"{sid}.jsonl").is_file():
                return _in_project(proj, sid)
        except OSError:
            pass
    _PROJECT_MEMO.pop(key, None)
    found: list[Path] = []
    homes: list[Path] = []
    try:
        for proj in projects.iterdir():
            hit = _in_project(proj, sid)
            if hit and hit[0] == proj / f"{sid}.jsonl":
                homes.append(proj)
            found.extend(hit)
    except OSError:
        return []
    if len(homes) == 1 and found and all(f.is_relative_to(homes[0]) for f in found):
        if len(_PROJECT_MEMO) >= _PROJECT_MEMO_MAX:
            _PROJECT_MEMO.pop(next(iter(_PROJECT_MEMO)), None)
        _PROJECT_MEMO[key] = homes[0]
    return found


def _ts(raw) -> float | None:
    if not isinstance(raw, str):
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _messages(path: Path, since: float | None, into: dict) -> None:
    """Every assistant message's (model, usage, speed) in ``path``, keyed by
    message id -- the last record of a message wins. Reads usage fields
    only."""
    if path.stat().st_size > _MAX_TRANSCRIPT_BYTES:
        raise ValueError("transcript too large to price")
    with open(path, "rb") as f:
        for raw in f:
            if b'"assistant"' not in raw or b'"usage"' not in raw:
                continue
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(e, dict) or e.get("type") != "assistant":
                continue
            m = e.get("message")
            if not isinstance(m, dict) or not isinstance(m.get("usage"), dict):
                continue
            if since is not None:
                t = _ts(e.get("timestamp"))
                if t is None or t < since - 1:
                    continue
            mid = m.get("id") or e.get("requestId") or e.get("uuid")
            if not mid:
                continue
            into[str(mid)] = (str(m.get("model") or ""), m["usage"])


def _int(v) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def price_usage(model: str, usage: dict) -> float | None:
    """Dollars for one message, or None when it cannot be priced honestly."""
    if usage.get("speed") not in (None, "", "standard"):
        return None   # fast mode bills above the card's rate: unpriced, not guessed
    cw = _int(usage.get("cache_creation_input_tokens"))
    # The whole prompt (incl. 1-hour writes) picks a long-context tier.
    prompt = _int(usage.get("input_tokens")) + _int(usage.get("cache_read_input_tokens")) + cw
    rate = model_prices.rate_for(model, prompt)
    if rate is None:
        return None
    inp, _out, _cache = rate
    split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    one_h = min(_int(split.get("ephemeral_1h_input_tokens")), cw)
    base = model_prices.usd_for(model, _int(usage.get("input_tokens")),
                                _int(usage.get("output_tokens")),
                                _int(usage.get("cache_read_input_tokens")), cw - one_h,
                                prompt_tokens=prompt)
    if base is None:
        return None
    return base + one_h * inp * _CACHE_1H_FACTOR / 1_000_000.0


def price_job(job_dir: str | Path, *, unsettled_only: bool = False) -> dict | None:
    """The job's Claude cost from its recorded sessions, or None when the
    shim recorded no Claude launch (a non-Claude job). Never raises for a
    missing transcript: that session is counted as ``untracked``.

    ``unsettled_only`` (the runner's LEDGER figure) skips every launch the
    shim already ledgered itself; ``settled_by_shim`` counts them. Without
    it (cost.json, the worker tile) the figure is the whole job."""
    sessions = read_sessions(job_dir)
    if not sessions:
        return None
    settled = 0
    if unsettled_only:
        done = read_settled(job_dir)
        keep = [s for s in sessions if not (s.get("ref") and str(s["ref"]) in done)]
        settled = len(sessions) - len(keep)
        sessions = keep
    out = price_sessions(sessions)
    out["settled_by_shim"] = settled
    return out


def price_sessions(sessions: list[dict], *, exclude: set | None = None) -> dict:
    """``price_job`` for an explicit list of launch records. ``exclude``:
    assistant message ids already booked elsewhere (an earlier attempt of
    the same resumed session), never priced again."""
    msgs: dict = {}
    seen: set = set()
    tracked = untracked = 0
    for s in sessions:
        sid = s.get("id")
        if not (isinstance(sid, str) and _UUID.match(sid)):
            untracked += 1
            continue
        since = s.get("since") if s.get("mode") == "resumed" else None
        key = (sid, since)
        if key in seen:
            continue
        seen.add(key)
        files = _transcripts(str(s.get("config_dir") or ""), sid)
        if not files:
            untracked += 1
            continue
        tracked += 1
        for p in files:
            _messages(p, since if isinstance(since, (int, float)) else None, msgs)
    for mid in exclude or ():
        msgs.pop(mid, None)
    per_model: dict = {}
    unpriced: set = set()
    for model, u in msgs.values():
        usd = price_usage(model, u)
        acc = per_model.setdefault(model or "unknown", {
            "inputTokens": 0, "outputTokens": 0, "cacheReadInputTokens": 0,
            "cacheCreationInputTokens": 0, "costUSD": 0.0, "_unpriced": False})
        acc["inputTokens"] += _int(u.get("input_tokens"))
        acc["outputTokens"] += _int(u.get("output_tokens"))
        acc["cacheReadInputTokens"] += _int(u.get("cache_read_input_tokens"))
        acc["cacheCreationInputTokens"] += _int(u.get("cache_creation_input_tokens"))
        if usd is None:
            acc["_unpriced"] = True
            unpriced.add(model or "unknown")
        else:
            acc["costUSD"] += usd
    model_usage = {}
    for m, acc in per_model.items():
        entry = {k: v for k, v in acc.items() if not k.startswith("_")}
        if acc["_unpriced"]:
            entry.pop("costUSD")   # an unknown rate is NULL on the ledger, never $0
        else:
            entry["costUSD"] = round(entry["costUSD"], 8)
        model_usage[m] = entry
    usd = round(sum(e.get("costUSD", 0.0) for e in model_usage.values()), 6)
    return {
        "usd": usd if tracked else None,
        "complete": bool(tracked) and not untracked and not unpriced,
        "unpriced_models": sorted(unpriced),
        "sessions": tracked,
        "untracked": untracked,
        "messages": len(msgs),
        "model_usage": model_usage,
        "via": "shim",
    }


def ledger_result(base: dict, cost: dict) -> dict:
    """``base`` (the runner's result dict) with the job's own per-model usage
    in place of its result-event figures. A launch the shim could not tag
    adds one unpriced ``unknown`` entry, so the ledger still shows a gap."""
    out = dict(base)
    mu = {m: dict(e) for m, e in cost["model_usage"].items()}
    if cost.get("untracked"):
        mu.setdefault("unknown", {"inputTokens": 0, "outputTokens": 0,
                                  "cacheReadInputTokens": 0})
    out["modelUsage"] = mu
    out.pop("model_usage", None)
    out["total_cost_usd"] = float(cost.get("usd") or 0.0)
    out["cost_known"] = bool(cost.get("complete"))
    out["cost_via"] = "shim"
    return out


def write_cost(job_dir: str | Path, cost: dict, *, meter: str | None) -> Path:
    """``<jobdir>/cost.json`` -- what the worker tile reads. Atomic."""
    data = {k: cost.get(k) for k in ("usd", "complete", "unpriced_models", "sessions",
                                      "untracked", "messages", "via")}
    data["models"] = sorted(cost.get("model_usage") or {})
    data["meter"] = meter
    data["computed_at"] = int(time.time())
    p = Path(job_dir) / COST_FILE
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, p)
    return p


def read_cost(job_dir: str | Path) -> dict | None:
    """``cost.json`` if it is there and sane, else None (old jobs)."""
    try:
        data = json.loads((Path(job_dir) / COST_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("usd"), (int, float)):
        return None
    if data["usd"] < 0:
        return None
    return data
