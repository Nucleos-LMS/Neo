"""Where Neo lives on disk: ONE install-location config, everything derived.

Two settings decide every path Neo uses (Avery: "no hardcoded
paths anywhere"):

  NEO_HOME   the code directory (a git checkout or an unpacked release)
  NEO_DATA   the state directory (databases, workspaces, credentials, logs)

``neo/install/install.sh`` writes both into the generated units and the
instance env file, and also drops a ``.neo-layout`` file into the code
directory so a process that starts without that env (a cron-spooled detach
job, a turn's shell) resolves the same answer. With neither, ``home()`` is the
tree this file is in and ``data()`` is ``<home>/.neo-data`` (gitignored): a
developer checkout works with no setup.

Nothing outside this module spells an absolute install path; a guard test
(neo/tests/test_no_legacy_layout.py) fails the build if anything does.
"""
from __future__ import annotations

import os as _os
import re as _re
import sys as _sys
from pathlib import Path

# This file is <code>/neo/core/paths.py: two parents up is the code root.
CODE_ROOT = Path(__file__).resolve().parents[2]

LAYOUT_FILE = ".neo-layout"
_LAYOUT_KEYS = ("NEO_HOME", "NEO_DATA", "NEO_ENV_FILE", "NEO_USER",
                "NEO_PYTHON", "NEO_CREDS_DIR", "PLAYWRIGHT_BROWSERS_PATH")

DEFAULT_SERVICE_USER = "neo"
DEFAULT_APPS_USER = "neo-apps"
DEFAULT_TURN_USER_PREFIX = "neo-turn-"
DEFAULT_TURN_GROUP = "neo-turns"


# ---------------------------------------------------------------------------
# The two roots
# ---------------------------------------------------------------------------
_layout_cache: dict | None = None


def _layout() -> dict:
    """KEY=VALUE pairs from ``<code>/.neo-layout`` ({} when absent)."""
    global _layout_cache
    if _layout_cache is None:
        out: dict = {}
        try:
            for line in (CODE_ROOT / LAYOUT_FILE).read_text().split("\n"):
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k in _LAYOUT_KEYS and v:
                    out[k] = v
        except OSError:
            pass
        _layout_cache = out
    return _layout_cache


def _conf(key: str) -> str:
    """``key`` from the environment, else the layout file, else ""."""
    v = (_os.environ.get(key) or "").strip()
    return v or _layout().get(key, "")


def home() -> Path:
    """The code directory (NEO_HOME)."""
    v = _conf("NEO_HOME")
    return Path(v) if v else CODE_ROOT


def data() -> Path:
    """The state directory (NEO_DATA)."""
    v = _conf("NEO_DATA")
    return Path(v) if v else home() / ".neo-data"


def data_path(*parts: str) -> Path:
    return data().joinpath(*parts)


def home_path(*parts: str) -> Path:
    return home().joinpath(*parts)


# ---------------------------------------------------------------------------
# Derived state locations
# ---------------------------------------------------------------------------
def env_file() -> Path:
    """The instance env file (secrets + settings): NEO_ENV_FILE, else
    ``<data>/neo.env``."""
    v = _conf("NEO_ENV_FILE")
    return Path(v) if v else data() / "neo.env"


