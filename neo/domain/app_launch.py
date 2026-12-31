"""Start a stored-app run through the root-owned launcher, when this process is
not root (neo-web runs as the service user on packaged installs).

systemd-run needs root. tools/app_launcher_root.py, installed once by
tools/app_launcher_install.py, is the only thing sudo lets us run: it takes a
run id, a time limit and the run's proxy address, and derives the rest. When it
is not installed a run is REFUSED and says how to install it; there is no
fallback, because the only fallback is running a script outside its sandbox.
"""
from __future__ import annotations

import logging
import os
import re
import stat
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from neo.core import paths as _paths

log = logging.getLogger("neo.app_launch")

LAUNCHER = Path("/usr/local/lib/neo-app-launcher/neo_app_launcher")  # install-path-ok: fixed root-owned path, named in sudoers
REFUSED_RC = 78
REFUSED_PREFIX = "neo-app-launcher: refused: "
# sudo's own refusals (LC_ALL=C). Not any "sudo:" line: it also prints harmless
# warnings, e.g. about the host name, on runs it does start.
_SUDO_NO = re.compile(r"^(sudo: .*(password is required|terminal is required|"
                      r"command not found|not allowed)|Sorry, user .* is not allowed)", re.M)
# How long the launcher may take to stop a unit after we let go of it.
STOP_GRACE_S = 100
# What a run may take beyond its own limit: waiting for a free sandbox user
# (the launcher's START_WAIT_S), copying files in and out, and stopping.
OVERHEAD_S = 150
RESULT_MAX = 4 * 1024 * 1024   # result.json; the launcher has the same limit
# Of each output stream a script prints, only this much is held in memory.
_HEAD, _TAIL = 4096, 64 * 1024


def needed() -> bool:
    """True when this process cannot start a sandbox unit itself."""
    return os.geteuid() != 0


HOW_TO_INSTALL = ("tools/app_launcher_install.py, as root, from a checked copy: the top of "
                  "that file has the command; the checksums come from whoever reviewed it. "
                  "Never run it in place")


def not_installed_error() -> str:
    return ("app scripts cannot start: the sandbox launcher is not installed on this "
            f"server. An administrator installs it once with {HOW_TO_INSTALL}")


def problem() -> str | None:
    """Why a run cannot start here, or None. Checked before any browser lease
    or credential is touched."""
    if not needed() or LAUNCHER.is_file():
        return None
    return not_installed_error()


def _warn_if_stale() -> None:
    src = Path(_paths.deployed_repo()) / "tools" / "app_launcher_root.py"
    try:
        if src.read_bytes() != LAUNCHER.read_bytes():
            log.warning("app launcher: the installed copy differs from this release's; "
                        "to refresh it: %s", HOW_TO_INSTALL)
    except OSError:
        pass


class _Drain(threading.Thread):
    """Read a pipe to its end, keeping only its start and its end."""

    def __init__(self, pipe):
        super().__init__(daemon=True, name="app-output")
        self._pipe, self._head, self._tail, self._cut = pipe, b"", b"", False
        self.start()

    def run(self):
        with self._pipe as f:
            while chunk := f.read1(65536):
                room = _HEAD - len(self._head)
                self._head += chunk[:max(room, 0)]
                rest = self._tail + chunk[max(room, 0):]
                self._cut = self._cut or len(rest) > _TAIL
                self._tail = rest[-_TAIL:]

    def text(self) -> str:
        mid = b"\n[...]\n" if self._cut else b""
        return (self._head + mid + self._tail).decode("utf-8", "replace")


def _finish(p, drains, timeout: float) -> None:
    """Wait for the process and for both pipes to close."""
    end = time.monotonic() + timeout
    p.wait(timeout)
    for d in drains:
        d.join(max(0.0, end - time.monotonic()))
        if d.is_alive():
            raise subprocess.TimeoutExpired(p.args, timeout)


