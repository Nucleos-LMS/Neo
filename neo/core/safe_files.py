"""Files the SERVICE writes or reads in a folder a turn can change.

A turn owns what it puts in its workspace, so it can swap a file or a folder
there for a link to something only the service may touch: the database, a token
file, the settings. A plain ``open`` follows the link, and then the service
overwrites that file, or copies what is in it to where the turn can read it.
Everything here works through open folder handles and never follows a link.

``base`` is a folder whose own parents a turn cannot change (a workspace).
"""
from __future__ import annotations

import contextlib
import errno
import os
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Iterator

from neo.core import paths

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def clear(name: str, dfd: int) -> None:
    """Take ``name`` out of the folder ``dfd``. A turn can write there: a link
    goes without being followed, a folder in its place is set aside."""
    try:
        os.unlink(name, dir_fd=dfd)
    except FileNotFoundError:
        return
    except OSError:
        if not stat.S_ISDIR(os.lstat(name, dir_fd=dfd).st_mode):
            raise
        os.rename(name, f"{name}.old-{time.time_ns()}", src_dir_fd=dfd, dst_dir_fd=dfd)


def own_dir(name: str, parent: int) -> int:
    """An open handle on the folder ``name`` in ``parent``, made if missing. What
    an earlier turn put there under its own account is set aside, not trusted.
    All later work goes through the handle, so a swap in between changes nothing."""
    for _ in range(3):
        try:
            fd = os.open(name, _DIR, dir_fd=parent)
        except FileNotFoundError:
            try:
                os.mkdir(name, dir_fd=parent)
            except FileExistsError:
                pass
            continue
        except OSError:
            fd = -1                      # a link, a file, or not ours to open
        if fd >= 0:
            if os.fstat(fd).st_uid == os.geteuid():
                return fd
            os.close(fd)
        os.rename(name, f"{name}.old-{time.time_ns()}", src_dir_fd=parent, dst_dir_fd=parent)
    raise OSError(f"{name} keeps changing")


class _Folder:
    """The folder of ``rel`` under ``base``, as a handle."""

    def __init__(self, base: Path | str, rel: str, make: bool):
        self.fds = [os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)]
        *parents, self.name = Path(rel).parts
        try:
            for p in parents:
                if p in ("..", "/"):
                    raise ValueError(rel)
                self.fds.append(own_dir(p, self.fds[-1]) if make
                                else os.open(p, _DIR, dir_fd=self.fds[-1]))
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        while self.fds:
            os.close(self.fds.pop())

    def __enter__(self) -> "_Folder":
        return self

    def __exit__(self, *_a) -> None:
        self.close()