def load_env(override: bool = False) -> Path:
    """Load env_file() into os.environ (python-dotenv when present, else a
    minimal KEY=VALUE reader). Returns the path it looked at."""
    p = env_file()
    if not p.is_file():
        return p
    try:
        from dotenv import load_dotenv
        load_dotenv(p, override=override, interpolate=False)    # as systemd
        return p
    except ImportError:
        pass
    try:
        for line in p.read_text().split("\n"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip().removeprefix("export ").strip()
            v = v.strip().strip('"').strip("'")
            if override or k not in _os.environ:
                _os.environ[k] = v
    except OSError:
        pass
    return p


def state_db_path() -> str:
    """state.db: NEO_STATE_DB, else ``<data>/state.db``."""
    v = (_os.environ.get("NEO_STATE_DB") or "").strip()
    return v or str(data() / "state.db")


def storage_db_path() -> str:
    """The web app's storage.db: NEO_STORAGE_DB, else ``<data>/storage.db``."""
    v = (_os.environ.get("NEO_STORAGE_DB") or "").strip()
    return v or str(data() / "storage.db")


def workspace_base() -> Path:
    """Per-task workspaces: WORKSPACE_BASE, else ``<data>/workspaces``."""
    v = (_os.environ.get("WORKSPACE_BASE") or "").strip()
    return Path(v) if v else data() / "workspaces"


def task_workspace(number: int) -> Path:
    """The folder of a task that has no thread. It used to be in /tmp, where any
    account can take the name first: an old one is used only when it is ours."""
    old = Path("/tmp/neo-web-workspaces") / f"task-{number}"
    try:
        if all(p.lstat().st_uid == _os.getuid() for p in (old.parent, old)):
            return old
    except OSError:
        pass
    return workspace_base() / f"task-{number}"


def workspace_root() -> Path:
    return workspace_base()


def web_data_dir() -> Path:
    """Device + ledger JSON the web app keeps: ``<data>/web-data``."""
    return data() / "web-data"


def voice_dir() -> Path:
    """The phone agent's state (its db, recordings/, canned_audio/)."""
    return data() / "voice"


def jobs_dir() -> Path:
    """Detached job spools (tools/detach.py): ``<data>/jobs``."""
    v = (_os.environ.get("NEO_JOBS_DIR") or "").strip()
    return Path(v) if v else data() / "jobs"


def static_dir() -> Path:
    """Tracked web assets (served at /static)."""
    return home() / "neo" / "web" / "static"


def runtime_static_dir() -> Path:
    """Untracked served files (desktop installers, site previews) that the
    web app serves at /static ahead of the tracked ones."""
    return data() / "static"


def apps_root() -> Path:
    """Per-app service trees and run dirs: NEO_APPS_ROOT, else ``<data>/apps``."""
    v = (_os.environ.get("NEO_APPS_ROOT") or "").strip()
    return Path(v) if v else data() / "apps"


def web_root() -> Path:
    """Where the built SPA is published for the web server: NEO_WEB_ROOT,
    else ``<data>/www``."""
    v = (_os.environ.get("NEO_WEB_ROOT") or "").strip()
    return Path(v) if v else data() / "www"


def runtime_dir(name: str = "data") -> Path:
    """A mutable runtime directory under the data root (``a/b`` -> ``a-b``)."""
    return data() / name.replace("/", "-")


def runtime_log(name: str) -> str:
    """Path for an append-only runtime log, creating its directory."""
    d = runtime_dir("logs")
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return str(d / name)


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------
class CredsDirUnresolved(RuntimeError):
    """The state DB that holds ``paths_creds_dir`` EXISTS but cannot be read.
    Raised instead of guessing: a silent default made every flag look missing.
    """


def _probe_org_kv(db: Path, key: str) -> tuple[str | None, str]:
    """(value, why) for ``key`` in ``db``'s org_kv, opened READ-ONLY. value is
    None when the DB cannot be read (why says why); "" when readable but the
    key (or the table, on a DB not yet classified) is unset."""
    import json as _json
    import sqlite3 as _sqlite3
    if not db.exists():
        return "", "does not exist"
    if not _os.access(db, _os.R_OK):
        return None, "not readable by this user (permission denied)"
    try:
        conn = _sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            has = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                               "AND name='org_kv'").fetchone()
            row = conn.execute("SELECT value FROM org_kv WHERE key = ?",
                               (key,)).fetchone() if has else None
        finally:
            conn.close()
    except _sqlite3.Error as e:
        return None, f"sqlite error: {e}"
    if not row or row[0] is None:
        return "", "unset"
    try:
        val = _json.loads(row[0])
    except ValueError:
        val = row[0]
    return str(val or "").strip(), "set"


def creds_dir_source() -> tuple[Path, str]:
    """(credentials dir, source): env NEO_CREDS_DIR (``env``) > the org
    setting ``paths_creds_dir`` (``org_setting``) > ``<data>/credentials``
    (``data``).

    FAILS LOUD: a state DB that EXISTS but cannot be read raises
    CredsDirUnresolved naming the DB and why. Only a readable-but-unset
    setting, or no DB yet (a fresh install), falls to ``<data>/credentials``."""
    v = _conf("NEO_CREDS_DIR")
    if v:
        return Path(v), "env"
    from neo.core import org_config
    db_path = Path(org_config._db_path(None))
    stored = None
    try:
        stored = org_config._stored(None)  # cached; None = no readable org_kv
    except Exception:  # noqa: BLE001 -- diagnosed by the probe below
        stored = None
    if stored is not None:
        v = str(stored.get("paths_creds_dir") or "").strip()
        if v:
            return Path(v), "org_setting"
        return data() / "credentials", "data"
    val, why = _probe_org_kv(db_path, "paths_creds_dir")
    if val is None:
        raise CredsDirUnresolved(
            f"cannot resolve the credentials folder: {db_path} ({why}), so the "
            "org setting paths_creds_dir is UNREADABLE (not merely unset). "
            "Fix: set NEO_CREDS_DIR, or make the state DB readable by this user.")
    if val:
        return Path(val), "org_setting"
    return data() / "credentials", "data"