def run_capped(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess:
    """``subprocess.run(argv, capture_output=True, text=True)`` that a script
    printing without end cannot use to fill this process's memory."""
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = _Drain(p.stdout), _Drain(p.stderr)
    try:
        _finish(p, (out, err), timeout)
    except BaseException:
        p.kill()
        p.wait()
        raise
    return subprocess.CompletedProcess(argv, p.returncode, out.text(), err.text())


def launch(run_dir: Path, *, timeout_s: int, proxy_url: str | None,
           argv0: tuple[str, ...] | None = None, alone: str = "none") -> subprocess.CompletedProcess:
    """Run it and wait, like ``subprocess.run(systemd-run …)``: same exit code
    and (capped) output, TimeoutExpired past ``timeout_s`` + OVERHEAD_S.

    The launcher's stdin is a pipe we hold open; closing it (or this process
    dying) stops the unit. The service user cannot signal a root process, so
    that pipe is the only way to cancel. ``proxy_url`` None: no network
    at all, as ``alone`` says: "none", or "change" for checking a change to Neo."""
    _warn_if_stale()
    u = urlsplit(proxy_url or "")
    proxy = alone if proxy_url is None else f"{u.hostname}:{u.port}"
    argv = [*(argv0 or ("sudo", "-n", str(LAUNCHER))),
            Path(run_dir).name, str(int(timeout_s)), proxy]
    r_fd, w_fd = os.pipe()
    try:
        try:
            p = subprocess.Popen(argv, stdin=r_fd, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE,
                                 env={**os.environ, "LC_ALL": "C"})
        except FileNotFoundError:
            return subprocess.CompletedProcess(
                argv, REFUSED_RC, "", REFUSED_PREFIX + "sudo is not installed on this server")
        finally:
            os.close(r_fd)
        drains = _Drain(p.stdout), _Drain(p.stderr)
        try:
            _finish(p, drains, int(timeout_s) + OVERHEAD_S)
        except BaseException:
            os.close(w_fd)
            w_fd = -1
            try:
                p.wait(STOP_GRACE_S)
            except subprocess.TimeoutExpired:
                log.error("app launcher: %s did not stop", Path(run_dir).name)
            raise
    finally:
        if w_fd >= 0:
            os.close(w_fd)
    out, err = (d.text() for d in drains)
    if p.returncode != 0 and _SUDO_NO.search(err):
        # The file is there but sudo will not run it for us: half installed.
        log.error("app launcher: %s", err.strip()[:300])
        return subprocess.CompletedProcess(argv, REFUSED_RC, out,
                                           REFUSED_PREFIX + not_installed_error())
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def refusal(rc: int, stderr: str) -> str | None:
    """The launcher's own reason when it refused, else None. A script that
    happens to exit 78 is not a refusal."""
    if rc != REFUSED_RC:
        return None
    for line in stderr.splitlines():
        if line.startswith(REFUSED_PREFIX):
            return line[len(REFUSED_PREFIX):].strip()
    return None


class ResultTooBig(ValueError):
    pass


def read_result(path: Path) -> str | None:
    """result.json's text, or None; ResultTooBig past RESULT_MAX. The script
    wrote that directory, so a link or a pipe left in its place is not followed
    or waited on."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = f.read(RESULT_MAX + 1)
    if len(raw) > RESULT_MAX:
        raise ResultTooBig(f"the script's result is over {RESULT_MAX // (1024 * 1024)} MB; "
                           "return less, or write a file to app.scratch")
    return raw.decode("utf-8", "replace")


def plain_file(root: Path, *parts: str) -> Path | None:
    """root/parts when it is a regular file and nothing below root is a link."""
    p = Path(root)
    try:
        for i, part in enumerate(parts):
            p = p / part
            mode = os.lstat(p).st_mode
            if not (stat.S_ISREG(mode) if i == len(parts) - 1 else stat.S_ISDIR(mode)):
                return None
    except OSError:
        return None
    return p
