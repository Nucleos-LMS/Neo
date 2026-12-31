#!/usr/bin/env python3
"""Put back the copy that "Removing Neo", step 3 of docs/SELF-HOST.md, makes by hand.

    sudo neo-setup restore-backup <folder>            # shows the plan, changes nothing
    sudo neo-setup restore-backup <folder> --apply

Neo must be installed (this runs from the release) and stopped. Everything is
copied next to where it goes first; only then are the folders swapped, by rename.
What was there is moved aside as ``<folder>.before-restore-<time>``, never deleted,
and goes back if a step fails. The backup itself is only read.

Not the same as ``neo-setup restore``, which takes over a box from before the
packaged install.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:        # ``python -I`` leaves it out
    sys.path.insert(0, _HERE)
import neo_restore as NR  # noqa: E402
import neo_update as U  # noqa: E402

RestoreError = NR.RestoreError
STATE_ROOT = Path("/var/lib")    # systemd's, where the apps' own data is  # install-path-ok: systemd's folder
APP_DIR = re.compile(r"neo-app-[A-Za-z0-9_-]+")
# These say where this server's Neo lives, how it is reached and how it runs
# its turns: the server's own, also when the backup is from another one.
SERVER_KEYS = NR.LAYOUT_KEYS | {
    "ECHO_PUBLIC_BASE", "VULCAN_PUBLIC_URL", "ECHO_PUBLIC_ORIGIN", "ECHO_WEB_URL", "VULCAN_ENV",
    "VULCAN_MULTI_USER", "NEO_TURN_USERS", "NEO_APP_RUN_USER", "NEO_DESKTOP_FEED_URL"}
# The database names places in these, so they must be the same on both.
SAME_PLACE = ("NEO_DATA", "NEO_CREDS_DIR", "NEO_STATE_DB", "WORKSPACE_BASE", "NEO_APPS_ROOT",
              "NEO_APP_SERVICE_ROOT")
# Requests to root's updater and its locks: an old one must not run again.
STALE = ("update-request.json", "update.lock", "os-lane.lock", "os-lane/request.json")

# Run as the service user. Mail and texts that were waiting when the copy was
# made may have gone out since, so none goes out by itself.
_HOLD_SENDS = """
import sqlite3, sys, time
from contextlib import closing
from pathlib import Path
n = 0
for db, sql in ((sys.argv[1], "UPDATE scheduled_draft_sends SET status='canceled' WHERE status='pending' AND send_at <= %d" % time.time()),
                (sys.argv[1], "UPDATE pending_email_sends SET status='pending', resolved_at=NULL, resolved_by=NULL WHERE status='approved' AND sent_at IS NULL"),
                (sys.argv[2], "UPDATE outbox SET status='failed', error='not sent: Neo was restored from a backup' WHERE status='pending'")):
    if Path(db).is_file():
        with closing(sqlite3.connect(db, timeout=30)) as c, c:
            table = sql.split()[1]
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                n += c.execute(sql).rowcount
print(n)
"""


def _plain_dir(p: Path) -> bool:
    return p.is_dir() and not p.is_symlink()


def _version(data: Path) -> str:
    """The Neo version that last ran on this data, "" when it does not say."""
    try:
        st = json.loads(U.read_plain(data / "update-status.json"))
        v = str(st.get("current_version") or "")
    except (OSError, ValueError, AttributeError):
        return ""
    return v if U.VERSION_RE.match(v) else ""


def check_backup(b: Path) -> None:
    """A whole copy, and one nobody but its owner could have changed."""
    if b.is_symlink() or not b.is_dir():
        raise RestoreError(f"{b} is not a backup folder")
    st = b.stat()
    if st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise RestoreError(f"others can open or change {b}. If you trust what is in it, make it root's own:"
                           f"\n  sudo chown root:root {shlex.quote(str(b))} && sudo chmod 700 {shlex.quote(str(b))}")
    for d in ("data", "etc"):
        if not _plain_dir(b / d):
            raise RestoreError(f"{b} has no {d} folder, so it is not a whole by-hand backup")
    for f in ("data/state.db", "etc/neo.env"):
        try:
            whole = stat.S_ISREG((b / f).lstat().st_mode) and (b / f).stat().st_size > 0
        except OSError:
            whole = False
        if not whole:
            raise RestoreError(f"{b} has no usable {f}, so it is not a whole by-hand backup")


def check_target(t: NR.Target) -> None:
    for p in (t.data, t.etc):
        if not _plain_dir(p):
            raise RestoreError(f"{p} is a link or is missing. This command only swaps real folders; "
                               "install Neo first, or put the copy back by hand")
    mounts = [ln.split()[1].encode().decode("unicode_escape")
              for ln in Path("/proc/self/mounts").read_text().splitlines()]
    for m in map(Path, mounts):
        if m in (t.data, t.etc) or t.data in m.parents or t.etc in m.parents:
            raise RestoreError(f"{m} is a disk of its own, which cannot be swapped; "
                               "unmount it first, or put the copy back by hand")
    if t.data not in t.db_dest("state.db").parents:
        raise RestoreError(f"this Neo keeps its database outside {t.data}; put the copy back by hand")


def merge_env(old: str, installed: str) -> tuple[str, list[str]]:
    """(the settings file to write, the names left out): the backup's settings,
    but this server's own where it is about the server. Never says a value."""
    unclear: set = set()
    theirs, ours = NR.parse_env(old, unclear), NR.parse_env(installed)
    take, left = {}, sorted(unclear)
    for k, v in theirs.items():
        if k in SERVER_KEYS or k == "NEO_FEED_URL":
            continue
        text = NR.env_text(v)
        if ours.get(k) == v:
            continue
        if text is None or NR.RUN_KEYS.match(k):
            left.append(k)
        else:
            take[k] = text
    out = []
    for line in installed.rstrip("\n").split("\n"):
        k = line.split("=", 1)[0].strip().removeprefix("export ").strip()
        if "=" in line and k in take:
            continue
        out.append(line)
    out += [f"{k}={v}" for k, v in take.items()]
    return "\n".join(out) + "\n", sorted(left)


