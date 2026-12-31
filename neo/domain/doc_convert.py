"""Office document to PDF, inside the stored-app sandbox.

A document comes from a stranger and LibreOffice is large, so it never runs as
Neo's own account. The root-owned launcher (tools/app_launcher_root.py) runs it
as a throwaway user with no network, a private disk, none of Neo's files, 2 GB
of memory and a time limit. Where that launcher is missing or too old there is
NO conversion: the caller gets a reason to show, and Settings > Updates says
what is missing. There is no other way to convert, on purpose.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from pathlib import Path

from neo.domain import app_launch

log = logging.getLogger("neo.doc_convert")

NEEDS_VERSION = 3            # of the launcher: the first one with a run without a network
LIMIT_S = 100                # the whole run; soffice itself gets 80 s of it
MAX_IN, MAX_OUT = 64 * 1024 * 1024, 64 * 1024 * 1024
WAIT_S = 45                  # for the conversion before this one
# One at a time: stored apps need the same few sandbox users.
_one = threading.Lock()
# Each one that waits holds a thread of the web server, so few may.
_waiting = threading.BoundedSemaphore(3)
# Documents that failed or ran over the time: not tried again for a while, or one bad
# file asked for again and again keeps everyone else's from being shown.
_failed: dict[str, tuple[float, str]] = {}
FAILED_S = 600
# Who is asking now, and when somebody's documents failed. One person may not hold
# the only place with one slow document after the other.
_asking: set[str] = set()
_failed_for: dict[str, list[float]] = {}
FAILS = 3
_book = threading.Lock()

# LibreOffice's own block on linked pictures and sections, and a proxy nobody listens on
# for whatever that block does not cover. The sandbox has no network either way.
_NO_LINKS = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<oor:items xmlns:oor="http://openoffice.org/2001/registry">' + "".join(
        f'<item oor:path="/org.openoffice.{path}"><prop oor:name="{name}" oor:op="fuse">'
        f'<value>{value}</value></prop></item>' for path, name, value in (
            ("Office.Common/Security/Scripting", "BlockUntrustedRefererLinks", "true"),
            ("Office.Common/Security/Scripting", "DisableMacrosExecution", "true"),
            ("Inet/Settings", "ooInetProxyType", "1"),
            ("Inet/Settings", "ooInetHTTPProxyName", "127.0.0.1"),
            ("Inet/Settings", "ooInetHTTPProxyPort", "9"),
            ("Inet/Settings", "ooInetHTTPSProxyName", "127.0.0.1"),
            ("Inet/Settings", "ooInetHTTPSProxyPort", "9"),
            ("Inet/Settings", "ooInetNoProxy", ""))) + '</oor:items>')

# What runs inside. Fixed text: nothing of the document or its name is put in it.
_NO_WALL = "this server cannot take the network away from the sandbox"
_SCRIPT = '''
import os, subprocess
from pathlib import Path


def run(app):
    # systemd leaves out a private network it cannot make, without an error.
    with open("/proc/self/net/dev") as f:
        others = {ln.split(":")[0].strip() for ln in f if ":" in ln} - {"lo"}
    if others:
        raise RuntimeError("this server cannot take the network away from the sandbox")
    here = Path(os.environ["ECHO_APP_RUN_DIR"])
    src = here / "files" / app.params["file"]
    user = here / "profile" / "user"
    user.mkdir(parents=True)
    (user / "registrymodifications.xcu").write_text(app.params["profile"])
    p = subprocess.run(
        ["soffice", "-env:UserInstallation=" + user.parent.as_uri(), "--headless",
         "--convert-to", "pdf", "--outdir", str(app.scratch), str(src)],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=80, cwd=str(here),
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(here), "LANG": "C.UTF-8"})
    if not (app.scratch / "document.pdf").is_file():
        raise RuntimeError("soffice ended with %d: %s" % (
            p.returncode, p.stderr.decode("utf-8", "replace")[-500:]))
'''


class NotConverted(Exception):
    """No PDF; the text is a reason a person can read."""


def problem() -> str | None:
    """What this server lacks for converting documents, or None. Read-only."""
    try:
        head = app_launch.LAUNCHER.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ("the sandbox launcher is not installed, so documents are not converted. "
                f"An administrator installs it with {app_launch.HOW_TO_INSTALL}")
    except OSError as e:
        return f"the sandbox launcher cannot be read ({e.strerror}), so documents are not converted"
    m = re.search(r"^VERSION = (\d+)", head, re.M)
    if not m or int(m[1]) < NEEDS_VERSION:
        return ("the installed sandbox launcher is too old to run without a network, so documents "
                f"are not converted. An administrator refreshes it with {app_launch.HOW_TO_INSTALL}")
    if shutil.which("soffice", path="/usr/local/bin:/usr/bin:/bin") is None:
        return "LibreOffice is not installed on this server, so documents are not converted"
    return None


def _read_pdf(run_dir: Path) -> bytes:
    p = app_launch.plain_file(run_dir, "scratch", "document.pdf")
    if p is None:
        raise NotConverted("the document could not be converted")
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise NotConverted("the document could not be converted")
        data = f.read(MAX_OUT + 1)
    if len(data) > MAX_OUT:
        raise NotConverted("the converted document is too large to show")
    if not data.startswith(b"%PDF-"):
        raise NotConverted("the document could not be converted")
    return data


def _my_turn() -> bool:
    if _one.acquire(blocking=False):
        return True
    if not _waiting.acquire(blocking=False):
        return False
    try:
        return _one.acquire(timeout=WAIT_S)
    finally:
        _waiting.release()


def _bad(key: str, who: str, why: str) -> NotConverted:
    """Called while holding ``_one``."""
    if who:
        with _book:
            _failed_for[who] = [*_failed_for.get(who, []), time.monotonic()][-FAILS:]
    if len(_failed) >= 200:
        _failed.pop(next(iter(_failed)))
    _failed[key] = (time.monotonic(), why)
    return NotConverted(why)


def to_pdf(ext: str, raw: bytes, who: str = "") -> bytes:
    """The document as PDF, or NotConverted. ``ext`` like ".docx": LibreOffice
    picks its reader by it. ``who`` asks: one at a time, and not after FAILS
    documents that failed."""
    if not who:
        return _to_pdf(ext, raw, who)
    with _book:
        late = time.monotonic() - FAILED_S
        for w in [w for w, at in _failed_for.items() if at[-1] < late]:
            del _failed_for[w]
        if len([t for t in _failed_for.get(who, ()) if t > late]) >= FAILS:
            raise NotConverted("several of your documents could not be converted. Try again in a few minutes")
        if who in _asking:
            raise NotConverted("another document of yours is being converted. Try again in a minute")
        _asking.add(who)
    try:
        return _to_pdf(ext, raw, who)
    finally:
        with _book:
            _asking.discard(who)


def _to_pdf(ext: str, raw: bytes, who: str) -> bytes:
    from neo.domain import app_runner
    if not re.fullmatch(r"\.[a-z]{3,4}", ext):
        raise NotConverted("this kind of file is not converted")
    if len(raw) > MAX_IN:
        raise NotConverted("the document is too large to convert")
    why = problem()
    if why:
        log.warning("doc_convert: %s", why)
        raise NotConverted(why)
    key = hashlib.sha256(ext.encode() + raw).hexdigest()
    when, said = _failed.get(key, (0.0, ""))
    if said and time.monotonic() - when < FAILED_S:
        raise NotConverted(said)
    if not _my_turn():
        raise NotConverted("another document is being converted. Try again in a minute")
    run_dir = app_runner.RUNS_ROOT / f"doc_preview-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    try:
        app_runner.make_run_dir(run_dir)
        (run_dir / "files").mkdir(mode=0o700)
        name = "document" + ext
        app_runner.write_private(run_dir / "files" / name, raw)
        app_runner.write_private(run_dir / "script.py", _SCRIPT)
        app_runner.write_private(run_dir / "run.json", json.dumps({
            "slug": "doc_preview", "spec": {}, "kind": "python", "entry": "run", "files": [name],
            "params": {"file": name, "profile": _NO_LINKS}}))
        p = app_launch.launch(
            run_dir, timeout_s=LIMIT_S, proxy_url=None,
            argv0=None if app_launch.needed() else (str(app_launch.LAUNCHER),))
        refused = app_launch.refusal(p.returncode, p.stderr)
        if refused:
            log.warning("doc_convert: refused: %s", refused)
            raise NotConverted("the sandbox refused the conversion: " + refused)
        if p.returncode == 124:
            raise _bad(key, who, "the document took too long to convert")
        if p.returncode != 0:
            log.info("doc_convert: ended with %s: %s", p.returncode, p.stderr.strip()[-300:])
            if _NO_WALL in p.stderr:        # the server's fault, not the document's
                raise NotConverted(_NO_WALL)
            raise _bad(key, who, "the document could not be converted")
        try:
            return _read_pdf(run_dir)
        except NotConverted as e:
            raise _bad(key, who, str(e)) from None
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("doc_convert: %s: %s", type(e).__name__, e)
        raise NotConverted("the document could not be converted") from None
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)
        _one.release()
