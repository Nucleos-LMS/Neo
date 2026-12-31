"""Process-level host isolation for the test suites (G2).

``env_guard.assert_can_send()`` protects every send path that REMEMBERS to
call it, and test_send_guard_coverage enforces that the declared paths do.
This module is the backstop for the path nobody declared: a wrapper added
next month that opens its own HTTP connection, a test that loads a real
token off disk and calls Graph directly, a fixture that shells out to
``systemctl``. A test run that sends real email goes through exactly that
kind of gap — the guard exists, the path that fires doesn't call it. Hermes
built ``isolate_host`` after the same class of
accident left cron jobs on a real machine; this is our version of its two
load-bearing moves.

Two guards, both installed by the suites' conftests for the whole session:

1. **Socket guard** — ``socket.socket.connect`` (and ``connect_ex``) refuse
   any destination that is not loopback or a unix socket. A test that is
   DELIBERATELY live keeps working through two escapes, checked at connect
   time so ``monkeypatch.setenv`` composes naturally:
     - ``ECHO_ALLOW_TEST_NET=1`` or ``ECHO_ALLOW_TEST_SEND=1`` in the
       environment (the latter is the existing env_guard escape, honoured
       here so a sanctioned integration test needs exactly one knob);
     - the running test's path contains ``/integration/`` — those suites
       are credential-skip-guarded and exist to talk to real providers
       (neo/web/tests/integration probes Google's live OIDC discovery with
       no creds at all, and the promotion gate runs it).

2. **PATH shims** — ``systemctl`` and ``crontab`` become recorder scripts
   in a per-session temp bin dir prepended to PATH. The invocation is
   appended to a log the test can assert on; the real binary is never
   reached. They exit 0: the point is that nothing real happens, not that
   subprocess plumbing suddenly fails. Fail closed: a shim
   that is not executable is silently skipped by PATH lookup, which let the
   REAL systemctl run when the web app's workspace hand-off stripped the
   exec bits. So each shim is verified after writing, re-checked before
   every test, relocated to a private dir if its home cannot hold
   executables, and the session aborts if none can.

Import is side-effect free. Nothing here activates outside an explicit
``install_*`` call from a conftest, so production imports of neo.core are
untouched.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

_orig_connect = None
_orig_connect_ex = None
_shim_dir: Optional[Path] = None
_shim_prev_path: Optional[str] = None

SHIM_LOG_ENV = "ECHO_HOST_ISOLATION_BIN_LOG"
SHIMMED_BINARIES = ("systemctl", "crontab")


def _host_of(address) -> Optional[str]:
    """The hostname/IP of a connect() address, or None for unix sockets."""
    if isinstance(address, (str, bytes, os.PathLike)):
        return None  # AF_UNIX path
    try:
        host = address[0]
    except (TypeError, IndexError):
        return None
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    return str(host)


def _loopback(host: str) -> bool:
    bare = host.split("%", 1)[0]  # strip IPv6 zone id
    return (
        bare in ("localhost", "::1", "::", "0.0.0.0")
        or bare.startswith("127.")
    )


def _escape_open() -> bool:
    """True when this connect is sanctioned to leave the box.

    Checked at CONNECT time, not install time, so a test flipping the env
    with monkeypatch.setenv gets the escape for exactly its own duration.
    """
    if os.environ.get("ECHO_ALLOW_TEST_NET") or os.environ.get(
        "ECHO_ALLOW_TEST_SEND"
    ):
        return True
    # Integration suites are deliberately live (credential-skip-guarded,
    # run by the promotion gate against real providers).
    current = os.environ.get("PYTEST_CURRENT_TEST", "")
    return "/integration/" in current or current.startswith("integration/")


def _check(address) -> None:
    host = _host_of(address)
    if host is None or _loopback(host):
        return
    if _escape_open():
        return
    raise RuntimeError(
        f"host_isolation: outbound connect to {address!r} blocked under the "
        "test suite — loopback and unix sockets only. A deliberately live "
        "test sets ECHO_ALLOW_TEST_NET=1 (monkeypatch.setenv) or lives under "
        "an integration/ directory."
    )


def install_socket_guard() -> None:
    """Patch socket.socket.connect/connect_ex process-wide. Idempotent."""
    global _orig_connect, _orig_connect_ex
    if _orig_connect is not None:
        return
    _orig_connect = socket.socket.connect
    _orig_connect_ex = socket.socket.connect_ex

    def guarded_connect(self, address):
        _check(address)
        return _orig_connect(self, address)

    def guarded_connect_ex(self, address):
        _check(address)
        return _orig_connect_ex(self, address)

    socket.socket.connect = guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[method-assign]


def uninstall_socket_guard() -> None:
    global _orig_connect, _orig_connect_ex
    if _orig_connect is None:
        return
    socket.socket.connect = _orig_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _orig_connect_ex  # type: ignore[method-assign]
    _orig_connect = None
    _orig_connect_ex = None


class HostIsolationError(RuntimeError):
    """The PATH shims cannot be made to work. The session must stop: running
    on would let a test reach the machine's REAL systemctl or crontab."""