def _size(p: Path) -> int:
    n = 0
    for d, dirs, files in os.walk(p):
        for f in (*dirs, *files):
            with contextlib.suppress(OSError):
                n += os.lstat(os.path.join(d, f)).st_blocks * 512
    return n


def _app_dirs(b: Path) -> list[tuple[Path, Path]]:
    """(copy, where it goes) for the data the apps saved themselves."""
    out = []
    for part, root in (("apps", STATE_ROOT), ("private-apps", STATE_ROOT / "private")):
        if _plain_dir(b / part):
            out += [(p, root / p.name) for p in sorted((b / part).iterdir())
                    if APP_DIR.fullmatch(p.name) and _plain_dir(p)]
    return out


def _copy(src: Path, dst: Path) -> None:
    r = subprocess.run(["cp", "-a", "--", str(src), str(dst)], capture_output=True, text=True,
                       env={**os.environ, "LC_ALL": "C"})
    if r.returncode != 0:
        raise RestoreError(f"could not copy {src}: {r.stderr.strip()[-300:]}")


def _drop(p: Path) -> None:
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    elif os.path.lexists(p):
        p.unlink()


class HalfDone(RestoreError):
    """Something was swapped and could not be swapped back."""


def _hand_over(tree: Path, target: NR.Target) -> None:
    """Give the tree to this server's service user. Numbers in the copy may be
    somebody else's here, so only root's and Neo's own accounts keep theirs."""
    ids = NR._owner_uid(target.service_user)
    if os.geteuid() != 0 or ids is None:
        return
    uid, gid = ids
    prefix = NR._read_kv(target.etc / "neo.env").get("NEO_TURN_USER_PREFIX") or "neo-turn-"
    known = {0, uid} | {p.pw_uid for p in pwd.getpwall() if p.pw_name.startswith(prefix)}
    same_server = (tree / "state.db").lstat().st_uid == uid
    for d, dirs, files in os.walk(tree):
        for p in (d, *(os.path.join(d, n) for n in (*dirs, *files))):
            st = os.lstat(p)
            keep = st.st_uid == 0 or (same_server and st.st_uid in known)
            if keep and (same_server or st.st_gid == 0):
                continue
            os.chown(p, st.st_uid if keep else uid, gid, follow_symlinks=False)
            if not stat.S_ISLNK(st.st_mode):
                for a in ("system.posix_acl_access", "system.posix_acl_default"):
                    with contextlib.suppress(OSError):    # it names accounts of the other server
                        os.removexattr(p, a, follow_symlinks=False)


