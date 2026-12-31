#!/usr/bin/env python3
"""ROOT, one command: install (or refresh) the launcher that lets a non-root
neo-web run stored apps in their sandbox. Idempotent.

NEVER run this file, as root, from the release it came in. A local change can
put its own text there, so "root owns it" does not mean "a person read it".
Copy it and app_launcher_root.py into a fresh root-only directory, check the
COPIES against checksums you got from whoever reviewed them, and run the copy.
One line does all three, and nothing the service user can change is read after
the check:

    sudo sh -ec 'umask 077; d=$(mktemp -d /root/neo-launcher.XXXXXX)  # install-path-ok: root-only temp folder
      trap "rm -rf $d" EXIT
      cp RELEASE/tools/app_launcher_install.py RELEASE/tools/app_launcher_root.py $d/
      printf "%s  %s\n" INSTALLER_SHA256 $d/app_launcher_install.py \
        LAUNCHER_SHA256 $d/app_launcher_root.py | sha256sum -c --strict
      python3 -I $d/app_launcher_install.py --release RELEASE --launcher-sha256 LAUNCHER_SHA256'

The same line with --uninstall added at the end removes it. It refuses to run
from anywhere other users can look into, and refuses a launcher whose checksum
is not the one given.

    python3 -I app_launcher_install.py --release RELEASE --print    # any user, changes nothing

What lands where, and nothing else:
  /usr/local/lib/neo-app-launcher/neo_app_launcher   root:root 0755, a COPY of
                                   app_launcher_root.py
  /usr/local/lib/neo-app-launcher/config.json        root:root 0644, this
                                   install's paths and users, no secrets
  /etc/sudoers.d/neo-app-launcher  root:root 0440, one line: the service user
                                   may run that one file as root, no password
  three system users, neo-apps-1 to neo-apps-3: no login, no home, one group
                                   each. Every running script has one to itself

No service is added, changed or restarted. No grant for systemd-run, systemctl
or tee.

After a release that changes the launcher, do it again with the new checksums
(Neo's log says when the installed copy differs from the release's).

Options: --hide PATH      also hide PATH from app scripts (repeatable)
         --apps-user NAME the sandbox users are NAME-1 to NAME-3
         --without NAME   leave out one optional hardening step, when
                          app_launcher_check.py says it stops the browser
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import re
import subprocess
import sys
import types

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.realpath(__file__))
SOURCE = os.path.join(HERE, "app_launcher_root.py")
SUDOERS = "/etc/sudoers.d/neo-app-launcher"  # install-path-ok: fixed OS sudoers dir
VISUDO = "/usr/sbin/visudo"
USERADD, USERDEL = "/usr/sbin/useradd", "/usr/sbin/userdel"
POOL = 3                       # app runs at once; each may use 2 GB and 2 CPUs
MARK = "Neo app sandbox"       # on the users this file made; no others are removed
# The only settings ever taken from the layout or the env file: locations and
# two user names. Nothing else in the env file is kept or printed.
KEYS = ("NEO_HOME", "NEO_DATA", "NEO_ENV_FILE", "NEO_USER", "NEO_PYTHON", "NEO_CREDS_DIR",
        "PLAYWRIGHT_BROWSERS_PATH", "NEO_STATE_DB", "NEO_STORAGE_DB", "WORKSPACE_BASE",
        "NEO_JOBS_DIR", "NEO_APP_RUN_USER", "NEO_APP_RUNS", "ECHO_APP_RUNS")


class Stop(Exception):
    pass


def own_files_ok(path: str, owner: int = 0) -> bool:
    """Asked before any of the release's code is loaded: ``path`` (already a
    real path) and everything above it is ``owner``'s alone to change."""
    while True:
        st = os.lstat(path)
        if st.st_uid != owner or st.st_mode & 0o022 or os.path.islink(path):
            return False
        if path == "/":
            return True
        path = os.path.dirname(path)


