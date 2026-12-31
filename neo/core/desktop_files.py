"""The desktop apps as separate, verified downloads.

A signed server package does not carry the Mac and Windows apps. It carries
``neo/web/static/desktop/downloads.json``: name, platform, version, size,
sha256 and feed-relative path of each one. The package signature covers that
list, and the list is the only reason a downloaded file is trusted.

The first time somebody needs a file, the server gets it (an offline bundle,
an older release still on disk, else the update feed), checks size and sha256,
and only then puts it in ``<data>/desktop-files/<sha256>``. Nothing is served
from anywhere else in that folder. The address is the server's own feed setting
plus the listed path; no part of a request ever reaches it.

Standard library only: ``python3 -m neo.core.desktop_files fetch`` also makes
the offline bundle on another computer.
"""
from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import stat
import threading
import time
import urllib.error
import urllib.request
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from neo.core import paths

log = logging.getLogger("neo.core.desktop_files")

LIST_NAME = "downloads.json"
BUILD_INFO = "desktop-build.json"
REL_DIR = "neo/web/static/desktop"
FEED_PREFIX = "v1/desktop/"

# The same names tools/neo_release.py takes (DESKTOP_ASSET_RE; a test pins it).
APP_NAME_RE = re.compile(
    r"^(Neo|Echo)-("
    r"\d[\w.]*-(arm64|x64|win-x64)\.tgz"
    r"|mac-(AppleSilicon|Intel)\.tgz|windows-x64\.tgz"
    r"|mac-(AppleSilicon|Intel)\.zip"
    r"|Setup(-\d[\w.]*)?\.exe)\Z", re.ASCII)
SHA_RE = re.compile(r"[0-9a-f]{64}\Z")

MAX_FILE_BYTES = 2 * 1024 ** 3
MIN_FREE_BYTES = 256 * 1024 ** 2
SOCKET_TIMEOUT = 30
DEADLINE_SECS = 3600
CHUNK = 1 << 18
# After a failure nobody can start that download again until the pause ends.
# One that moved data costs the feed bandwidth, so its pause grows further.
PAUSE_CONNECT = (30, 900)
PAUSE_DATA = (60, 6 * 3600)
PAUSE_MISMATCH = (600, 6 * 3600)


class FetchError(Exception):
    def __init__(self, reason: str, pause: tuple[int, int] = PAUSE_CONNECT) -> None:
        super().__init__(reason)
        self.reason, self.pause = reason, pause


class Mismatch(FetchError):
    """A file that is not the listed one."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason, PAUSE_MISMATCH)


# ---------------------------------------------------------------- places

def release_dir() -> Path:
    """The desktop folder of the running release."""
    return paths.static_dir() / "desktop"


def published_dir() -> Path:
    """Apps this server's admin (or the publisher's own build) put in place."""
    return paths.runtime_static_dir() / "desktop"


def store_dir() -> Path:
    return paths.data() / "desktop-files"


def bundle_dir() -> Path:
    return paths.data() / "desktop-bundle"


def feed_base() -> str | None:
    """The feed this server is set up with, or None. https only; plain http
    only to this same computer."""
    raw = (os.environ.get("NEO_FEED_URL") or os.environ.get("NEO_DESKTOP_FEED_URL") or "").strip()
    return check_base(raw)


def check_base(raw: str) -> str | None:
    try:
        u = urlsplit(raw)
        host, _ = u.hostname, u.port
    except ValueError:
        return None
    if not host or u.username or u.password or u.query or u.fragment:
        return None
    if u.scheme != "https" and not (u.scheme == "http" and _loopback(host)):
        return None
    return raw.rstrip("/")


def _loopback(host: str) -> bool:
    return host in ("127.0.0.1", "::1", "localhost")


# ---------------------------------------------------------------- the list

def _read_json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def parse_list(doc: dict) -> dict[str, dict]:
    """The usable entries of a downloads.json. Anything odd is left out."""
    out: dict[str, dict] = {}
    files = doc.get("files")
    for name, e in (files.items() if isinstance(files, dict) else ()):
        if not (isinstance(name, str) and APP_NAME_RE.match(name) and isinstance(e, dict)):
            continue
        sha, size = e.get("sha256"), e.get("size")
        if not (isinstance(sha, str) and SHA_RE.match(sha)
                and type(size) is int and 0 < size <= MAX_FILE_BYTES
                and e.get("path") == FEED_PREFIX + sha):
            log.warning("desktop list: entry %s is not valid, ignored", name)
            continue
        out[name] = e
    return out


def _regular_size(p: Path) -> int | None:
    """Size of ``p`` when it is a real file (never a link), else None."""
    try:
        st = os.lstat(p)
    except OSError:
        return None
    return st.st_size if stat.S_ISREG(st.st_mode) else None


class Source:
    """One release's desktop folder: its own app files, or its signed list
    plus whatever of it is stored."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.manifest = _read_json(folder / "manifest.json")
        self.has_list = (folder / LIST_NAME).is_file()
        self.listed = parse_list(_read_json(folder / LIST_NAME)) if self.has_list else {}

    def own(self, name: str) -> Path | None:
        p = self.folder / name
        return p if APP_NAME_RE.match(name) and _regular_size(p) is not None else None

    def on_disk(self, name: str) -> bool:
        """Cheap (no hashing): is ``name`` here right now?"""
        e = self.listed.get(name)
        if e:
            return stored(e)
        return self.own(name) is not None

    def update_files(self) -> list[str]:
        """The archives this version's manifest.json sends apps to."""
        def names(sect):
            for v in (sect.values() if isinstance(sect, dict) else ()):
                if isinstance(v, dict):
                    yield from names(v)
                elif isinstance(v, str) and APP_NAME_RE.match(Path(v).name):
                    yield Path(v).name
        return sorted({n for key in ("mac", "win") for n in names(self.manifest.get(key))})

    def complete(self) -> bool:
        files = self.update_files()
        return bool(files) and all(self.on_disk(n) for n in files)