def hold_sends(t: NR.Target) -> int:
    cmd = [sys.executable, "-I", "-c", _HOLD_SENDS, str(t.db_dest("state.db")), str(t.data / "imessage.db")]
    if os.geteuid() == 0:
        cmd = ["runuser", "-u", t.service_user, "--"] + cmd
    r = subprocess.run(cmd, cwd="/", capture_output=True, text=True, timeout=600,
                       stdin=subprocess.DEVNULL, start_new_session=True)
    if r.returncode != 0:
        raise RestoreError(f"could not hold back waiting mail: {r.stderr.strip()[-300:]}")
    return int(r.stdout.strip() or 0)


def _refuse_if_running(t: NR.Target, units_active: Callable[[], list]) -> None:
    active = units_active()
    if active:
        raise RestoreError("Neo is running: " + " ".join(active)
                           + "\n  stop it first:  sudo systemctl stop 'neo-*'"
                           + "\n  then run this again, and afterwards:  sudo systemctl start " + " ".join(active))
    ids = NR._owner_uid(t.service_user)
    if os.geteuid() == 0:
        if not ids or not ids[0]:
            raise RestoreError(f"there is no user {t.service_user!r} for Neo on this server; install Neo first")
        left = NR.left_running(ids[0])
        if left:
            raise RestoreError(f"{t.service_user} still has programs running: {', '.join(left[:10])}"
                               f"\n  end them first:  sudo pkill -u {t.service_user}\n  then run this again")


