"""Keep test runs out of the LIVE databases.

WHY. The suites pin ECHO_PRIMARY_USER to an ``example.com`` fixture mailbox,
and Store's boot seed (VULCAN_MULTI_USER is on in every turn and job env)
writes the primary user into whatever database it opens. A test that reaches
the deployed ``state.db`` would therefore write its fixture user there, even
when the conftest has redirected NEO_STATE_DB to a temp file.

Redirecting the one env var is not enough. Code opens the deployed DB by
hardcoded path on purpose: the detach worker's trusted store, the promotion
engine's REPO, and the main-checkout probes. One stray call from a test, or
one inherited live path, is enough. So this module stops it at the point
where any database is opened, and makes the suite FAIL when that happens:

  * ``arm()`` installs a ``sys.addaudithook`` that refuses every
    ``sqlite3.connect`` to a database file under a protected root, unless it
    is a read-only ``mode=ro`` URI. Each refusal is recorded, so a caller
    that swallows the exception (Store's seed does) still fails the run.
  * ``arm()`` also replaces an inherited NEO_STATE_DB or
    NEO_TEST_STATE_DB that names a live path, and sets NEO_LIVE_DB_GUARD=1.
    Store refuses a protected path while NEO_LIVE_DB_GUARD or
    PYTEST_CURRENT_TEST is set, and child processes inherit both markers.
  * ``session_failed()`` and ``report()`` are what the conftests'
    ``pytest_sessionfinish`` uses to turn any attempt into exit status 1.

Protected roots: NEO_HOME, NEO_DATA, NEO_/ECHO_REPO_DIR, NEO_/ECHO_DATA_DIR, and every spelling
of the deployed tree and its state dir that ``neo.core.paths`` knows (as
configured and as resolved), all read when the guard is armed, plus the real
paths behind them. A selfmod or gate worktree lives elsewhere, so its own
scratch ``state.db`` is not protected.

Stdlib only, so a conftest can arm this before it imports anything else.
The deployed-tree spellings come from the sibling ``paths.py``, loaded by
file path (it is stdlib-only at import time), so the ``neo`` package need not
be importable yet.
"""
from __future__ import annotations

import os
import sys
import tempfile
import traceback
from urllib.parse import parse_qs, unquote, urlsplit



def _deploy_spellings() -> tuple[str, ...]:
    """Every spelling of the deployed tree, from ``neo.core.paths`` (one
    source of truth for the install layout). Loaded by path from the file
    next to this one, because conftests arm the guard before ``neo`` is
    importable; ``repo_spellings()`` and ``data()`` are stdlib-only."""
    mod = sys.modules.get("neo.core.paths")
    if mod is None:
        import importlib.util as _ilu
        here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "paths.py")
        spec = _ilu.spec_from_file_location("_live_db_guard_paths", here)
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
    data = str(mod.data()).rstrip("/")
    return tuple(dict.fromkeys(s for s in (*mod.repo_spellings(), data) if s))


DEPLOY_SPELLINGS = _deploy_spellings()
STATE_ENV = ("NEO_STATE_DB", "NEO_TEST_STATE_DB")
MARKER = "NEO_LIVE_DB_GUARD"
ROOTS_ENV = "NEO_LIVE_DB_GUARD_ROOTS"
_DB_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".db-journal")

# Attempts recorded in THIS process: dicts of path, stack and test.
ATTEMPTS: list[dict] = []
_ARMED = {"on": False, "roots": ()}


class LiveDatabaseRefused(PermissionError):
    """A test tried to open a live (deployed) database."""


def _real(p: str) -> str:
    try:
        return os.path.realpath(os.path.expanduser(p))
    except Exception:  # noqa: BLE001
        return os.path.abspath(p)


def protected_roots(environ=None) -> tuple[str, ...]:
    env = os.environ if environ is None else environ
    raw = [env.get(k, "") for k in ("NEO_HOME", "NEO_DATA", "NEO_REPO_DIR", "ECHO_REPO_DIR",
                                    "NEO_DATA_DIR", "ECHO_DATA_DIR")]
    raw += list(DEPLOY_SPELLINGS)
    out: list[str] = []
    for r in raw:
        r = (r or "").strip()
        if not r:
            continue
        for p in (os.path.abspath(r), _real(r)):
            if p not in out and p != "/":
                out.append(p)
    return tuple(out)


def _split_uri(database) -> tuple[str, bool]:
    """(filesystem path, read_only) for a sqlite3.connect target."""
    s = os.fsdecode(database) if isinstance(database, (bytes, os.PathLike)) else str(database)
    if s.startswith("file:"):
        u = urlsplit(s)
        mode = (parse_qs(u.query).get("mode") or [""])[0]
        return unquote(u.path), mode == "ro"
    return s, False


def is_protected(path, roots=None) -> bool:
    """True when ``path`` is a database file under a protected root."""
    s, _ro = _split_uri(path)
    if not s or s == ":memory:" or s.startswith(":"):
        return False
    if not s.lower().endswith(_DB_SUFFIXES):
        return False
    if roots is None:
        roots = effective_roots()
    for cand in {os.path.abspath(s), _real(s)}:
        for r in roots:
            if cand == r or cand.startswith(r.rstrip("/") + "/"):
                return True
    return False