def creds_dir() -> Path:
    """Credential files (vault key, token files). See creds_dir_source() for
    the order; raises CredsDirUnresolved rather than guessing."""
    return creds_dir_source()[0]


def creds_dir_at_import() -> Path:
    """creds_dir() for a MODULE-LEVEL constant: a raise at import would take a
    whole service down, so this logs the failure LOUDLY (stderr + logging) and
    returns ``<data>/credentials``. Live code paths call creds_dir()."""
    try:
        return creds_dir()
    except CredsDirUnresolved as e:
        import logging as _logging
        import sys as _sys
        fallback = data() / "credentials"
        msg = f"[neo.paths] creds_dir unresolved at import, using {fallback}: {e}"
        if msg not in _IMPORT_WARNED:  # once per process, not once per constant
            _IMPORT_WARNED.add(msg)
            print(msg, file=_sys.stderr)
            _logging.getLogger("neo.paths").error(msg)
        return fallback


_IMPORT_WARNED: set = set()


def describe_creds_path(name: str) -> str:
    """'<creds dir>/<name> (creds dir from <source>)' for error messages; never
    raises -- an unresolved dir is described with its reason."""
    try:
        d, src = creds_dir_source()
        return f"{d / name} (creds dir from {src})"
    except CredsDirUnresolved as e:
        return f"<unresolved>/{name} ({e})"


def protected_cred_roots() -> list[str]:
    """Directories a guarded turn may neither write nor read: the credentials
    directory plus NEO_PROTECTED_EXTRA and org setting
    ``paths_protected_extra``."""
    roots = [str(creds_dir_at_import())]
    try:
        from neo.core import org_config
        extra = org_config.get("paths_protected_extra") or ""
    except Exception:  # noqa: BLE001 - a guard must never fail to build
        extra = ""
    extra = _os.environ.get("NEO_PROTECTED_EXTRA", "") + "," + extra
    for d in extra.split(","):
        d = d.strip().rstrip("/")
        if d and d not in roots:
            roots.append(d)
    return roots


# ---------------------------------------------------------------------------
# OS accounts (names come from config; the product default is neo*)
# ---------------------------------------------------------------------------
def _pw(name: str):
    try:
        import pwd
        return pwd.getpwnam(name)
    except (KeyError, ImportError):
        return None


def service_user() -> str:
    """The OS account Neo's services run as: NEO_USER (default ``neo``)."""
    return (_conf("NEO_USER") or (_os.environ.get("NEO_SERVICE_USER") or "").strip()
            or DEFAULT_SERVICE_USER)


def service_pw():
    """``pwd.getpwnam(service_user())`` (raises KeyError when absent)."""
    import pwd
    return pwd.getpwnam(service_user())


def service_home() -> str:
    """The service account's home (where its ~/.claude lives):
    NEO_SERVICE_HOME, else the passwd entry, else ``<data>/home``."""
    v = (_os.environ.get("NEO_SERVICE_HOME") or "").strip()
    if v:
        return v
    pw = _pw(service_user())
    if pw is not None and pw.pw_dir:
        return pw.pw_dir
    return str(data() / "home")


def playwright_browsers_dir() -> str:
    """Where Playwright's browser builds live, ONE answer for the pane and the
    app runner: env / layout ``PLAYWRIGHT_BROWSERS_PATH`` (the installer
    downloads Chromium there), else the first ``.cache/ms-playwright`` that
    EXISTS under the service home or the current user's home, else the
    service-home path. Never a directory that does not exist when one does:
    pointing Playwright at an empty cache turns every launch into a timeout."""
    v = _conf("PLAYWRIGHT_BROWSERS_PATH")
    if v:
        return v
    cands = [_os.path.join(service_home(), ".cache", "ms-playwright"),
             _os.path.join(_os.path.expanduser("~"), ".cache", "ms-playwright")]
    for c in cands:
        if _os.path.isdir(c):
            return c
    return cands[0]