def stored(entry: dict) -> bool:
    return _regular_size(store_dir() / entry["sha256"]) == entry["size"]


def _vkey(v: object) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", str(v or ""))[:3])


def older_source(cur: Source) -> Source | None:
    """The newest other release on disk whose apps are all still there. Never
    one with a newer app than this release's (left behind by a rollback)."""
    for s in _other_sources():
        if s.complete() and _vkey(s.manifest.get("version")) <= _vkey(cur.manifest.get("version")):
            return s
    return None


def _other_sources() -> list[Source]:
    here = paths.home().resolve()
    found = []
    try:
        for p in here.parent.iterdir():
            if p.name.startswith(".") or p.is_symlink() or p == here:
                continue
            if (p / "MANIFEST.json").is_file() and (p / REL_DIR / "manifest.json").is_file():
                found.append((p.stat().st_mtime, p))
    except OSError:
        pass
    return [Source(p / REL_DIR) for _, p in sorted(found, reverse=True)]


def offer() -> tuple[Source, Source]:
    """(what the running release has, what this server offers right now).

    They differ only while an update's new apps are not all here yet and an
    older release still on disk has a full set."""
    cur = Source(release_dir())
    if cur.listed and not cur.complete():
        return cur, older_source(cur) or cur
    return cur, cur


# ---------------------------------------------------------------- answers

def published() -> bool:
    """An app set put in place on this server wins over the release's."""
    return (published_dir() / "manifest.json").is_file()


def obtainable(name: str, src: Source) -> bool:
    """Could a click on ``name`` give the file (now, or after a short wait)?"""
    if src.on_disk(name):
        return True
    e = src.listed.get(name)
    return bool(e) and (feed_base() is not None or next(_local_copies(name, e), None) is not None)


def offered(name: str) -> bool:
    if published():
        return False
    cur, now = offer()
    return obtainable(name, now) or obtainable(name, cur)


def offered_text(name: str) -> bytes | None:
    """manifest.json / its signature / desktop-build.json of the version on
    offer: always from ONE release, never mixed."""
    if published():
        return None
    cur, now = offer()
    if now is cur and cur.has_list and not any(obtainable(n, cur) for n in cur.listed):
        return None  # nothing it describes can be had from this server
    try:
        return (now.folder / name).read_bytes()
    except OSError:
        return None


def offered_manifest() -> dict:
    try:
        d = json.loads(offered_text("manifest.json") or b"{}")
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def start_update() -> None:
    """An app asked what is new while older apps are still on offer: get the
    new ones, so the offer can move on."""
    if published():
        return
    cur, now = offer()
    if now is not cur:
        for n in cur.update_files():
            if n in cur.listed:
                want(n, cur.listed[n])


def prefetch(platform: str | None, arch: str | None) -> None:
    """Somebody tapped Update for a device: have its archive ready."""
    if published():
        return
    _, now = offer()
    sect = now.manifest.get({"darwin": "mac", "win32": "win"}.get(str(platform), ""))
    if not isinstance(sect, dict):
        return
    key = "arm64" if arch == "arm64" else "x64"
    neo = sect.get("neo")
    url = (neo.get(key) if isinstance(neo, dict) else None) or sect.get(key)
    name = Path(url).name if isinstance(url, str) else ""
    if name in now.listed:
        want(name, now.listed[name])