def effective_roots() -> tuple[str, ...]:
    """The roots that count as live right now. A test process uses the ones
    fixed at arm time, and its children inherit them through ROOTS_ENV, so a
    test that points NEO_DATA_DIR at its own tmp_path does not make tmp_path
    "live". A service, which was never armed, reads them from its env."""
    if _ARMED["on"]:
        return _ARMED["roots"]
    inherited = os.environ.get(ROOTS_ENV, "")
    if inherited:
        return tuple(r for r in inherited.split(os.pathsep) if r)
    return protected_roots()


def _record(path: str, how: str) -> dict:
    hit = {"path": path, "how": how,
           "test": os.environ.get("PYTEST_CURRENT_TEST", ""),
           "stack": "".join(traceback.format_stack(limit=14)[:-2])}
    ATTEMPTS.append(hit)
    return hit


def refuse(path, how: str) -> None:
    """Record and raise. Used by the audit hook and by Store."""
    _record(os.fsdecode(path) if isinstance(path, (bytes, os.PathLike)) else str(path), how)
    raise LiveDatabaseRefused(
        f"test run tried to open the LIVE database {path} ({how}). Tests must "
        f"use a temp DB: NEO_STATE_DB is redirected by the conftest, and "
        f"code that hardcodes the deployed path must be stubbed in the test.")


def guard_active(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return bool(env.get(MARKER) or env.get("PYTEST_CURRENT_TEST"))


def _hook(event, args):
    if event != "sqlite3.connect" or not _ARMED["on"]:
        return
    try:
        target = args[0]
        path, ro = _split_uri(target)
        if ro or not is_protected(path, _ARMED["roots"]):
            return
    except Exception:  # noqa: BLE001 - a guard bug must not mask the run
        return
    refuse(path, "sqlite3.connect")


def explicit_state_db(environ=None) -> str:
    """The state DB a test named explicitly (NEO_STATE_DB, then
    NEO_TEST_STATE_DB), or ""."""
    env = os.environ if environ is None else environ
    for k in STATE_ENV:
        v = (env.get(k) or "").strip()
        if v:
            return v
    return ""


def resolve_state_db(default, *, environ=None, honour_env: bool = True,
                     env_first: bool = True) -> str:
    """The state DB a caller that hardcodes the DEPLOYED path should open.

    For the openers that point at the deployed ``state.db`` on
    purpose: the detach worker's trusted store, the promotion engine's REPO,
    selfmod_ship's ``--check``. Outside a test run
    nothing changes: an explicit NEO_STATE_DB wins when ``honour_env``,
    else ``default``. Under the guard (NEO_LIVE_DB_GUARD or
    PYTEST_CURRENT_TEST in the env):

      * ``env_first`` (the callers that always let NEO_STATE_DB win):
        the explicit test DB, else ``default``;
      * not ``env_first`` (the detach worker, whose store path is the tree
        it was handed): ``default`` when it is not live (a test's own tmp
        tree), else the explicit test DB;
      * whatever is chosen, a LIVE path is REFUSED (recorded +
        LiveDatabaseRefused). The deployed DB is never reopened silently
        behind the test's back.
    """
    env = os.environ if environ is None else environ
    default = os.fspath(default)
    explicit = explicit_state_db(env) if honour_env else ""
    if not guard_active(env):
        return explicit or default
    roots = effective_roots()
    if env_first or is_protected(default, roots):
        chosen = explicit or default
    else:
        chosen = default
    if is_protected(chosen, roots):
        refuse(chosen, "deployed state DB opened under test"
               if chosen == default else "explicit state DB names a live database")
    return chosen


def ensure_safe_env(environ=None) -> list[str]:
    """Replace any inherited state-DB env var that names a live path.
    Returns the names that were replaced."""
    env = os.environ if environ is None else environ
    fixed = []
    roots = protected_roots(env)
    for k in STATE_ENV:
        v = (env.get(k) or "").strip()
        if v and is_protected(v, roots):
            d = tempfile.mkdtemp(prefix="neo-live-db-guard-")
            env[k] = os.path.join(d, os.path.basename(v) or "state.db")
            fixed.append(k)
    return fixed


def arm() -> list[str]:
    """Install the guard for this process (idempotent). Returns the env vars
    that were replaced because they pointed at a live database."""
    fixed = ensure_safe_env()
    os.environ[MARKER] = "1"
    _ARMED["roots"] = protected_roots()
    os.environ[ROOTS_ENV] = os.pathsep.join(_ARMED["roots"])
    if not _ARMED["on"]:
        sys.addaudithook(_hook)  # cannot be removed; _ARMED gates it
        _ARMED["on"] = True
    return fixed


def report() -> str:
    lines = [f"LIVE DATABASE GUARD: {len(ATTEMPTS)} attempt(s) to open a live DB:"]
    for a in ATTEMPTS[:20]:
        lines.append(f"- {a['path']} via {a['how']} in {a['test'] or '(outside a test)'}")
        lines.append(a["stack"])
    return "\n".join(lines)


def session_failed() -> bool:
    return bool(ATTEMPTS)


def pytest_sessionfinish_hook(session) -> None:
    """Shared body for each conftest's pytest_sessionfinish."""
    if session_failed():
        sys.stderr.write("\n" + report() + "\n")
        session.exitstatus = 1