SELFTEST_ARG = "--neo-host-isolation-selftest"
SELFTEST_REPLY = "neo-host-isolation-shim-ok"
_shim_log: Optional[Path] = None


def _shim_text(name: str, log: Path) -> str:
    # The selftest branch answers without logging, so verifying a shim never
    # adds a line a test could trip over.
    return (
        "#!/bin/sh\n"
        f'if [ "$1" = "{SELFTEST_ARG}" ]; then echo {SELFTEST_REPLY}; exit 0; fi\n'
        f'echo "{name} $*" >> "{log}"\n'
        "exit 0\n"
    )


def _write_shims(bin_dir: Path, log: Path) -> None:
    for name in SHIMMED_BINARIES:
        shim = bin_dir / name
        shim.write_text(_shim_text(name, log))
        shim.chmod(0o755)


def _verify_shims(bin_dir: Path, path_value: str) -> Optional[str]:
    """None when every shim is what ``path_value`` resolves to AND runs.

    The shim is only ever executed by its absolute path, never by bare name,
    so a failed check cannot reach a real binary.
    """
    for name in SHIMMED_BINARIES:
        shim = bin_dir / name
        if not os.access(shim, os.X_OK):
            try:
                mode = oct(shim.stat().st_mode & 0o7777)
            except OSError as exc:
                mode = f"unreadable: {exc}"
            return f"{shim} is not executable (mode {mode})"
        resolved = shutil.which(name, path=path_value)
        if resolved is None or os.path.realpath(resolved) != os.path.realpath(shim):
            return f"{name} resolves to {resolved!r} on PATH, not to {shim}"
        try:
            proc = subprocess.run(
                [str(shim), SELFTEST_ARG],
                capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return f"{shim} does not run: {exc}"
        if proc.returncode != 0 or SELFTEST_REPLY not in proc.stdout:
            return (
                f"{shim} ran but did not answer the selftest "
                f"(exit {proc.returncode})"
            )
    return None


def _fallback_bases() -> list:
    """Private places to put the shims when the session temp dir cannot hold
    executables (a sweeper stripping exec bits, a noexec mount)."""
    bases = [f"/run/user/{os.getuid()}", "/dev/shm", "/tmp", "/var/tmp"]
    seen, out = set(), []
    for b in bases:
        if b not in seen and os.path.isdir(b) and os.access(b, os.W_OK):
            seen.add(b)
            out.append(b)
    return out


def _candidate_roots(tmp_dir: Path):
    """tmp_dir first, then private 0700 dirs (made lazily)."""
    yield Path(tmp_dir)
    for base in _fallback_bases():
        try:
            yield Path(tempfile.mkdtemp(prefix="neo-host-isolation-", dir=base))
        except OSError:
            continue


def _prepend(bin_dir: Path, base_path: str) -> str:
    parts = [p for p in base_path.split(os.pathsep) if p and p != str(bin_dir)]
    return os.pathsep.join([str(bin_dir)] + parts)


def _activate(bin_dir: Path, log: Path, base_path: str) -> None:
    global _shim_dir, _shim_log
    os.environ["PATH"] = _prepend(bin_dir, base_path)
    os.environ[SHIM_LOG_ENV] = str(log)
    _shim_dir = bin_dir
    _shim_log = log


def _first_working_root(roots, base_path: str):
    """(bin_dir, log) of the first root whose shims verify, plus failures."""
    failures = []
    for root in roots:
        try:
            bin_dir = root / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            log = root / "bin-invocations.log"
            log.touch()
            _write_shims(bin_dir, log)
            problem = _verify_shims(bin_dir, _prepend(bin_dir, base_path))
        except OSError as exc:
            problem = f"{root}: {exc}"
        if problem is None:
            return (bin_dir, log), failures
        failures.append(problem)
    return None, failures


def _fail(failures) -> HostIsolationError:
    return HostIsolationError(
        "host_isolation: cannot install working systemctl/crontab stand-ins, "
        "so the session is stopped rather than risk reaching the REAL ones. "
        "Tried: " + "; ".join(failures or ["no usable directory"])
    )


def install_path_shims(tmp_dir: Path) -> Path:
    """Shadow SHIMMED_BINARIES with recorders. Returns the invocation log.

    Fails closed: each recorder is verified (executable, what PATH resolves
    to, really runs) before PATH is changed. If tmp_dir cannot hold working
    executables a private fallback dir is used; if none works,
    HostIsolationError is raised and PATH is left untouched.

    Idempotent per process; a second call returns the existing log path.
    """
    global _shim_prev_path
    if _shim_dir is not None:
        return Path(os.environ[SHIM_LOG_ENV])
    base_path = os.environ.get("PATH", "")
    found, failures = _first_working_root(_candidate_roots(tmp_dir), base_path)
    if found is None:
        raise _fail(failures)
    _shim_prev_path = base_path
    _activate(found[0], found[1], base_path)
    return found[1]


def ensure_path_shims() -> None:
    """Cheap per-test re-check (os.access + PATH head); repairs or raises.

    Something may strip the exec bits after install (the web app's workspace
    hand-off chmods every file under a task workspace to 0644). No-op when
    nothing is installed (e.g. an operator-requested live run).
    """
    if _shim_dir is None:
        return
    head = os.environ.get("PATH", "").split(os.pathsep, 1)[0]
    if head == str(_shim_dir) and all(
        os.access(_shim_dir / n, os.X_OK) for n in SHIMMED_BINARIES
    ):
        return
    base = _shim_prev_path or ""
    # Repair in place first, then move to a private dir.
    roots = [_shim_dir.parent] + list(_candidate_roots(_shim_dir.parent))[1:]
    found, failures = _first_working_root(roots, base)
    if found is None:
        raise _fail(failures)
    _activate(found[0], found[1], base)


def _exit_session(exc: HostIsolationError) -> None:
    import pytest

    pytest.exit(str(exc), returncode=3)


def install_path_shims_or_exit(tmp_dir: Path) -> Path:
    """For conftests: abort the whole pytest session if the shims fail."""
    try:
        return install_path_shims(tmp_dir)
    except HostIsolationError as exc:
        _exit_session(exc)
        raise


def ensure_path_shims_or_exit() -> None:
    """For conftests: the per-test check; abort the session on failure."""
    try:
        ensure_path_shims()
    except HostIsolationError as exc:
        _exit_session(exc)


def uninstall_path_shims() -> None:
    global _shim_dir, _shim_prev_path, _shim_log
    if _shim_dir is None:
        return
    _shim_log = None
    if _shim_prev_path is not None:
        os.environ["PATH"] = _shim_prev_path
    os.environ.pop(SHIM_LOG_ENV, None)
    _shim_dir = None
    _shim_prev_path = None
