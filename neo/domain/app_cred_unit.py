"""How a service app gets its stored credential without root following a link.

``LoadCredential=`` is read by systemd as root, and it follows links. The
credentials folder belongs to Neo's account, so a link put there handed the app
any file on the server. So root reads nothing there: a small unit reads the
credential AS THE ACCOUNT THAT OWNS THE FOLDER, into a root-only folder, and
the app's ``LoadCredential=`` names that copy. The unit ends at once, so it runs
again before every start of the app, also an automatic one. The copy stays in
memory, for root only, until the next start or a reboot.

Standard library only, and it imports nothing of Neo: the updater runs this file
on its own, as root, to change the units that are already installed.
"""
from __future__ import annotations

import os
import pwd
import re
import stat
import sys
from pathlib import Path

CRED_ID = "app"
_APP_UNIT = re.compile(r"neo-app-[a-z][a-z0-9_]{1,40}\.service")
# systemd expands `%`, and the path is written between double quotes.
_PATH_SAFE = re.compile(r"/[^\s:%\"\\\x00-\x1f]+")
_MAX = 1024 * 1024 + 1          # one more than systemd takes: too big stays an error


def unit_name(app_unit: str) -> str:
    """A slug has no ``-``, so this is never the unit of another app."""
    if not _APP_UNIT.fullmatch(app_unit):
        raise ValueError(f"not an app's unit: {app_unit!r}")
    return app_unit[: -len(".service")] + "-cred.service"


def _folder(app_unit: str) -> str:
    return unit_name(app_unit)[: -len(".service")]          # under /run


def reader(path: str) -> tuple[int, int]:
    """The account to read ``path`` as: never one with more rights than whoever
    can change what the path leads to.

    Neo reads as itself. When root asks, the last account other than root's that
    owns something on the way decides. Links count only while the way is all
    root's: past that, whoever put them there chose them."""
    if os.geteuid() != 0:
        return os.geteuid(), os.getegid()
    here, todo, shared, links = Path("/"), list(Path(path).parts[1:]), False, 0
    who = None
    while todo:
        part = todo.pop(0)
        if part == "..":
            here = here.parent
            continue
        try:
            st = os.lstat(here / part)
        except FileNotFoundError:
            break
        if st.st_uid:
            who = st
        if stat.S_ISLNK(st.st_mode):
            if who:
                break
            links += 1
            if links > 40:
                raise ValueError(f"too many links on the way to {path}")
            to = Path(os.readlink(here / part))
            todo = [p for p in to.parts if p != "/"] + todo
            here = Path("/") if to.is_absolute() else here
            continue
        shared = shared or bool(st.st_mode & 0o022)
        here = here / part
    if who:
        try:
            return who.st_uid, pwd.getpwuid(who.st_uid).pw_gid
        except KeyError:
            return who.st_uid, who.st_gid
    if shared:
        raise ValueError(f"others can write in a folder on the way to {path}. Give that "
                         "folder to the account Neo runs as, then try again")
    return 0, 0


# app_private_net.IN_LAUNCHER, which root's updater does not import.
NET_LAUNCHER = "/opt/neo-app/net_launcher.py"  # install-path-ok: inside the app's own sandbox


def copy_unit_text(app_unit: str, path: str, who: tuple[int, int]) -> str:
    if not _PATH_SAFE.fullmatch(path):
        raise ValueError(
            f"credential path for {app_unit} must be absolute and free of spaces, quotes, "
            f"backslashes, ':' and '%' (systemd would read something else than was "
            f"written): {path!r}")
    d = f"/run/{_folder(app_unit)}"
    uid, gid = (int(n) for n in who)
    # The old copy goes first: when the read fails the app gets nothing, never
    # an old value. `$$` is systemd's way to write a `$` for the shell.
    copy = (f"rm -f {d}/{CRED_ID} {d}/new && setpriv --reuid={uid} --regid={gid} --clear-groups "
            f'--no-new-privs -- head -c {_MAX} -- "$$CREDENTIAL" > {d}/new '
            f"&& mv -f {d}/new {d}/{CRED_ID}")
    return "\n".join([
        "[Unit]",
        f"Description=Stored credential of {app_unit}",
        "StartLimitIntervalSec=0",
        "",
        "[Service]",
        "Type=oneshot",
        "User=root",
        f"RuntimeDirectory={_folder(app_unit)}",
        "RuntimeDirectoryMode=0700",
        "RuntimeDirectoryPreserve=yes",
        "UMask=0077",
        "TimeoutStartSec=8",
        f'Environment="CREDENTIAL={path}"',
        f"ExecStart=/bin/sh -c '{copy}'",
        "",
    ])