class Answer:
    """state: ready (path) | downloading (done, total) | failed (reason,
    retry_in) | unavailable."""

    def __init__(self, state: str, path: Path | None = None, done: int = 0, total: int = 0,
                 reason: str = "", retry_in: int = 0) -> None:
        self.state, self.path, self.done, self.total = state, path, done, total
        self.reason, self.retry_in = reason, retry_in


def get(name: str, start: bool = True) -> Answer:
    """The file for ``name``. Hashes a stored file once per process, so call
    it from a worker thread. ``start=False`` never begins a download."""
    if not APP_NAME_RE.match(name) or published():
        return Answer("unavailable")
    cur, now = offer()
    own = cur.own(name) if not cur.has_list else None
    if own:
        return Answer("ready", own)
    e = cur.listed.get(name)
    if e:
        p = verified(e)
        if p:
            return Answer("ready", p)
        if start:
            want(name, e)
    if now is not cur:  # the older version meanwhile
        old = now.listed.get(name)
        p = verified(old) if old else now.own(name)
        if p:
            return Answer("ready", p)
    if not e or not obtainable(name, cur):
        return Answer("unavailable")
    return progress(e)


# ---------------------------------------------------------------- the store

_checked: dict[str, tuple] = {}


def _store() -> Path:
    d = store_dir()
    with suppress(FileExistsError):
        d.mkdir(mode=0o700, parents=True)
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode):
        raise FetchError("the server's desktop-files folder is not a normal folder")
    return d


def _open_regular(p: Path) -> int:
    """Open for reading without following a link; only a regular file."""
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"{p.name} is not a regular file")
    return fd


def _sha(p: Path) -> tuple[str, tuple]:
    fd = _open_regular(p)
    with os.fdopen(fd, "rb") as fh:
        h = hashlib.sha256()
        while chunk := fh.read(CHUNK):
            h.update(chunk)
        st = os.fstat(fh.fileno())
    return h.hexdigest(), (st.st_ino, st.st_size, st.st_mtime_ns)


def verified(entry: dict) -> Path | None:
    """The stored file, after its hash matched in this process. One that no
    longer matches is deleted."""
    sha = entry["sha256"]
    if store_dir().is_symlink() or not stored(entry):
        return None
    p = store_dir() / sha
    try:
        st = os.lstat(p)
        if _checked.get(sha) == (st.st_ino, st.st_size, st.st_mtime_ns):
            return p
        got, key = _sha(p)
    except OSError:
        return None
    if got != sha:
        log.warning("desktop files: a stored file no longer matches its checksum, deleted")
        with suppress(OSError):
            p.unlink()
        return None
    _checked[sha] = key
    return p