def load_launcher(source: bytes):
    """The launcher as a module, from exactly these bytes."""
    mod = types.ModuleType("neo_app_launcher")
    exec(compile(source, "app_launcher_root.py", "exec"), mod.__dict__)
    return mod


def private_copy_ok(here: str, owner: int = 0) -> bool:
    """Is this the checked copy, in a directory only ``owner`` can enter?"""
    return not os.lstat(here).st_mode & 0o077 and all(
        own_files_ok(os.path.join(here, n), owner)
        for n in ("app_launcher_install.py", "app_launcher_root.py"))


def read_keys(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            k, eq, v = line.strip().partition("=")
            k = k.removeprefix("export ").strip()
            if eq and k in KEYS:
                out[k] = v.strip().strip("\"'")
    return out


def render_config(L, conf: dict[str, str], hide=(), apps_user: str | None = None,
                  without=()) -> dict:
    """The launcher's config from layout/env values: the same defaults as
    neo/core/paths.py, the same hide list as app_runner.secret_hiding_props."""
    home, data = conf.get("NEO_HOME", ""), conf.get("NEO_DATA", "")
    if not home or not data:
        raise Stop("the install's .neo-layout must name NEO_HOME and NEO_DATA")
    # The launcher follows no link to the data directory, so record the real path.
    real = os.path.realpath(data)
    default_runs = data.rstrip("/") + "/app-runs"
    for k in ("NEO_APP_RUNS", "ECHO_APP_RUNS"):
        if conf.get(k) and conf[k].rstrip("/") != default_runs:
            raise Stop(f"{k} moves the run directory; the launcher only serves <data>/app-runs")
    if conf.get("NEO_APP_RUN_USER") and not apps_user:
        apps_user = conf["NEO_APP_RUN_USER"]
    python = conf.get("NEO_PYTHON") or home + "/.venv/bin/python"
    browsers = conf.get("PLAYWRIGHT_BROWSERS_PATH")
    if not browsers:
        raise Stop("the install's .neo-layout must name PLAYWRIGHT_BROWSERS_PATH")
    venv = os.path.dirname(os.path.dirname(python))
    harness = home + "/neo/domain/app_harness.py"
    cands = [conf.get("NEO_ENV_FILE") or data + "/neo.env", home + "/.env",
             conf.get("NEO_CREDS_DIR") or data + "/credentials",
             conf.get("NEO_STATE_DB") or data + "/state.db",
             conf.get("NEO_STORAGE_DB") or data + "/storage.db",
             conf.get("WORKSPACE_BASE") or data + "/workspaces",
             data + "/web-data", data + "/voice", conf.get("NEO_JOBS_DIR") or data + "/jobs",
             *hide]
    keep = [real + "/app-runs", venv, browsers, harness]
    out: list[str] = []
    for c in cands:
        if c == data or c.startswith(data.rstrip("/") + "/"):
            c = real + c[len(data.rstrip("/")):]
        if any(k == c or k.startswith(c + "/") for k in keep):
            if c in hide:
                raise Stop(f"--hide {c} would hide something every run needs")
            continue
        if c not in out:
            out.append(c)
    cfg = {"data": real, "service_user": conf.get("NEO_USER") or "neo",
           "apps_users": [f"{apps_user or 'neo-apps'}-{i}" for i in range(1, POOL + 1)],
           "venv": venv, "python": python, "harness": harness, "browsers": browsers,
           "hide": out, "without": sorted(set(without))}
    return L.check_config(cfg)


def render_sudoers(L, user: str) -> str:
    if not L.USER_RE.fullmatch(user):
        raise Stop("bad service user name")
    return ("# Installed by tools/app_launcher_install.py. The launcher checks its own input.\n"
            f"{user} ALL=(root) NOPASSWD: {L.BASE}/neo_app_launcher\n")


def gather(L, release: str) -> tuple[dict[str, str], str]:
    layout = os.path.join(release, ".neo-layout")
    if not os.path.isfile(layout):
        raise Stop(f"no {layout}: --release must be an installed Neo")
    if os.geteuid() == 0:
        L.trusted_path(layout)
    conf = read_keys(layout)
    env = conf.get("NEO_ENV_FILE") or conf.get("NEO_DATA", "") + "/neo.env"
    if os.geteuid() != 0:
        return conf, "not root: location overrides in the env file were not looked at"
    if not os.path.isfile(env):
        return conf, ""
    try:
        L.trusted_path(env)
    except L.Refused:
        return conf, ("the env file is not root-only, so it was not read. If it moves a "
                      "database, workspace or jobs directory, pass each with --hide")
    conf.update({k: v for k, v in read_keys(env).items() if v})
    return conf, ""


def put(path: str, content: bytes, mode: int) -> None:
    """Write beside, then rename. sudo skips files with a dot in the name."""
    d, name = os.path.split(path)
    tmp = os.path.join(d, f".{name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(content)
        os.fchown(f.fileno(), 0, 0)
        os.fchmod(f.fileno(), mode)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def visudo(*args: str) -> bool:
    return subprocess.run([VISUDO, "-c", *args], stdout=subprocess.DEVNULL).returncode == 0


def ensure_users(L, cfg: dict) -> None:
    """Make the sandbox users that are missing. One that exists and is not
    ours could belong to anything, so it is never taken over."""
    for name in cfg["apps_users"]:
        try:
            mine = pwd.getpwnam(name).pw_gecos == MARK
        except KeyError:
            mine = subprocess.run(
                [USERADD, "--system", "--user-group", "--no-create-home",
                 "--home-dir", "/nonexistent", "--shell", "/usr/sbin/nologin",
                 "--comment", MARK, name], stdin=subprocess.DEVNULL).returncode == 0
            if not mine:
                raise Stop(f"could not add the sandbox user {name}") from None
        if not mine:
            raise Stop(f"the user {name} already exists and is not Neo's; "
                       "pick another name with --apps-user")
    L.pool_ids(cfg)


def install(L, cfg: dict, source: bytes) -> None:
    L.user_ids(cfg["service_user"])
    for k in ("venv", "python", "harness", "browsers"):
        L.trusted_path(cfg[k])
    if not visudo():
        raise Stop("this server's sudoers already has an error (visudo -c); fix that first")
    L.trusted_path(os.path.dirname(L.BASE))
    os.makedirs(L.BASE, mode=0o755, exist_ok=True)
    os.chown(L.BASE, 0, 0)
    os.chmod(L.BASE, 0o755)
    target = L.BASE + "/neo_app_launcher"
    # Try the new launcher beside the old one, so a bad one replaces nothing.
    trial = L.BASE + "/launcher.draft"
    put(trial, source, 0o700)
    try:
        r = subprocess.run([trial], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    finally:
        os.unlink(trial)
    if r.returncode != L.EX_REFUSED:
        raise Stop(f"the new launcher did not answer (code {r.returncode}); nothing was changed")
    # Check the sudoers text in the root-only directory before it goes live.
    draft = L.BASE + "/sudoers.draft"
    text = render_sudoers(L, cfg["service_user"]).encode()
    put(draft, text, 0o440)
    try:
        if not visudo("-f", draft):
            raise Stop("the sudoers line did not pass visudo; nothing was granted")
    finally:
        os.unlink(draft)
    ensure_users(L, cfg)
    put(L.CONFIG, (json.dumps(cfg, indent=1) + "\n").encode("ascii"), 0o644)
    put(target, source, 0o755)
    put(SUDOERS, text, 0o440)
    if not visudo():
        os.unlink(SUDOERS)
        raise Stop("sudoers failed its check with the new file, so the file was removed")


def our_users(base: str) -> list[str]:
    return [p.pw_name for p in pwd.getpwall()
            if p.pw_gecos == MARK and re.fullmatch(re.escape(base) + r"-[0-9]+", p.pw_name)]


def uninstall(L, base: str = "neo-apps") -> None:
    """The sudo right goes first: whatever fails later, nothing can start."""
    def drop(path):
        try:
            os.unlink(path)
            print("removed", path)
        except FileNotFoundError:
            pass

    drop(SUDOERS)
    users = our_users(base)
    subprocess.run([L.SYSTEMCTL, "stop", "neo-app-run-*.service"], stdin=subprocess.DEVNULL)
    busy = [u for u in users if not L.end_unit(L.unit_name(u))]
    for p in ("/neo_app_launcher", "/config.json", "/launcher.draft", "/sudoers.draft"):
        drop(L.BASE + p)
    if os.path.isdir(L.BASE):
        os.rmdir(L.BASE)
    if busy:
        raise Stop("a script is still running as " + ", ".join(busy)
                   + "; nothing new can start. Run this again")
    if os.path.isdir(L.MOUNTS):
        for u in sorted(os.listdir(L.MOUNTS)):
            path = os.path.join(L.MOUNTS, u)
            if os.path.isdir(path):
                L.clear_dir(path)
                os.rmdir(path)
            else:
                os.unlink(path)
        os.rmdir(L.MOUNTS)
    for u in users:
        if subprocess.run([USERDEL, u], stdin=subprocess.DEVNULL).returncode != 0:
            raise Stop(f"could not remove the user {u}")
        print("removed user", u)
    if not visudo():
        raise Stop("visudo -c reports an error in another sudoers file")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Install the stored-app launcher (root).")
    ap.add_argument("--release", metavar="PATH", help="the installed Neo to serve")
    ap.add_argument("--launcher-sha256", metavar="HEX",
                    help="checksum of the reviewed app_launcher_root.py")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--print", action="store_true", dest="show",
                    help="show what would be installed; changes nothing")
    ap.add_argument("--hide", action="append", default=[], metavar="PATH")
    ap.add_argument("--apps-user", metavar="NAME")
    ap.add_argument("--without", action="append", default=[], metavar="NAME")
    a = ap.parse_args(argv)
    if not a.show and os.geteuid() != 0:
        print("this needs root and a checked copy; the top of this file has the one "
              "line that does both", file=sys.stderr)
        return 2
    if os.geteuid() == 0 and not private_copy_ok(HERE):
        print("refused: copy the installer and the launcher into a fresh root-only "
              "directory, check the copies, and run them there. The top of this file "
              "has the one line that does it", file=sys.stderr)
        return 1
    with open(SOURCE, "rb") as f:
        source = f.read()
    digest = hashlib.sha256(source).hexdigest()
    if (os.geteuid() == 0 or a.launcher_sha256) and a.launcher_sha256 != digest:
        print("refused: the launcher's checksum is not the one in --launcher-sha256",
              file=sys.stderr)
        return 1
    L = load_launcher(source)
    try:
        if a.uninstall and not a.show:
            uninstall(L, a.apps_user or "neo-apps")
            print("Removed. Stored apps will refuse to run until it is installed again.")
            return 0
        if not a.release:
            raise Stop("--release is missing")
        conf, warning = gather(L, a.release)
        cfg = render_config(L, conf, a.hide, a.apps_user, a.without)
        if a.show:
            print(json.dumps(cfg, indent=1))
            print(render_sudoers(L, cfg["service_user"]), end="")
        else:
            install(L, cfg, source)
            print(f"Installed for {cfg['service_user']}; scripts run as "
                  + ", ".join(cfg["apps_users"]) + ".")
        print("launcher sha256", digest)
        if warning:
            print("note:", warning)
        if not a.show:
            check = os.path.join(conf["NEO_HOME"], "tools", "app_launcher_check.py")
            # Without the terminal: the service user could otherwise read what is typed there.
            print(f"Now check it: sudo setsid -w runuser -u {cfg['service_user']} -- "
                  f"{cfg['python']} {check} </dev/null 2>&1 | cat -v")
        return 0
    except (Stop, L.Refused, OSError) as e:
        print(f"{'not fully removed' if a.uninstall else 'not installed'}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