def service_bin_dir() -> str:
    """``<service home>/.local/bin`` (where a user-installed claude lives)."""
    return _os.path.join(service_home(), ".local", "bin")


def apps_user() -> str:
    """The sandbox account app automations run as (default ``neo-apps``)."""
    return (_os.environ.get("NEO_APP_RUN_USER") or "").strip() or DEFAULT_APPS_USER


def turn_user_prefix() -> str:
    """Turn pool accounts are ``<prefix>NN`` (default ``neo-turn-``)."""
    return (_os.environ.get("NEO_TURN_USER_PREFIX") or "").strip() or DEFAULT_TURN_USER_PREFIX


def turn_group() -> str:
    """The turn pool's group (default ``neo-turns``)."""
    return (_os.environ.get("NEO_TURN_GROUP") or "").strip() or DEFAULT_TURN_GROUP


# ---------------------------------------------------------------------------
# The deployed tree + interpreter, for prompt text and launch command lines
# ---------------------------------------------------------------------------
def deployed_repo() -> Path:
    """The DEPLOYED code directory (== home(); a selfmod worktree importing
    this module still answers with the deployed tree when NEO_HOME says so)."""
    return home()


def deployed_path(*parts: str) -> str:
    """``<home>/<parts...>`` as a string (prompt/command text)."""
    return str(home().joinpath(*parts)) if parts else str(home())


def _uniq(items) -> tuple:
    out: list[str] = []
    for i in items:
        i = str(i).rstrip("/")
        if i and i not in out:
            out.append(i)
    return tuple(out)


def repo_spellings() -> tuple:
    """Every path the code directory answers to (as configured + its realpath)."""
    h = str(home())
    return _uniq([h, _os.path.realpath(h)])


def home_spellings() -> tuple:
    """Every path the service account's home answers to."""
    h = service_home()
    return _uniq([h, _os.path.realpath(h)])


def claude_project_key(path: str) -> str:
    """Claude Code's ~/.claude/projects/<key> for a cwd."""
    return _re.sub(r"[^A-Za-z0-9]", "-", path)


def venv_python() -> str:
    """The interpreter Neo's services run under: NEO_PYTHON, else
    ``<home>/.venv/bin/python`` when it exists, else this interpreter."""
    v = _conf("NEO_PYTHON")
    if v:
        return v
    cand = home() / ".venv" / "bin" / "python"
    return str(cand) if cand.exists() else _sys.executable


def venv_bin(name: str = "python") -> str:
    """Another executable beside venv_python() (pip, playwright, ...)."""
    return _os.path.join(_os.path.dirname(venv_python()), name)


def venv_cmd(name: str = "python") -> str:
    """The venv executable spelled for a command that already ``cd``s into the
    code directory: home-relative when inside it, absolute otherwise."""
    full = venv_bin(name)
    root = deployed_path().rstrip("/") + "/"
    return full[len(root):] if full.startswith(root) else full


def render_paths(text: str) -> str:
    """Resolve path placeholders in prompt/skill text: ``<<REPO>>`` (code
    dir), ``<<DATA>>``, ``<<CREDS>>``, ``<<WORKSPACES>>``, ``<<SERVICE_HOME>>``,
    and ``<<PY>>`` / ``<<PIP>>`` / ``<<PLAYWRIGHT>>`` (for ``cd <<REPO>> &&``
    snippets)."""
    if "<<" not in text:
        return text
    for k, fn in (("<<REPO>>", deployed_path),
                  ("<<DATA>>", lambda: str(data())),
                  ("<<CREDS>>", lambda: str(creds_dir_at_import())),
                  ("<<WORKSPACES>>", lambda: str(workspace_base())),
                  ("<<SERVICE_HOME>>", service_home),
                  ("<<PY>>", venv_cmd),
                  ("<<PIP>>", lambda: venv_cmd("pip")),
                  ("<<PLAYWRIGHT>>", lambda: venv_cmd("playwright"))):
        if k in text:
            text = text.replace(k, fn())
    return text


def describe() -> dict:
    """The resolved layout (for `neo doctor` / diagnostics)."""
    return {"home": str(home()), "data": str(data()), "env_file": str(env_file()),
            "state_db": state_db_path(), "workspaces": str(workspace_base()),
            "creds": "%s (%s)" % creds_dir_source(), "user": service_user(),
            "python": venv_python()}