def _lock(sha: str) -> int | None:
    """The one-download-per-file lock, held across processes. None = busy."""
    fd = os.open(_store() / f"{sha}.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def tidy() -> list[str]:
    """Delete stored files that neither the running release lists nor the
    server offers right now, and leftovers of a stopped download."""
    cur, now = offer()
    if cur.has_list and not cur.listed and _read_json(cur.folder / LIST_NAME).get("files") != {}:
        return []  # unreadable list: delete nothing on a guess
    keep = {e["sha256"] for s in (cur, now) for e in s.listed.values()}
    gone = []
    d = store_dir()
    if d.is_symlink() or not d.is_dir():
        return []
    shas = {p.name.split(".")[0] for p in d.iterdir()}
    for sha in sorted(s for s in shas if SHA_RE.match(s)):
        drop = [f"{sha}.part"] if sha in keep else [sha, f"{sha}.part", f"{sha}.lock"]
        if not any(os.path.lexists(d / n) for n in drop):
            continue
        try:
            fd = _lock(sha)
        except (OSError, FetchError):
            continue
        if fd is None:
            continue  # being downloaded right now
        try:
            for n in drop:
                with suppress(FileNotFoundError):
                    (d / n).unlink()
                    if n == sha:
                        gone.append(sha)
        finally:
            os.close(fd)
    return gone


_tidied = False


def tidy_once() -> None:
    """tidy() the first time this process is asked about the apps."""
    global _tidied
    if not _tidied:
        _tidied = True
        with suppress(OSError, FetchError):
            tidy()


# ---------------------------------------------------------------- getting one

class _Job:
    def __init__(self, total: int) -> None:
        self.total, self.done = total, 0
        self.running = True
        self.reason = ""
        self.fails = 0
        self.retry_at = 0.0


_jobs: dict[str, _Job] = {}
_mu = threading.Lock()


def want(name: str, entry: dict) -> None:
    """Begin getting a listed file, unless it is here, under way, or paused
    after a failure. Returns at once."""
    sha = entry["sha256"]
    with _mu:
        if stored(entry):
            return
        job = _jobs.get(sha)
        if job and (job.running or time.monotonic() < job.retry_at):
            return
        if feed_base() is None and next(_local_copies(name, entry), None) is None:
            return
        fails = job.fails if job else 0
        job = _jobs[sha] = _Job(entry["size"])
        job.fails = fails
        t = threading.Thread(target=_run, args=(name, entry, job),
                             name=f"desktop-{sha[:8]}", daemon=True)
        try:
            t.start()
        except RuntimeError:
            _failed(job, FetchError("the server is too busy"))


def _failed(job: _Job, e: FetchError) -> None:
    first, most = e.pause
    job.reason = e.reason
    job.retry_at = time.monotonic() + min(most, first * 2 ** min(job.fails, 16))
    job.fails += 1
    job.running = False


def _run(name: str, entry: dict, job: _Job) -> None:
    try:
        obtain(name, entry, feed_base(), job)
    except FetchError as e:
        log.warning("desktop files: %s: %s", name, e.reason)
        _failed(job, e)
    except Exception:  # noqa: BLE001 — a thread must always leave a clear state
        log.exception("desktop files: %s could not be stored", name)
        _failed(job, FetchError("the server could not save the file"))
    else:
        job.fails, job.running = 0, False
        with suppress(OSError, FetchError):
            tidy()


def progress(entry: dict) -> Answer:
    sha, size = entry["sha256"], entry["size"]
    job = _jobs.get(sha)
    if job and not job.running and job.reason:
        return Answer("failed", reason=job.reason,
                      retry_in=max(0, int(job.retry_at - time.monotonic()) + 1))
    done = job.done if job else (_regular_size(store_dir() / f"{sha}.part") or 0)
    return Answer("downloading", done=min(done, size), total=size)


def obtain(name: str, entry: dict, base: str | None, job: _Job | None = None) -> Path:
    """Put one listed file in the store, or raise FetchError."""
    job = job or _Job(entry["size"])
    sha, size = entry["sha256"], entry["size"]
    d = _store()
    deadline = time.monotonic() + DEADLINE_SECS
    while (fd := _lock(sha)) is None:  # another process has it: use its copy
        job.done = _regular_size(d / f"{sha}.part") or 0
        if time.monotonic() > deadline:
            raise FetchError("the download took too long")
        time.sleep(0.5)
    part, final = d / f"{sha}.part", d / sha
    try:
        if verified(entry):
            return final
        if os.path.lexists(final) and _regular_size(final) is None:
            final.unlink()  # a planted link or pipe, never the file
        room(d, size)
        for src in _local_copies(name, entry):
            try:
                fh = os.fdopen(_open_regular(src), "rb")
            except OSError:
                continue
            with fh:
                try:
                    _copy(fh.read, part, sha, size, job, deadline)
                    break
                except Mismatch:
                    log.info("desktop files: %s in %s is not the listed file",
                             src.name, src.parent.name)
        else:
            if base is None:
                raise Mismatch("the file in desktop-bundle is not the one this release lists")
            _download(base, part, sha, size, job, deadline)
        os.replace(part, final)
        st = os.lstat(final)
        _checked[sha] = (st.st_ino, st.st_size, st.st_mtime_ns)
        return final
    finally:
        with suppress(OSError):
            part.unlink()
        os.close(fd)


def room(d: Path, size: int) -> None:
    """Enough space for this file and what the other downloads still need,
    with a reserve left for Neo itself."""
    pending = sum(j.total - j.done for j in list(_jobs.values()) if j.running)
    if shutil.disk_usage(d).free < max(size, pending) + MIN_FREE_BYTES:
        raise FetchError("the server does not have enough free disk space")


def _local_copies(name: str, entry: dict):
    """Files of the right size that may be this one: the admin's offline
    bundle, then apps of older releases. Each is hashed before use."""
    size, seen = entry["size"], []
    b = bundle_dir()
    if not b.is_symlink():
        seen += [b / name, b / entry["sha256"]]
    for s in _other_sources():
        if not s.has_list:
            seen += [s.folder / name]
    for p in seen:
        if _regular_size(p) == size:
            yield p


def _copy(read, part: Path, sha: str, size: int, job: _Job, deadline: float) -> None:
    """Stream to ``part``: never more than ``size`` bytes, hash checked."""
    with suppress(FileNotFoundError):
        part.unlink()
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    h, n, looked = hashlib.sha256(), 0, 0
    job.done = 0
    with os.fdopen(fd, "wb") as out:
        while chunk := read(CHUNK):
            n += len(chunk)
            if n > size:
                raise Mismatch("the file is larger than the release lists")
            if n - looked >= 16 * CHUNK:
                looked = n
                if shutil.disk_usage(part.parent).free < MIN_FREE_BYTES:
                    raise FetchError("the server does not have enough free disk space", PAUSE_DATA)
            if time.monotonic() > deadline:
                raise FetchError("the download took too long", PAUSE_DATA)
            out.write(chunk)
            h.update(chunk)
            job.done = n
        out.flush()
        os.fsync(out.fileno())
    if n < size:
        raise FetchError("the download was cut off", PAUSE_DATA)
    if h.hexdigest() != sha:
        raise Mismatch("the file did not match the release's checksum")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # a 3xx is an error, wherever it points
        return None


def _download(base: str, part: Path, sha: str, size: int, job: _Job, deadline: float) -> None:
    if not SHA_RE.match(sha) or check_base(base) is None:
        raise FetchError("the update feed address is not valid")
    url = f"{base}/{FEED_PREFIX}{sha}"
    handlers: list = [_NoRedirect()]
    if _loopback(urlsplit(base).hostname or ""):
        handlers.append(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": "neo-feed-client/1",
                                               "Accept-Encoding": "identity"})
    try:
        with urllib.request.build_opener(*handlers).open(req, timeout=SOCKET_TIMEOUT) as r:
            if r.status != 200:
                raise FetchError(f"the update feed answered {r.status}")
            told = r.headers.get("Content-Length")
            if told is not None and told != str(size):
                raise Mismatch("the update feed has a file of the wrong size")
            _copy(r.read1, part, sha, size, job, deadline)
    except urllib.error.HTTPError as e:
        e.close()
        raise FetchError("the update feed does not have this file" if e.code == 404
                         else f"the update feed answered {e.code}") from None
    except urllib.error.URLError as e:
        log.info("desktop files: feed not reached: %s", e.reason)
        raise FetchError("the server could not reach the update feed") from None
    except http.client.HTTPException:
        raise FetchError("the download was cut off", PAUSE_DATA) from None
    except (TimeoutError, ConnectionError):
        raise FetchError("the download was cut off" if job.done else
                         "the server could not reach the update feed",
                         PAUSE_DATA if job.done else PAUSE_CONNECT) from None


