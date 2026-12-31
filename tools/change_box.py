"""Run the code of a change to Neo away from Neo, on an INSTALLED Neo.

Checking a change means running it: importing it, running its tests, starting
Neo from it, building its web app. That happens before anybody approved it and
again while it ships. As the service user it could read every credential and
database of this Neo, so it runs in the sandbox stored apps run in (the root-owned
launcher, tools/app_launcher_root.py): another user, no network, the data
directory hidden, limits on time, memory and disk.

WITHOUT THE SANDBOX NOTHING RUNS. There is no fallback to this account.

The answer comes from a place the change controls, so a hostile change can
forge "it works". It cannot reach anything by doing so: the check finds
mistakes, the person who approves judges intent.

Stdlib only; loaded by path like neo_localmods.py.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Goes before every script below. systemd leaves out a private network it
# cannot make, without an error, so the script looks before it touches the change.
_ALONE = '''
import json, os, subprocess, sys, tempfile
from pathlib import Path
HERE = Path(os.environ["ECHO_APP_RUN_DIR"])


def networked():
    with open("/proc/self/net/dev") as f:
        others = {ln.split(":")[0].strip() for ln in f if ":" in ln} - {"lo"}
    return "this server cannot take the network away from the sandbox" if others else ""


def unpack(name, into):
    into.mkdir(parents=True, exist_ok=True)
    subprocess.run(["tar", "-xf", str(HERE / "files" / name), "-C", str(into), "--no-same-owner"],
                   check=True, stdin=subprocess.DEVNULL, capture_output=True)
    os.unlink(HERE / "files" / name)      # the sandbox's disk is small


def run(app):
    why = networked()
    return {"server": why} if why else work(app)
'''


class NoBox(Exception):
    """The sandbox did not run it: this server's fault, not the change's."""


class Stopped(Exception):
    """It ran, and did not come to an answer."""


def _launch_mod():
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from neo.domain import app_launch     # stdlib-only
    return app_launch


def _runs_root() -> Path:
    from neo.core import paths
    return paths.runtime_dir("app-runs")


def _private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


@contextlib.contextmanager
def run(script: str, files: dict[str, Path], params: dict, *, secs: int):
    """Run ``script`` (it defines ``work(app)``) on FILES. Yields (what work
    returned, a function that gives the path of a plain file it left in scratch/)."""
    al = _launch_mod()
    root = _runs_root()
    box = root / f"neo_change-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    try:
        try:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            box.mkdir(mode=0o700)
            (box / "files").mkdir(mode=0o700)
            for name, src in files.items():
                try:
                    os.link(src, box / "files" / name)
                except OSError:
                    shutil.copyfile(src, box / "files" / name)
            _private(box / "script.py", (_ALONE + script).encode())
            _private(box / "run.json", json.dumps({
                "slug": "neo_change", "spec": {}, "kind": "python", "entry": "run",
                "files": sorted(files), "params": params}).encode())
            p = al.launch(box, timeout_s=secs, proxy_url=None, alone="change",
                          argv0=None if al.needed() else (str(al.LAUNCHER),))
        except subprocess.TimeoutExpired:
            raise Stopped(f"it took longer than {secs // 60} minutes") from None
        except OSError as e:
            raise NoBox(f"the sandbox could not be prepared: {e.strerror or e}") from None
        why = al.refusal(p.returncode, p.stderr)
        if why:
            if "bad proxy address" in why:     # an older launcher does not know "change"
                why = ("the installed sandbox launcher is too old. An administrator refreshes "
                       f"it with {al.HOW_TO_INSTALL}")
            raise NoBox(why.replace("app scripts cannot start", "a change to Neo cannot be checked"))
        if p.returncode == 124:
            raise Stopped(f"it took longer than {secs // 60} minutes")
        if p.returncode == 70:                 # the launcher's own failure
            raise NoBox(p.stderr.strip()[-400:] or "the sandbox could not start")
        try:
            got = json.loads(al.read_result(box / "result.json") or "null")
        except ValueError:
            got = None
        if not isinstance(got, dict) or not got.get("ok") or not isinstance(got.get("result"), dict):
            err = str(got.get("error") or "") if isinstance(got, dict) else ""
            raise Stopped(f"it ended early (code {p.returncode}): "
                          + (err or p.stderr).strip()[-600:])
        out = got["result"]
        if out.get("server"):
            raise NoBox(str(out["server"])[:400])
        yield out, lambda name: al.plain_file(box, "scratch", name)
    finally:
        shutil.rmtree(box, ignore_errors=True)