def apply(b: Path, t: NR.Target, env: str, *, units_active: Callable[[], list],
          migrate: Callable[[NR.Target], list], stamp: str) -> tuple[list[tuple[Path, Path]], int]:
    """Copy, swap, bring the database up to date. Returns ([(place, old one)], sends held)."""
    web = U.Layout(root=str(t.code.parent), data=str(t.data), etc=str(t.etc)).web_root
    apps = _app_dirs(b)
    if apps:
        (STATE_ROOT / "private").mkdir(mode=0o700, exist_ok=True)
    stages: list[Path] = []
    swapped: list[tuple[Path, Optional[Path]]] = []

    def stage(dest: Path) -> Path:
        """A private folder on the same disk, so the last step is only a rename."""
        s = Path(tempfile.mkdtemp(prefix=f"{dest.name}.restoring-", dir=dest.parent))
        stages.append(s)
        return s / "new"

    try:
        data = stage(t.data)
        _copy(b / "data", data)
        for name in STALE:
            _drop(data / name)
        # The web pages and the update record belong to the release installed here.
        own = [t.data / "update-status.json"] + ([web] if t.data in web.parents else [])
        for p in own:
            new = data / p.relative_to(t.data)
            if os.path.lexists(p):
                if new.parent.resolve() != (data.resolve() / p.relative_to(t.data)).parent:
                    raise RestoreError(f"the backup has a link where {p} goes")
                _drop(new)
                new.parent.mkdir(parents=True, exist_ok=True)
                _copy(p, new)
        _hand_over(data, t)
        etc = stage(t.etc)
        _copy(t.etc, etc)
        st = (t.etc / "neo.env").stat()
        for p in sorted((b / "etc").iterdir()):
            if not os.path.lexists(etc / p.name):
                _copy(p, etc / p.name)
                for q in (etc / p.name, *(etc / p.name).rglob("*")):
                    if os.lstat(q).st_gid not in (0, st.st_gid):
                        os.chown(q, -1, st.st_gid, follow_symlinks=False)
        _drop(etc / "neo.env")
        fd = os.open(etc / "neo.env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(env)
            os.fchown(f.fileno(), st.st_uid, st.st_gid)
            os.fchmod(f.fileno(), stat.S_IMODE(st.st_mode))
        moves = [(data, t.data), (etc, t.etc)]
        for src, dest in apps:
            new = stage(dest)
            _copy(src, new)
            moves.append((new, dest))
        _refuse_if_running(t, units_active)      # the copying may have taken long
        for new, dest in moves:
            aside = dest.with_name(f"{dest.name}.before-restore-{stamp}")
            if os.path.lexists(dest):
                os.rename(dest, aside)
                swapped.append((dest, aside))
            else:
                swapped.append((dest, None))
            os.rename(new, dest)
        migrate(t)
        return [(d, a) for d, a in swapped if a], hold_sends(t)
    except BaseException:
        try:
            for dest, aside in reversed(swapped):
                _drop(dest)
                if aside:
                    os.rename(aside, dest)
        except OSError as e:
            raise HalfDone(f"it failed, and putting the old folders back failed too ({e}). Nothing is lost. For each "
                           "of these, move the old folder back to its place before you start Neo:\n  "
                           + "\n  ".join(f"{x} -> {d}" for d, x in swapped if x and os.path.lexists(x))) from e
        raise
    finally:
        for s in stages:
            shutil.rmtree(s, ignore_errors=True)


def main(argv: Optional[list[str]] = None, *, units_active: Callable[[], list] = NR.neo_units_active,
         migrate: Callable[[NR.Target], list] = NR.run_migrations, out=None) -> int:
    out = out or sys.stdout
    ap = argparse.ArgumentParser(prog="neo-setup restore-backup", description=__doc__.split("\n\n")[0])
    ap.add_argument("folder", type=Path, help="the folder the backup step printed after COPIED to")
    ap.add_argument("--apply", action="store_true", help="put it back (default: only show the plan)")
    a = ap.parse_args(argv)
    say = lambda s="": print(s, file=out)  # noqa: E731
    try:
        if os.geteuid() != 0 and not os.environ.get("NEO_RESTORE_ALLOW_NONROOT"):
            raise RestoreError("run this as root (sudo neo-setup restore-backup ...)")
        b, t = Path(os.path.abspath(a.folder)), NR.Target.resolve()
        check_backup(b)
        check_target(t)
        if any(p == b or p in b.parents for p in (t.data, t.etc)):
            raise RestoreError(f"{b} is inside the folder it would replace; move it out first")
        old = (b / "etc/neo.env").read_text(errors="replace")
        was, now = NR.parse_env(old), NR._read_kv(t.etc / "neo.env")
        for k in SAME_PLACE:
            if was.get(k) and now.get(k) and os.path.normpath(was[k]) != os.path.normpath(now[k]):
                raise RestoreError(f"the backup had {k} at {was[k]} and this Neo has it at {now[k]}. "
                                   "Install Neo with the same folders, then run this again")
        have = str((U.read_manifest(t.code.resolve()) or {}).get("version") or "")
        had = _version(b / "data")
        if have and had and U.version_key(had) > U.version_key(have):
            raise RestoreError(f"the backup is from Neo {had}, newer than the {have} installed here. "
                               "Update Neo first, then run this again")
        env, left = merge_env(old, (t.etc / "neo.env").read_text(errors="replace"))
        apps = _app_dirs(b)
        need: dict[int, list] = {}
        for src, dest in ((b / "data", t.data), (b / "etc", t.etc), *apps):
            up = next(p for p in dest.parents if p.is_dir())
            need.setdefault(up.stat().st_dev, [up, 0])[1] += _size(src)
        for up, n in need.values():
            U._need_space(up, n)
        say(f"Backup {b}" + (f", from Neo {had}" if had else ""))
        for dest in (t.data, t.etc, *(d for _s, d in apps)):
            say(f"  puts back {dest}")
        if left:
            say("  not taken over from the old settings file, set these again yourself if you need them: "
                + ", ".join(left))
        say("  People, passwords and permissions become what they were on the day of the copy.")
        if not a.apply:
            say("Nothing was changed. To do it:  sudo neo-setup restore-backup "
                f"{shlex.quote(str(b))} --apply")
            return 0
        _refuse_if_running(t, units_active)
        aside, held = apply(b, t, env, units_active=units_active, migrate=migrate,
                            stamp=time.strftime("%Y%m%d-%H%M%S"))
    except (RestoreError, U.UpdateError, OSError, subprocess.SubprocessError) as e:
        print(f"neo-setup restore-backup: {e}" + ("" if isinstance(e, HalfDone) else "\nNothing was changed."),
              file=sys.stderr)
        return 1
    say("RESTORED. What was there before is kept; delete it when all is well:")
    for _d, p in aside:
        say(f"  {p}")
    if held:
        say(f"{held} waiting messages were held back, because they may have gone out since the copy was made.")
    say("Next: restart the server (sudo reboot), which starts Neo. Scheduled jobs of Neo's accounts are in "
        "/root/neo-cron-<account>;\nput one back with:  sudo crontab -u <account> /root/neo-cron-<account>"  # install-path-ok: root's own folder
        "\nOn a new server, start each app again from its page: its service is not in the copy.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