# ---------------------------------------------------------------- command line

def make_bundle(list_file: Path, base: str, out: Path) -> list[str]:
    """Download every listed file into ``out`` (each distinct file once),
    checked the same way: the offline bundle."""
    listed = parse_list(_read_json(list_file))
    if not listed:
        raise FetchError("this release lists no desktop apps")
    out.mkdir(parents=True, exist_ok=True)
    done: list[str] = []
    for name, e in sorted(listed.items()):
        sha = e["sha256"]
        final = out / sha
        if sha in done:
            continue
        if _regular_size(final) != e["size"] or _sha(final)[0] != sha:
            room(out, e["size"])
            part = out / f"{sha}.part"
            try:
                _download(base, part, sha, e["size"], _Job(e["size"]),
                          time.monotonic() + DEADLINE_SECS)
                os.replace(part, final)
            finally:
                with suppress(FileNotFoundError):
                    part.unlink()
        done.append(sha)
        print(f"{name}: ok", flush=True)
    return done


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="desktop_files", description="Neo desktop app downloads")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="what this server has and what it still needs")
    f = sub.add_parser("fetch", help="make an offline bundle on a computer with internet")
    f.add_argument("--feed", required=True, help="https://<feed host>/api/neo/feed")
    f.add_argument("--list", default=str(release_dir() / LIST_NAME),
                   help="downloads.json of the release (default: this checkout's)")
    f.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "status":
        cur, now = offer()
        print(f"on offer: {now.manifest.get('version') or 'none'}"
              + (" (put in place on this server)" if published() else ""))
        for n, e in sorted(cur.listed.items()):
            put = _regular_size(bundle_dir() / n)
            if put not in (None, e["size"]):
                print(f"{n}: the file in desktop-bundle is not the one this release lists")
            elif not obtainable(n, cur):
                print(f"{n}: not available for this server")
            else:
                print(f"{n}: {'here' if stored(e) else 'not downloaded yet'}")
        return 0
    base = check_base(a.feed)
    try:
        if base is None:
            raise FetchError("--feed must be an https address")
        n = make_bundle(Path(a.list), base, Path(a.out))
    except (FetchError, OSError) as e:
        print(f"error: {e}")
        return 1
    print(f"{len(n)} files. Copy them into the server's desktop-bundle folder.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