def app_unit_lines(app_unit: str) -> list[str]:
    """For the app's [Unit]. Wants, not Requires: without its credential the app
    fails to start and tries again, and is back as soon as the file is."""
    return [f"After={unit_name(app_unit)}", f"Wants={unit_name(app_unit)}"]


def load_line(app_unit: str) -> str:
    return f"LoadCredential={CRED_ID}:/run/{_folder(app_unit)}/{CRED_ID}"


def _write(dest: Path, body: str, like: os.stat_result | None = None) -> None:
    tmp = dest.with_name(f".{dest.name}.neo-tmp")
    tmp.write_text(body)
    os.chmod(tmp, 0o644)
    if like:
        os.utime(tmp, ns=(like.st_atime_ns, like.st_mtime_ns))
    os.replace(tmp, dest)


def _link_for(app_unit: str, path: str) -> str:
    """The link app_service_keys.py made for this app (``service-keys/<app>`` in Neo's
    credentials folder), so that Neo can take the key away. PATH where there is none."""
    slug = app_unit[len("neo-app-"):-len(".service")]
    for above in Path(path).parents:
        link = above / "service-keys" / slug
        if os.path.lexists(link) or os.path.lexists(f"{link}.taken"):
            return str(link)
    return path


def key_path(copy_unit: str) -> str | None:
    """The file a copy unit reads."""
    found = re.search(r'^Environment="CREDENTIAL=(.+)"$', copy_unit, re.M)
    return found[1] if found else None


def gated(body: str, note: str) -> str:
    """An app's unit that does not start while NOTE is there: a restore of Neo's data is
    half done (neo_restore.py)."""
    line = f"AssertPathExists=!{note}"
    lines = body.split("\n")
    if line in lines:
        return body
    if not _PATH_SAFE.fullmatch(note) or lines.count("[Unit]") != 1:
        raise ValueError("not a unit Neo wrote")
    lines.insert(lines.index("[Unit]") + 1, line)
    return "\n".join(lines)


def upgrade(systemd_dir: Path, user: str | None = None, note: str | None = None,
            only: str | None = None) -> list[str]:
    """Bring the installed app units (of the app ONLY, if named) up to date: the stored
    credential comes through the copy unit, which reads the app's link where it has one,
    and with NOTE the app does not start while that file is there. Nothing is restarted:
    it counts from the app's next start. Returns the app units with a change.

    USER is Neo's account. Whoever owns a folder on the way chose what lies there, and
    can swap it for a folder of a third account while this runs. The copy would then be
    read as that account, which could read the key from the running copy. So a
    unit is only written for Neo's account or root."""
    changed = []
    own = None
    if user and os.geteuid() == 0:
        own = pwd.getpwnam(user).pw_uid
    for f in sorted(systemd_dir.glob("neo-app-*.service")):
        if not _APP_UNIT.fullmatch(f.name) or f.is_symlink():
            continue
        if only is not None and f.name != f"neo-app-{only}.service":
            continue
        try:
            was, before = f.stat(), f.read_text()
            if NET_LAUNCHER in before:
                continue                # a private-network app: off in this version, so left alone
            body = gated(before, note) if note else before
            lines = body.split("\n")
            old = [ln for ln in lines if ln.startswith(f"LoadCredential={CRED_ID}:")]
            cred, copy = f.with_name(unit_name(f.name)), None
            if old == [load_line(f.name)]:
                named = None
                if cred.is_file() and not cred.is_symlink():
                    named = key_path(cred.read_text())
                path = _link_for(f.name, named) if named else None
                if path == named:
                    path = None
            elif old:
                if len(old) != 1 or lines.count("[Unit]") != 1:
                    raise ValueError("not a unit Neo wrote")
                path = _link_for(f.name, old[0].split(":", 1)[1])
                lines[lines.index(old[0])] = load_line(f.name)
                at = lines.index("[Unit]") + 1
                lines[at:at] = app_unit_lines(f.name)
                body = "\n".join(lines)
            else:
                path = None
            if path:
                who = reader(path)
                if own is not None and who[0] not in (0, own):
                    raise ValueError(f"its credential, or a folder on the way to it, belongs to account {who[0]}, "
                                     f"not to {user}. Give it to {user}, then run the updater again")
                copy = copy_unit_text(f.name, path, who)
            if (copy is None and body == before) or f.read_text() != before:
                continue                # nothing to do, or Neo just wrote it anew: the next run looks again
            if copy is not None:
                _write(cred, copy)
            if body != before:
                # Its date stays: app_leftovers tells by it whose app wrote the unit.
                _write(f, body, like=was)
            changed.append(f.name)
        except (OSError, ValueError) as e:
            print(f"{f.name} not changed: {e}", file=sys.stderr)
    return changed


if __name__ == "__main__":
    print("\n".join(upgrade(Path(sys.argv[1]), *sys.argv[2:4])))
