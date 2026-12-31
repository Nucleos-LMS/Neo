"""Root's half of taking a key away from a service app (neo-app-keys.service).

Neo's account files an app's name in a folder of its own; root restarts that app,
or clears the stored copy of its key when it is down. Nothing else can be asked:
a file's NAME is all that is read, never what is in it or what it points to. The
name must be one an app can have, and both of its units must be root's own files.
The rest of what is here goes unread. A name that cannot be removed is told and left
out, so that it does not hold up the others.

A unit from an older Neo names the key file itself, and would read it again at the
start: root first has it read the app's link (neo/domain/app_cred_unit.py).

Run from the signed release, as root, with ``python -I``. Standard library only.
"""
from __future__ import annotations

import importlib.util
import os
import pwd
import re
import stat
import subprocess
import sys
from pathlib import Path

UNITS = "/etc/systemd/system"
NAME = re.compile(r"[a-z][a-z0-9_]{1,40}")
MOST = 200


def _root_owned_file(path: str) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_uid == 0


def requested(folder: str, owner: int, stuck: list[str] | None = None) -> list[str]:
    """The names filed, each taken away before it is acted on: one filed while this
    runs starts it again. STUCK gets those that could not be. The folder must be the
    account's own: in its data folder it could rename one of root's into this place."""
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return []
    try:
        if os.fstat(fd).st_uid != owner:
            raise SystemExit(f"{folder} does not belong to Neo's account; nothing was done")
        names, gone = [], []
        with os.scandir(fd) as entries:
            for e in entries:
                if len(names) >= MOST:
                    break
                names.append(e.name)
        for n in names:
            try:
                try:
                    os.unlink(n, dir_fd=fd)
                except IsADirectoryError:
                    os.rmdir(n, dir_fd=fd)
            except FileNotFoundError:
                pass                    # Neo took it back
            except OSError as e:
                print(f"{n[:60]!r}: NOT taken: {e.strerror}", file=sys.stderr)
                if stuck is not None:
                    stuck.append(n)
                continue
            gone.append(n)
        return sorted(n for n in gone if NAME.fullmatch(n))
    finally:
        os.close(fd)


def read_the_link(slug: str, user: str, *, units: str = UNITS, run=subprocess.run) -> None:
    """With the code next to this file, which is the signed release's."""
    at = Path(__file__).resolve().parents[1] / "domain" / "app_cred_unit.py"
    spec = importlib.util.spec_from_file_location("app_cred_unit", at)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    tool.upgrade(Path(units), user, only=slug)
    # Also when nothing changed now: an earlier run may have stopped before this.
    r = run(["systemctl", "daemon-reload"], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise OSError("systemd did not read the units again")


def act(slug: str, *, units: str = UNITS, run=subprocess.run) -> str:
    app, cred = f"neo-app-{slug}.service", f"neo-app-{slug}-cred.service"
    if not (_root_owned_file(f"{units}/{app}") and _root_owned_file(f"{units}/{cred}")):
        return f"{slug!r}: not an installed app with a stored key"

    def systemctl(*args: str):
        return run(["systemctl", *args], capture_output=True, text=True, timeout=30)

    state = systemctl("show", "-p", "ActiveState", "--value", app).stdout.strip()
    if state not in ("inactive", "failed"):
        r = systemctl("--no-block", "try-restart", app)
        return f"{app}: restarted" if r.returncode == 0 else f"{app}: NOT restarted: {r.stderr.strip()[:200]}"
    systemctl("reset-failed", cred)             # a failed unit cannot be cleaned
    r = systemctl("clean", "--what=runtime", cred)
    return f"{app}: stored key cleared" if r.returncode == 0 else f"{app}: stored key NOT cleared: {r.stderr.strip()[:200]}"


def main(argv: list[str]) -> int:
    folder, user = argv
    if os.geteuid() != 0:
        print("run as root", file=sys.stderr)
        return 3
    stuck: list[str] = []
    todo = requested(folder, pwd.getpwnam(user).pw_uid, stuck)
    bad = bool(stuck)
    for slug in todo:
        try:
            read_the_link(slug, user)
            said = act(slug)
        except (OSError, ValueError, LookupError, subprocess.SubprocessError) as e:
            said = f"{slug}: NOT done: {type(e).__name__}"
        bad = bad or "NOT" in said
        print(said, flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
