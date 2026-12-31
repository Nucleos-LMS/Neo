"""Housekeeping for the app run folders (app_runner.RUNS_ROOT).

The web app does one pass when it starts and one a day after that, in a thread
of its own, whether or not the app launcher is installed. A pass

  * closes the root and the folders in it to other users;
  * deletes an identity.json that a dead run left behind;
  * deletes folders of runs that started over KEEP_DAYS ago, MAX_REMOVED at
    most. A run's history is its app_runs row, which stays.

A LIVE RUN IS NEVER TOUCHED. app_runner.run() holds a lock on its folder for as
long as it lasts (``hold``), in whichever process it runs; the kernel drops the
lock when that process ends, however it ends. HELD, an extended attribute of the
folder, marks one whose run took the lock. One without it (made by older code, or by app_launcher_check) has
nothing to prove it is dead, so it is left alone until it is UNMARKED_SECS old.

Everything is opened relative to the root's own descriptor and no link is
followed, so nothing outside the root can be reached. The path an app_runs row
holds is not used. A name that is not a run's is not ours and is ignored.
"""
from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import re
import shutil
import stat
import threading
import time
from pathlib import Path

log = logging.getLogger("neo.app_run_cleanup")

KEEP_DAYS = 14
MAX_REMOVED = 200          # folders deleted in one pass
MAX_SECS = 30.0            # no new deletion starts after this long
UNMARKED_SECS = 86400      # far longer than any run may last
EVERY_SECS = 86400
HELD = "user.neo-run-held"
IDENTITY = "identity.json"

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# <slug>-<start, unix seconds>-<8 hex>, as app_runner names them.
_RUN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*-([0-9]{9,11})-[0-9a-f]{8}")


def hold(run_dir: Path) -> int | None:
    """Mark ``run_dir`` as a live run's until the returned descriptor is closed.
    None when this disk has no locks or attributes; the folder then counts as
    unmarked."""
    try:
        fd = os.open(run_dir, _DIR)
    except OSError:
        return None
    try:
        # Waits only for a cleaner that is looking at this folder right now.
        fcntl.flock(fd, fcntl.LOCK_EX)
        # Written after the lock is held: marked and not locked means dead.
        os.setxattr(fd, HELD, b"1")
    except OSError:
        os.close(fd)
        return None
    return fd


def close_dir(name, keep: int, dir_fd: int | None = None) -> None:
    """Take away every permission of this directory that is not in ``keep``."""
    try:
        fd = os.open(name, _DIR, dir_fd=dir_fd)
    except OSError:
        return
    try:
        mode = stat.S_IMODE(os.fstat(fd).st_mode)
        if mode & ~keep:
            os.fchmod(fd, mode & keep)
    except OSError:
        pass  # another user's; not ours to change
    finally:
        os.close(fd)


def close_all(root: Path) -> None:
    """Close the run root and the folders in it to other users."""
    # A root neo-web starts runs as another user, who must pass through.
    close_dir(root, 0o711 if os.geteuid() == 0 else 0o700)
    try:
        top = os.open(root, _DIR)
    except OSError:
        return
    try:
        for name in os.listdir(top):
            close_dir(name, 0o700, dir_fd=top)
    finally:
        os.close(top)


@contextlib.contextmanager
def _dead(top: int, name: str, age: float):
    """The folder's descriptor, locked, if its run is certainly over; else None."""
    try:
        fd = os.open(name, _DIR, dir_fd=top)
    except OSError:
        yield None
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield None  # a live run holds it, or it cannot be told
            return
        try:
            os.getxattr(fd, HELD)
            over = True
        except OSError:
            over = age > UNMARKED_SECS
        yield fd if over else None
    finally:
        os.close(fd)


def clean(root: Path, now: float | None = None) -> dict:
    """One pass over ``root``. Never raises for a folder it cannot handle."""
    now = time.time() if now is None else now
    out = {"identities": 0, "removed": 0, "failed": 0}
    close_all(root)
    try:
        top = os.open(root, _DIR)
    except OSError:
        return out  # no run yet
    try:
        runs = sorted((int(m[1]), m[0]) for m in map(_RUN.fullmatch, os.listdir(top)) if m)
        for started, name in runs:
            with _dead(top, name, now - started) as fd:
                if fd is None:
                    continue
                try:
                    os.unlink(IDENTITY, dir_fd=fd)
                    out["identities"] += 1
                except FileNotFoundError:
                    pass
                except OSError:
                    out["failed"] += 1
        until = time.monotonic() + MAX_SECS
        for started, name in runs:  # oldest first
            if (now - started <= KEEP_DAYS * 86400 or out["removed"] >= MAX_REMOVED
                    or time.monotonic() > until):
                break
            with _dead(top, name, now - started) as fd:
                if fd is None:
                    continue
                try:
                    shutil.rmtree(name, dir_fd=top)
                    out["removed"] += 1
                except (OSError, RecursionError):
                    out["failed"] += 1
    finally:
        os.close(top)
    return out


def start(root: Path) -> threading.Event:
    """Clean now and then daily, off the event loop and off its thread pool: a
    slow disk must not delay startup, a request or shutdown. Set the event to
    stop."""
    stop = threading.Event()

    def loop() -> None:
        while True:
            try:
                done = clean(root)
                if any(done.values()):
                    log.info("app run folders cleaned: %s", done)
            except Exception:  # noqa: BLE001 — housekeeping never hurts the app
                log.warning("app run folders not cleaned", exc_info=True)
            if stop.wait(EVERY_SECS):
                return

    threading.Thread(target=loop, name="app-run-cleanup", daemon=True).start()
    return stop
