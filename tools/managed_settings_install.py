#!/usr/bin/env python3
"""ROOT: the settings file that keeps Neo's send guards on, for every Claude Code
on this server and whoever starts it.

    sudo python3 -I tools/managed_settings_install.py --code-dir <Neo's code folder>
    sudo python3 -I tools/managed_settings_install.py --remove

Claude Code reads /etc/claude-code before any settings of a person or a folder, and
those cannot undo it. The file says that hooks are on and names the two guards that
ask before a mail or a shared post, except in a Claude that root itself runs. It is a drop-in of its own: a
managed-settings.json that an administrator wrote is left alone.

It is not the wall. A turn has a shell and does not need Claude to send; what stops
it there is that its account can read no key (neo/core/turn_user.py).

Standard library only, and it imports nothing of Neo: root runs a private copy.
"""
import argparse
import json
import os
import stat
import sys
import tempfile

DIR = "/etc/claude-code/managed-settings.d"
NAME = "50-neo-send-guards.json"
HOOKLESS_ENV = ("CLAUDE_CODE_SAFE_MODE", "CLAUDE_CODE_SIMPLE")


def settings(code_dir: str) -> dict:
    with open(os.path.join(code_dir, "neo/core/hooks/settings.example.json"), encoding="utf-8") as f:
        hooks = json.load(f)["hooks"]
    for entry in (e for entries in hooks.values() for e in entries):
        for h in entry["hooks"]:
            # Root skips the guards: the service can write Neo's code, so root must not run it.
            h["command"] = ("[ \"$(/usr/bin/id -u)\" = 0 ] && exit 0; "
                            + h["command"].replace("<code dir>", code_dir))
    return {"disableAllHooks": False, "env": dict.fromkeys(HOOKLESS_ENV, ""), "hooks": hooks}


def _own_dir(path: str, owner: int) -> None:
    """PATH is a real folder of OWNER that nobody else can write. Made if missing."""
    try:
        os.mkdir(path, 0o755)
        os.chmod(path, 0o755)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022:
        raise SystemExit(f"{path} is a link, or somebody other than root can change it: not touched")


def main(argv=None, *, owner: int = 0) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--code-dir")
    ap.add_argument("--dir", default=DIR)
    ap.add_argument("--remove", action="store_true")
    a = ap.parse_args(argv)
    if os.geteuid() != owner:
        raise SystemExit("run as root")
    dest = os.path.join(a.dir, NAME)
    if a.remove:
        try:
            os.unlink(dest)
        except FileNotFoundError:
            pass
        print(f"removed {dest}")
        return 0
    if not a.code_dir or not os.path.isabs(a.code_dir) or any(c in a.code_dir for c in '"$`\\\n'):
        raise SystemExit("--code-dir: the full path of Neo's code")
    body = json.dumps(settings(a.code_dir), indent=2) + "\n"
    _own_dir(os.path.dirname(a.dir), owner)
    _own_dir(a.dir, owner)
    fd, tmp = tempfile.mkstemp(dir=a.dir, prefix=".neo-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            os.fchmod(f.fileno(), 0o644)
        os.replace(tmp, dest)
    except BaseException:
        os.unlink(tmp)
        raise
    print(f"{dest}: the send guards are on for every Claude on this server that root does not run")
    return 0


if __name__ == "__main__":
    sys.exit(main())
