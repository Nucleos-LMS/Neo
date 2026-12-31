"""Bring what an older Neo wrote for its service apps up to this release.

Three things of an app are written once, when it is installed, and stay as they were:

  * the unit of its way out (neo-app-<slug>-egress.service). One from before
    neo/core/net_reach.py does not mount that file, and then the way out checks
    addresses by an older, narrower rule;
  * the process of that unit: it goes on with the code it was started with;
  * its part of nginx's settings, which took more than a token for the token.

Only root can change them, so the updater runs this file as root, on every run, from
the signed release. It changes the one line that is out of date and never builds a unit
from Neo's records, which Neo's own account can write. What it could not do goes to
stderr, one line each, and from there to Settings > Updates.

Standard library only, and it imports nothing of Neo.

    python3 -I app_units_upgrade.py [systemd folder] [nginx file]
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

NGINX_CONF = "/etc/nginx/conf.d/echo-managed.conf"      # app_service.NGINX_CONF
PROC = Path("/proc")
_EGRESS = re.compile(r"neo-app-[a-z][a-z0-9_]{1,40}-egress\.service")
_PROXY = re.compile(r"BindReadOnlyPaths=(/[^\s:]+)/neo/domain/app_egress_proxy\.py:"
                    r"(/[^\s:]+)/egress_proxy\.py")
_TOKEN = re.compile(r"(\(\?<echo_token[23]?>)\[\^/\]\+\)")


def _say(what: str, why: object) -> None:
    print(f"{what}: {' '.join(str(why).split())[:300]}", file=sys.stderr)


def _write(dest: Path, body: str, before: str) -> None:
    was = dest.stat()
    tmp = dest.with_name(f".{dest.name}.neo-tmp")
    tmp.write_text(body)
    os.chmod(tmp, was.st_mode & 0o777)
    # Its date stays: app_leftovers tells by it whose app wrote the unit.
    os.utime(tmp, ns=(was.st_atime_ns, was.st_mtime_ns))
    os.chown(tmp, was.st_uid, was.st_gid)
    if dest.read_text() != before:
        tmp.unlink()
        raise ValueError("it was changed meanwhile")
    os.replace(tmp, dest)


def _mounts(body: str) -> tuple[str, str]:
    """(the line that mounts the way out's code, the one for its address check)."""
    found = [m for m in map(_PROXY.fullmatch, body.split("\n")) if m]
    if len(found) != 1:
        raise ValueError("not a unit Neo wrote")
    src, at = found[0].groups()
    return found[0][0], f"BindReadOnlyPaths={src}/neo/core/net_reach.py:{at}/net_reach.py"


def units(systemd_dir: Path) -> list[Path]:
    return [f for f in sorted(systemd_dir.glob("neo-app-*-egress.service"))
            if _EGRESS.fullmatch(f.name)]


def add_check(systemd_dir: Path) -> list[str]:
    """Give each older unit the line that mounts the address check. Returns their names."""
    changed = []
    for f in units(systemd_dir):
        try:
            if f.is_symlink():
                raise ValueError("it is a link")
            before = f.read_text()
            proxy, check = _mounts(before)
            if check in before.split("\n"):
                continue
            src = check.split("=", 1)[1].split(":")[0]
            if not os.path.isfile(src):         # the unit would not start with it
                raise ValueError(f"{src} is missing")
            _write(f, before.replace(proxy, f"{proxy}\n{check}"), before)
            changed.append(f.name)
        except (OSError, ValueError) as e:
            _say(f"{f.name} keeps its older address check", e)
    return changed


def _systemctl(*args: str) -> str:
    r = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise OSError((r.stderr or r.stdout).strip() or f"systemctl gave {r.returncode}")
    return r.stdout.strip()


def _outdated(pid: str, body: str) -> bool:
    """Whether the process has other code mounted than the unit now names. What it has
    mounted is what it was started with, also after an update replaced the file."""
    for line in _mounts(body):
        if line not in body.split("\n"):        # add_check could not, and has told why
            continue
        src, dest = line.split("=", 1)[1].split(":")
        try:
            has = (PROC / pid / "root" / dest.lstrip("/")).read_bytes()
        except FileNotFoundError:
            if not (PROC / pid).exists():
                return False                    # it ended: the next start is a new one
            return True
        if has != Path(src).read_bytes():
            return True
    return False


def restart_outdated(systemd_dir: Path) -> list[str]:
    """Start each running way out again that runs older code. Its app starts again with
    it: a few seconds, once per change of these two files. Returns their names."""
    done = []
    for f in units(systemd_dir):
        try:
            pid = _systemctl("show", "-p", "MainPID", "--value", f.name)
            if pid in ("", "0") or not pid.isdigit() or not _outdated(pid, f.read_text()):
                continue
            _systemctl("try-restart", f.name)
            done.append(f.name)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            _say(f"{f.name} still runs its older address check", e)
    return done


def nginx_token(conf: Path) -> bool:
    """The token in an app's address is a token and nothing more. True when it changed.
    Back to how it was when nginx refuses the file or the reload, so the next run tries again."""
    try:
        before = conf.read_text()
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as e:
        _say(f"{conf} was not checked", e)
        return False
    after = _TOKEN.sub(r"\1[A-Za-z0-9_.-]+)", before)
    # There from before the write until nginx has read it: a run that was stopped in
    # between is finished by the next one.
    pending = conf.with_name(f".{conf.name}.neo-pending")
    if after == before and not pending.exists():
        return False
    try:
        if conf.is_symlink():
            raise ValueError("it is a link")
        nginx = shutil.which("nginx") or "/usr/sbin/nginx"
        pending.touch()
        _write(conf, after, before)
        try:
            r = subprocess.run([nginx, "-t"], capture_output=True, text=True, timeout=60)
            if r.returncode != 0:
                raise ValueError(r.stderr.strip()[-250:] or "nginx refused it")
            _systemctl("reload", "nginx")
            pending.unlink()
        except BaseException:
            _write(conf, before, after)
            raise
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        _say(f"{conf} keeps its older rule for app addresses", e)
        return False
    return True


def main(systemd_dir: str = "/etc/systemd/system", conf: str = NGINX_CONF) -> None:
    changed = add_check(Path(systemd_dir))
    try:
        if changed or "yes" in _systemctl("show", "-p", "NeedDaemonReload", "--value",
                                          "neo-app-*.service").split():
            _systemctl("daemon-reload")
    except (OSError, subprocess.SubprocessError) as e:
        _say("systemd did not read the units of apps again", e)
    changed += [f"{n} restarted" for n in restart_outdated(Path(systemd_dir))]
    if nginx_token(Path(conf)):
        changed.append(conf)
    print("\n".join(changed))


if __name__ == "__main__":
    main(*sys.argv[1:3])