def write_text(base: Path | str, rel: str, text: str, mode: int = 0o644) -> None:
    """Put ``text`` at ``base/rel`` in one step, whatever was there before."""
    with _Folder(base, rel, make=True) as d:
        dfd = d.fds[-1]
        tmp = f".{d.name}.{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     mode, dir_fd=dfd)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(text)
                os.fchmod(out.fileno(), mode)
            try:
                os.replace(tmp, d.name, src_dir_fd=dfd, dst_dir_fd=dfd)
            except OSError:                  # a folder is in its place
                clear(d.name, dfd)
                os.replace(tmp, d.name, src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise


def read_own_text(base: Path | str, rel: str) -> str:
    """``base/rel`` if it is a plain file the service itself wrote; else OSError."""
    with _Folder(base, rel, make=False) as d:
        fd = os.open(d.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     dir_fd=d.fds[-1])
        with os.fdopen(fd, encoding="utf-8") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
                raise PermissionError(rel)
            return f.read()


def remove(base: Path | str, rel: str) -> None:
    """Take ``base/rel`` away if it is there; the link, never what it points at."""
    try:
        with _Folder(base, rel, make=False) as d:
            clear(d.name, d.fds[-1])
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as e:
        if e.errno != 40:                    # ELOOP: the folder itself is a link
            raise


def remove_older(base: Path | str, folder: str, cutoff: float) -> None:
    """Delete the plain files in ``base/folder`` last changed before ``cutoff``."""
    try:
        d = _Folder(base, f"{folder}/x", make=False)
    except OSError:
        return
    with d:
        dfd = d.fds[-1]
        for name in os.listdir(dfd):
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                    os.unlink(name, dir_fd=dfd)
            except OSError:
                pass


def new_log(base: Path | str, name: str):
    """A fresh, empty ``base/name`` as ``(writer, reader)``: both on the same
    file from the start, so swapping the name later changes neither."""
    with _Folder(base, name, make=False) as d:
        dfd = d.fds[-1]
        clear(d.name, dfd)
        fd = os.open(d.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o640, dir_fd=dfd)
        out = os.fdopen(fd, "w", buffering=1)
        try:
            rfd = os.open(d.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
            a, b = os.fstat(fd), os.fstat(rfd)
            if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
                os.close(rfd)
                raise OSError(f"{name} was swapped")
        except BaseException:
            out.close()
            raise
        return out, os.fdopen(rfd, "r")


def open_own(base: Path, path: str, uid: int) -> int:
    """An ``O_PATH`` handle on ``path`` (inside ``base``) if ``uid`` owns it and
    it is a real folder or a file with one name; -1 otherwise. No folder on the
    way may be a link."""
    try:
        rel = os.path.relpath(path, base)
        parts = [] if rel == "." else Path(rel).parts
        fd = os.open(base, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return -1
    try:
        for p in parts:
            nfd = os.open(p, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = nfd
        st = os.fstat(fd)
        if st.st_uid == uid and (stat.S_ISDIR(st.st_mode)
                                 or (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)):
            return fd
    except OSError:
        pass
    os.close(fd)
    return -1


# --- any path that passes through a folder a turn can change -------------------

def _neos() -> set[int]:
    """Whose links count: root's, this process's, and those of the account Neo's
    data belongs to (the same as this process, unless a turn itself runs this)."""
    try:
        return {0, os.geteuid(), os.stat(paths.data()).st_uid}
    except OSError:
        return {0, os.geteuid()}


def _walk(path: Path | str) -> int:
    """An ``O_PATH`` handle on ``path``, one step at a time. A link counts only if
    root or the service made it (a workspace moved to another disk is one); a
    link of a turn's own account stops the walk."""
    todo = list(Path(path).parts)
    if not todo or todo[0] != "/" or ".." in todo:
        raise PermissionError(f"not a plain full path: {path}")
    fd, links = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC), 0
    try:
        todo = todo[1:]
        while todo:
            nfd = os.open(todo.pop(0), os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            st = os.fstat(nfd)
            if stat.S_ISLNK(st.st_mode):
                try:
                    links += 1
                    if st.st_uid not in _neos() or links > 40:
                        raise PermissionError(f"{path} goes through a link that is not Neo's")
                    to = list(Path(os.readlink("", dir_fd=nfd)).parts)
                finally:
                    os.close(nfd)
                if to[:1] == ["/"]:
                    to = to[1:]
                    nfd = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
                    os.close(fd)
                    fd = nfd
                todo = to + todo
                continue
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_read(path: Path | str):
    """``path`` opened for reading bytes, as the file it is now: a plain file,
    reached through no link of a turn, and not a second name for a file of the
    service. Swapping the name later changes nothing for the reader."""
    fd = _walk(path)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FileNotFoundError(f"not a file: {path}")
        if st.st_nlink > 1 and st.st_uid in (0, os.geteuid()):
            raise PermissionError(f"{path} has a second name")
        return os.fdopen(os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_CLOEXEC), "rb")
    finally:
        os.close(fd)


def text(path: Path | str, limit: int = -1) -> str:
    """What ``open_read`` finds there as text (at most ``limit`` bytes), or ""."""
    try:
        with open_read(path) as fh:
            return fh.read(limit).decode("utf-8", "replace")
    except OSError:
        return ""


@contextlib.contextmanager
def pinned(folder: Path | str, make: bool = False) -> Iterator[Path]:
    """``folder`` as a path that keeps meaning this very folder while the block
    runs, whatever a turn renames. Make files in it with mode ``x`` and
    ``os.replace``: a plain open for writing still follows a link inside it."""
    folder = Path(folder)
    if make:
        up = _walk(folder.parent)
        try:
            os.mkdir(folder.name, 0o775, dir_fd=up)
        except FileExistsError:
            pass
        finally:
            os.close(up)
    fd = _walk(folder)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise NotADirectoryError(str(folder))
        yield Path(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)


def put(folder: Path | str, name: str, data: bytes | str) -> Path:
    """Put ``data`` at ``folder/name`` in one step, replacing whatever has that
    name (a link itself, never what it points at). ``folder`` is made if missing."""
    if not name or name in (".", "..") or "/" in name:
        raise PermissionError(f"not a plain file name: {name}")
    with pinned(folder, make=True) as d:
        tmp = d / f".{name[:100]}.{secrets.token_hex(6)}"
        try:
            with open(tmp, "xb") as out:
                out.write(data.encode() if isinstance(data, str) else data)
            os.replace(tmp, d / name)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    return Path(folder) / name


def plain_bytes(path: Path | str, limit: int = 64 * 1024) -> bytes:
    """The content of the file ``path`` itself, for root in the service user's folder.
    A link, a pipe, a device or more than ``limit`` bytes is an ``OSError``: that
    user can put any of them under a name root is about to open. ``open_read``
    is no use there, it accepts links that root made."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a plain file", str(path))
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise OSError(errno.EFBIG, "too large", str(path))
    return raw


def plain_text(path: Path | str, limit: int = 64 * 1024) -> str:
    return plain_bytes(path, limit).decode("utf-8", "replace")
