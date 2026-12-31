"""Writer-lock telemetry for SQLite: WHO holds state.db's write lock, how long.

Why this exists ("Neo is answering slowly" all day): SQLite has
ONE writer lock per database. Every service (web, sessions, triage, email,
Slack) writes state.db, and with ``busy_timeout=15000`` a writer that waits
for the lock waits silently: no error, no log line, just a request that took
15s. The question "who holds the lock, for how long" was unanswerable, and it
is the question that decides whether state.db gets split or busy_timeout
changes.

How: :class:`TimedConnection` is a ``sqlite3.Connection`` SUBCLASS passed as
``factory=`` to ``sqlite3.connect``, so callers get a real Connection
(isinstance, row_factory, context manager all unchanged). It tracks one thing
per connection: the moment the write lock was taken (the first write statement
of a transaction, or ``BEGIN IMMEDIATE/EXCLUSIVE``) and the moment it was let
go (COMMIT / ROLLBACK / close). When either

* ``hold_ms``: lock taken -> released, or
* ``wait_ms``: duration of the statement that took the lock (busy-wait for the
  lock plus that one statement's own work: an upper bound on the wait)

reaches ``NEO_DB_LOCK_LOG_MS`` (default 250; ``0`` disables and connections
become plain ``sqlite3.Connection``), it logs ONE line on logger
``neo.db_lock`` and appends the same event to a size-capped JSONL
(``NEO_DB_LOCK_LOG_PATH``, default ``<runtime data>/db_lock.jsonl``, rotated to
``.1`` at ``NEO_DB_LOCK_LOG_MAX_BYTES``, default 5MB).

The event never carries values, parameters or row data: the statement is
reduced to its verb and table (``INSERT tasks``).

Fail OPEN: every bookkeeping step is wrapped; a telemetry error is logged
once per process and then ignored. The SQL call itself is always made exactly
as the caller made it, and its result / exception pass through untouched.

Summary::

    python3 -m neo.core.db_telemetry --summary [--since 24h] [--path FILE]
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time

log = logging.getLogger("neo.db_lock")

_perf = time.perf_counter
_HERE = os.path.abspath(__file__)
# Frames in these files are plumbing, not "the caller".
_SKIP_SITE = {_HERE}
_STORAGE = os.path.join(os.path.dirname(_HERE), "storage.py")
_SQLITE_PKG = os.path.dirname(sqlite3.__file__)


def _env(name: str, default: str) -> str:
    from neo.core.config import setting  # stdlib-only module
    return setting(name, default)


def _read_threshold() -> float:
    try:
        return max(0.0, float(_env("DB_LOCK_LOG_MS", "250"))) / 1000.0
    except ValueError:
        return 0.25


# Seconds. Read once: a process's environment does not change under it.
# Tests set this directly.
THRESHOLD_S = _read_threshold()
MAX_BYTES = 5 * 1024 * 1024
try:
    MAX_BYTES = int(_env("DB_LOCK_LOG_MAX_BYTES", str(MAX_BYTES)))
except ValueError:
    pass
# Journal lines per process per minute; the JSONL is not rate-limited.
LOG_LINES_PER_MIN = 60


# --------------------------------------------------------------------------
# statement classification
# --------------------------------------------------------------------------
_WRITE_VERBS = frozenset({
    "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP",
    "UPSERT", "REINDEX", "VACUUM",
})
_COMMENT = re.compile(r"\s*(?:--[^\n]*\n|/\*.*?\*/)", re.S)
_TABLE = re.compile(
    r"^\s*(?:"
    r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+|REPLACE\s+INTO\s+|"
    r"UPDATE\s+(?:OR\s+\w+\s+)?|DELETE\s+FROM\s+|"
    r"(?:CREATE|DROP)\s+(?:UNIQUE\s+)?(?:TEMP\w*\s+)?(?:VIRTUAL\s+)?"
    r"(?:TABLE|INDEX|VIEW|TRIGGER)\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?|"
    r"ALTER\s+TABLE\s+)"
    r"[\"`\[]?([A-Za-z_][\w.]*)",
    re.I,
)


def _verb_and_rest(sql) -> tuple[str, str]:
    if not isinstance(sql, str):
        return "", ""
    s = sql[:400]
    s = s.lstrip()
    while s.startswith("--") or s.startswith("/*"):
        m = _COMMENT.match(s)
        if not m:
            return "", ""
        s = s[m.end():].lstrip()
    head = s[:12].split(None, 1)
    return (head[0].upper().rstrip(";") if head else ""), s


def _takes_lock(sql) -> bool:
    """True when ``sql`` needs the write lock (or is BEGIN IMMEDIATE/EXCLUSIVE)."""
    verb, rest = _verb_and_rest(sql)
    if verb in _WRITE_VERBS:
        return True
    if verb == "BEGIN":
        r = rest[5:30].upper()
        return "IMMEDIATE" in r or "EXCLUSIVE" in r
    if verb == "WITH":
        u = rest.upper()
        return any(w in u for w in (" INSERT ", " UPDATE ", " DELETE ", " REPLACE "))
    return False


def describe(sql) -> str:
    """``INSERT INTO tasks (a,b) VALUES (?,?)`` -> ``INSERT tasks``. Never values."""
    try:
        verb, rest = _verb_and_rest(sql)
        if not verb:
            return "?"
        if verb == "BEGIN":
            r = rest.split()
            return " ".join(w.upper() for w in r[:2])[:30]
        m = _TABLE.match(rest)
        return f"{verb} {m.group(1)}" if m else verb
    except Exception:  # noqa: BLE001
        return "?"


# --------------------------------------------------------------------------
# process identity + caller
# --------------------------------------------------------------------------
_UNIT: str | None = None


def unit_name() -> str:
    """systemd unit (from /proc/self/cgroup when INVOCATION_ID is set), else argv0."""
    global _UNIT
    if _UNIT is not None:
        return _UNIT
    name = ""
    try:
        if os.environ.get("INVOCATION_ID"):
            with open("/proc/self/cgroup", encoding="utf-8") as fh:
                for line in fh:
                    for part in reversed(line.strip().split("/")):
                        if part.endswith((".service", ".scope")):
                            name = part
                            break
                    if name:
                        break
    except OSError:
        pass
    _UNIT = (name or proc_name())[:80]
    return _UNIT


_PROC: str | None = None


def proc_name() -> str:
    """What this process runs: ``python -m neo.web`` -> ``neo.web``, else argv0.
    Separates a turn subprocess from the worker in the same systemd cgroup."""
    global _PROC
    if _PROC is None:
        try:
            oa = list(getattr(sys, "orig_argv", None) or sys.argv or [])
            if "-m" in oa[:-1]:
                name = oa[oa.index("-m") + 1]
            else:
                name = os.path.basename((sys.argv or [""])[0] or "") or "python"
        except Exception:  # noqa: BLE001
            name = "?"
        _PROC = name[:80]
    return _PROC


def _caller(depth: int = 1):
    """(site, caller) frames as (file, line, func): ``site`` = innermost frame
    outside this module; ``caller`` = innermost outside this module, storage.py
    and the sqlite3 package. Stored raw; formatted only if an event is emitted."""
    site = caller = None
    f = sys._getframe(depth)
    n = 0
    while f is not None and n < 40:
        fn = f.f_code.co_filename
        if fn not in _SKIP_SITE and not fn.startswith(_SQLITE_PKG):
            if site is None:
                site = (fn, f.f_lineno, f.f_code.co_name)
            if fn != _STORAGE:
                caller = (fn, f.f_lineno, f.f_code.co_name)
                break
        f = f.f_back
        n += 1
    return site, caller or site


def _fmt(fr) -> str:
    if not fr:
        return "?"
    fn, line, func = fr
    parts = fn.replace("\\", "/").split("/")
    # repo-relative-ish: last 3 path components is enough to find it
    short = "/".join(parts[-3:]) if len(parts) > 3 else fn
    return f"{short}:{line}:{func}"


# --------------------------------------------------------------------------
# emit
# --------------------------------------------------------------------------
_warned = False
_emit_lock = threading.Lock()
_rate = [0.0, 0]  # window start, lines in window


def _fail_once(where: str) -> None:
    global _warned
    if not _warned:
        _warned = True
        try:
            log.warning("db_lock telemetry disabled a step (%s): %s",
                        where, sys.exc_info()[1], exc_info=False)
        except Exception:  # noqa: BLE001
            pass


def log_path() -> str:
    p = _env("DB_LOCK_LOG_PATH", "")
    if p:
        return p
    from neo.core.paths import runtime_log
    return runtime_log("db_lock.jsonl")


def _append_jsonl(event: dict) -> None:
    path = log_path()
    line = (json.dumps(event, separators=(",", ":")) + "\n").encode()
    try:
        if os.path.getsize(path) + len(line) > MAX_BYTES:
            try:
                os.replace(path, path + ".1")
            except OSError:
                pass
    except OSError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o660)
    try:
        os.write(fd, line)   # one write(2) on O_APPEND: lines never interleave
    finally:
        os.close(fd)


def _emit(conn: "TimedConnection", hold_s: float, wait_s: float, end: str) -> None:
    try:
        event = {
            "ts": round(time.time(), 3),
            "unit": unit_name(),
            "proc": proc_name(),
            "pid": os.getpid(),
            "db": conn._tl_db,
            "hold_ms": round(hold_s * 1000, 1),
            "wait_ms": round(wait_s * 1000, 1),
            "caller": _fmt(conn._tl_caller),
            "site": _fmt(conn._tl_site),
            "stmt": describe(conn._tl_sql),
            "end": end,
        }
    except Exception:  # noqa: BLE001
        _fail_once("build")
        return
    try:
        with _emit_lock:
            now = time.monotonic()
            if now - _rate[0] >= 60:
                _rate[0], _rate[1] = now, 0
            _rate[1] += 1
            speak = _rate[1] <= LOG_LINES_PER_MIN
        if speak:
            log.warning(
                "db_lock unit=%s proc=%s pid=%s db=%s hold_ms=%.0f wait_ms=%.0f "
                "caller=%s site=%s stmt=%r end=%s",
                event["unit"], event["proc"], event["pid"], event["db"], event["hold_ms"],
                event["wait_ms"], event["caller"], event["site"],
                event["stmt"], end,
            )
    except Exception:  # noqa: BLE001
        _fail_once("log")
    try:
        _append_jsonl(event)
    except Exception:  # noqa: BLE001
        _fail_once("jsonl")


# --------------------------------------------------------------------------
# the connection
# --------------------------------------------------------------------------
def _acquired(conn: "TimedConnection", sql, t0: float) -> None:
    """Called after a statement that ran while no lock was being tracked."""
    try:
        t1 = _perf()
        if conn.in_transaction:
            if not _takes_lock(sql):
                return           # BEGIN DEFERRED / a read inside a txn: no lock yet
            conn._tl_w = t1
            conn._tl_wait = t1 - t0
            conn._tl_sql = sql
            conn._tl_site, conn._tl_caller = _caller()
            return
        # Autocommit statement: took and released the lock inside execute().
        if (t1 - t0) >= THRESHOLD_S and _takes_lock(sql):
            conn._tl_sql = sql
            conn._tl_site, conn._tl_caller = _caller()
            _emit(conn, t1 - t0, t1 - t0, "autocommit")
    except Exception:  # noqa: BLE001
        _fail_once("acquire")


def _released(conn: "TimedConnection", end: str) -> None:
    try:
        w = conn._tl_w
        if w is None or conn.in_transaction:
            return
        conn._tl_w = None
        hold = _perf() - w
        wait = conn._tl_wait
        if hold >= THRESHOLD_S or wait >= THRESHOLD_S:
            _emit(conn, hold, wait, end)
    except Exception:  # noqa: BLE001
        _fail_once("release")


class TimedConnection(sqlite3.Connection):
    """``sqlite3.Connection`` that measures how long it holds the write lock."""

    def __init__(self, database, *args, **kwargs):
        super().__init__(database, *args, **kwargs)
        self._tl_w = None          # perf_counter when the write lock was taken
        self._tl_wait = 0.0
        self._tl_sql = None
        self._tl_site = self._tl_caller = None
        try:
            db = os.fspath(database)
            if isinstance(db, bytes):
                db = db.decode(errors="replace")
            self._tl_db = os.path.basename(db.split("?", 1)[0]) or ":memory:"
        except Exception:  # noqa: BLE001
            self._tl_db = "?"

    # Statement entry points. While the lock is held only the release is
    # checked; otherwise the statement is timed to see whether it took it.
    def execute(self, sql, *args, **kwargs):
        if self._tl_w is not None:
            try:
                return super().execute(sql, *args, **kwargs)
            finally:
                if not self.in_transaction:
                    _released(self, "stmt")
        t0 = _perf()
        try:
            return super().execute(sql, *args, **kwargs)
        finally:
            _acquired(self, sql, t0)

    def executemany(self, sql, *args, **kwargs):
        if self._tl_w is not None:
            try:
                return super().executemany(sql, *args, **kwargs)
            finally:
                if not self.in_transaction:
                    _released(self, "stmt")
        t0 = _perf()
        try:
            return super().executemany(sql, *args, **kwargs)
        finally:
            _acquired(self, sql, t0)

    def executescript(self, sql, *args, **kwargs):
        # executescript COMMITs any open transaction first, then runs the
        # script statement by statement; time it as one unit.
        t0 = _perf()
        try:
            return super().executescript(sql, *args, **kwargs)
        finally:
            _released(self, "script")
            _acquired(self, sql, t0)

    def cursor(self, *args, **kwargs):
        if args or kwargs:
            return super().cursor(*args, **kwargs)
        return super().cursor(TimedCursor)

    def commit(self):
        try:
            return super().commit()
        finally:
            _released(self, "commit")

    def rollback(self):
        try:
            return super().rollback()
        finally:
            _released(self, "rollback")

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            _released(self, "rollback" if exc_type else "commit")

    def close(self):
        try:
            return super().close()
        finally:
            try:
                if self._tl_w is not None:
                    # close() with an open transaction rolls it back.
                    self._tl_w, w = None, self._tl_w
                    hold = _perf() - w
                    if hold >= THRESHOLD_S or self._tl_wait >= THRESHOLD_S:
                        _emit(self, hold, self._tl_wait, "close")
            except Exception:  # noqa: BLE001
                _fail_once("close")


class TimedCursor(sqlite3.Cursor):
    """Cursor from ``TimedConnection.cursor()``: same tracking on its connection."""

    def execute(self, sql, *args, **kwargs):
        conn = self.connection
        if conn._tl_w is not None:
            try:
                return super().execute(sql, *args, **kwargs)
            finally:
                if not conn.in_transaction:
                    _released(conn, "stmt")
        t0 = _perf()
        try:
            return super().execute(sql, *args, **kwargs)
        finally:
            _acquired(conn, sql, t0)

    def executemany(self, sql, *args, **kwargs):
        conn = self.connection
        if conn._tl_w is not None:
            try:
                return super().executemany(sql, *args, **kwargs)
            finally:
                if not conn.in_transaction:
                    _released(conn, "stmt")
        t0 = _perf()
        try:
            return super().executemany(sql, *args, **kwargs)
        finally:
            _acquired(conn, sql, t0)

    def executescript(self, sql, *args, **kwargs):
        conn = self.connection
        t0 = _perf()
        try:
            return super().executescript(sql, *args, **kwargs)
        finally:
            _released(conn, "script")
            _acquired(conn, sql, t0)


def connect(database, *args, **kwargs) -> sqlite3.Connection:
    """Drop-in for ``sqlite3.connect`` that times the write lock.

    With the threshold at 0, or when the caller brings its own ``factory``,
    this is exactly ``sqlite3.connect``.
    """
    if THRESHOLD_S > 0 and "factory" not in kwargs and len(args) < 5:
        kwargs["factory"] = TimedConnection
    return sqlite3.connect(database, *args, **kwargs)


def factory() -> type:
    """The ``factory=`` to pass to ``sqlite3.connect`` (plain Connection when off)."""
    return TimedConnection if THRESHOLD_S > 0 else sqlite3.Connection


# --------------------------------------------------------------------------
# summary
# --------------------------------------------------------------------------
_SINCE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$")


def _parse_since(s: str | None) -> float | None:
    if not s:
        return None
    m = _SINCE.match(s)
    if not m:
        raise ValueError(f"--since: want e.g. 30m, 24h, 7d; got {s!r}")
    mult = {"": 3600, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    return float(m.group(1)) * mult


def load_events(path: str | None = None, since_s: float | None = None) -> list[dict]:
    path = path or log_path()
    cutoff = time.time() - since_s if since_s else None
    out: list[dict] = []
    for p in (path + ".1", path):
        try:
            fh = open(p, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if cutoff is not None and float(ev.get("ts") or 0) < cutoff:
                    continue
                out.append(ev)
    return out


def summarize(events: list[dict], top: int = 15) -> dict:
    """Group by (unit, caller, stmt): count, total/max hold, total/max wait."""
    groups: dict[tuple, dict] = {}
    for ev in events:
        k = (ev.get("unit", "?"), ev.get("caller", "?"), ev.get("stmt", "?"))
        g = groups.setdefault(k, {"unit": k[0], "caller": k[1], "stmt": k[2],
                                  "n": 0, "hold_total": 0.0, "hold_max": 0.0,
                                  "wait_total": 0.0, "wait_max": 0.0, "db": set()})
        h = float(ev.get("hold_ms") or 0)
        w = float(ev.get("wait_ms") or 0)
        g["n"] += 1
        g["hold_total"] += h
        g["hold_max"] = max(g["hold_max"], h)
        g["wait_total"] += w
        g["wait_max"] = max(g["wait_max"], w)
        g["db"].add(ev.get("db", "?"))
    rows = list(groups.values())
    for r in rows:
        r["db"] = ",".join(sorted(r["db"]))
    units: dict[str, dict] = {}
    for ev in events:
        u = units.setdefault(ev.get("unit", "?"), {"unit": ev.get("unit", "?"), "n": 0,
                                                    "hold_total": 0.0, "wait_total": 0.0})
        u["n"] += 1
        u["hold_total"] += float(ev.get("hold_ms") or 0)
        u["wait_total"] += float(ev.get("wait_ms") or 0)
    return {
        "events": len(events),
        "holders_by_total": sorted(rows, key=lambda r: -r["hold_total"])[:top],
        "holders_by_max": sorted(rows, key=lambda r: -r["hold_max"])[:top],
        "waiters_by_total": sorted(rows, key=lambda r: -r["wait_total"])[:top],
        "units": sorted(units.values(), key=lambda r: -r["hold_total"]),
    }


def format_summary(s: dict) -> str:
    lines = [f"db_lock events: {s['events']}"]
    if not s["events"]:
        return lines[0]

    def table(title, rows, key_total, key_max):
        lines.append("")
        lines.append(title)
        lines.append(f"  {'n':>5} {'total_ms':>10} {'max_ms':>9}  unit / stmt / caller")
        for r in rows:
            lines.append(f"  {r['n']:>5} {r[key_total]:>10.0f} {r[key_max]:>9.0f}  "
                         f"{r['unit']}  {r['stmt']}  {r['caller']}")

    table("Top holders by total hold:", s["holders_by_total"], "hold_total", "hold_max")
    table("Top holders by max hold:", s["holders_by_max"], "hold_total", "hold_max")
    table("Top waiters by total wait:", s["waiters_by_total"], "wait_total", "wait_max")
    lines.append("")
    lines.append("By unit:")
    for u in s["units"]:
        lines.append(f"  {u['n']:>5}  hold {u['hold_total']:>10.0f}ms  "
                     f"wait {u['wait_total']:>10.0f}ms  {u['unit']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python3 -m neo.core.db_telemetry",
                                 description=__doc__.split("\n\n")[0])
    ap.add_argument("--summary", action="store_true", help="print top holders/waiters")
    ap.add_argument("--since", default=None, help="window, e.g. 30m, 24h, 7d (default: all)")
    ap.add_argument("--path", default=None, help="JSONL (default: NEO_DB_LOCK_LOG_PATH or runtime data)")
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--json", action="store_true", help="machine-readable summary")
    a = ap.parse_args(argv)
    if not a.summary:
        ap.print_help()
        return 2
    try:
        since = _parse_since(a.since)
    except ValueError as e:
        ap.error(str(e))
    s = summarize(load_events(a.path, since), top=a.top)
    print(json.dumps(s, indent=2) if a.json else format_summary(s))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
