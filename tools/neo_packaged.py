"""Shipping a change on an INSTALLED Neo (no git checkout).

A source checkout promotes by moving its deploy branch and restarting. An
installed Neo has no checkout: its code is a root-owned release directory that
only the updater may replace. This module is what differs, so that
neo_promote.py, selfmod_ship.py, selfmod_worktree.sh and the Settings routes
share one answer:

* the git repo is <NEO_DATA>/src.git (tools/neo_localmods.py owns its layout),
  and it is its own ``origin``, so every fetch and push the engine already does
  works with no network and no account anywhere;
* the deploy branch is ``local``: what this Neo runs = the release + the
  approved local changes, one merge commit per change;
* the gate is what an installed Neo can prove without the source test suites
  (they are not in the package): the changed code compiles, imports, the web
  app builds and Neo boots from the changed tree, and any tests in the tree run, all of
  it in the app sandbox (tools/change_box.py), never as the service user;
* landing a change is a request to the updater (root), which builds a release
  carrying it, switches, health-checks, and puts the old one back on failure.

Stdlib only; loaded by path like the engine itself.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

DEPLOY_BRANCH = "local"
GATE_VERSION = 2
# The whole check of one change in the sandbox: loading, its tests, starting Neo.
GATE_SECS = 3000
BOOT_SECS = int(os.environ.get("NEO_PACKAGED_BOOT_SECS") or 120)
# A handoff nobody settled in this long is dead (the updater's own unit is
# killed at 3600s).
HANDOFF_MAX_SECS = 4500
PICKUP_SECS = int(os.environ.get("NEO_PACKAGED_PICKUP_SECS") or 600)
# What must still import after any change, whichever file it touched.
CORE_MODULES = ("neo.web.app", "neo.web.session_worker", "neo.core.runner")

NOT_LISTENING = ("the updater on this server is not listening, so nothing was changed. Turn it on "
                 "once, as root: systemctl enable --now neo-updater.path. Then approve again.")


class Refused(Exception):
    """The change (or, with ``environmental``, the box) can't ship."""

    def __init__(self, msg: str, *, environmental: bool = False):
        super().__init__(msg)
        self.environmental = environmental


def _lm():
    name = "_neo_localmods"
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().with_name("neo_localmods.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


def _box():
    name = "_neo_change_box"
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().with_name("change_box.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


def packaged(home) -> bool:
    """Is HOME an installed release, not a git checkout?"""
    home = Path(home)
    return (home / "MANIFEST.json").is_file() and not (home / ".git").exists()


def git_repo(data) -> Path:
    v = (os.environ.get("NEO_LOCALMODS_REPO") or "").strip()
    return Path(v) if v else Path(data) / "src.git"


def _json(path: Path) -> dict:
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, body: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(body))
    os.replace(tmp, path)


# ---------------------------------------------------------------- the repo

def running(home) -> dict:
    """{version, base, head}: the release HOME runs; head = the local commit it
    carries, None when it is the release as published."""
    man = _json(Path(home) / "MANIFEST.json")
    loc = man.get("local") or {}
    ver = str(man.get("version") or "")
    return {"version": ver, "base": str(loc.get("base") or ver), "head": loc.get("head")}


def pristine_dir(home, base: str) -> Path:
    """The unmodified release BASE on this box."""
    home = Path(home)
    for d in (home, home.parent / "vendor", home.parent / "releases" / base,
              home.resolve().parent / base):
        man = _json(d / "MANIFEST.json")
        if man.get("version") == base and not man.get("local"):
            return d
    raise Refused(f"the unmodified release {base} is not on this server", environmental=True)


def update_busy(data) -> bool:
    """The updater has a request waiting or is switching releases."""
    data = Path(data)
    if (data / "update-request.json").exists():
        return True
    st = data / "update-status.json"
    try:
        fresh = time.time() - st.stat().st_mtime < 3600
    except OSError:
        return False
    return fresh and bool((_json(st).get("progress") or {}).get("active"))


@contextlib.contextmanager
def _setup_lock(data):
    d = Path(data) / "promote"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "packaged-setup.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def setup(home, data) -> Path:
    """The git repo of this installed Neo, ready to branch from: the running
    release is imported and ``local`` is exactly what runs. Cheap when nothing
    changed; safe to call from every entry point."""
    lm, repo = _lm(), git_repo(data)
    try:
        with _setup_lock(data):
            lm.ensure_repo(repo)
            if lm.git(repo, "config", "remote.origin.url", check=False).stdout.strip() != str(repo):
                lm.git(repo, "config", "remote.origin.url", str(repo))
                lm.git(repo, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
                lm.git(repo, "config", "receive.denyCurrentBranch", "ignore")
            run = running(home)
            base = lm._rev(repo, f"refs/tags/vendor/{run['base']}")
            if not base:
                lm.import_release(pristine_dir(home, run["base"]), run["base"], repo)
                base = lm._rev(repo, f"refs/tags/vendor/{run['base']}")
            local = lm._rev(repo, "refs/heads/local")
            want = lm._rev(repo, run["head"]) if run["head"] else base
            if run["head"] and not want:
                raise Refused("this Neo runs a local change its history does not have; "
                              "src.git was replaced or damaged", environmental=True)
            if local == want or update_busy(data):
                return repo            # mid-switch: what runs is about to change
            if not run["head"] and not _ancestor(repo, local, base):
                # Local changes exist and none are running: they were approved,
                # then an update went in while the setting was off. Bring them
                # along rather than drop them from the next change's base.
                r = lm.replay(pristine_dir(home, run["base"]), run["base"], repo, True)
                if not r.get("ok"):
                    names = "; ".join(f"{m['name']} ({', '.join(m.get('files') or [])})"
                                      for m in r.get("mods", []) if m["state"] == "conflict")
                    raise Refused("earlier local changes do not fit the installed release: "
                                  + (names or r.get("error") or "unknown"))
                want = r.get("head") or base
            lm.git(repo, "update-ref", f"refs/neo/was-local/{local[:12]}", local)
            lm.git(repo, "update-ref", "refs/heads/local", want, local)
            return repo
    except lm.ModsError as e:
        raise Refused(str(e), environmental=True) from e


def _ancestor(repo, a: str, b: str) -> bool:
    return _lm().git(repo, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def combined_release(repo, deploy: str, sha: str) -> str | None:
    """The newer release SHA merges the local changes into, or None for an
    ordinary change. Such a commit is judged, and installed, against that
    release: against DEPLOY it would seem to edit everything the release did."""
    lm = _lm()
    out = lm.git(repo, "for-each-ref", "--merged", sha, "--no-merged", deploy,
                 "--format=%(refname:strip=3)", "refs/tags/vendor").stdout.split()
    # vendor is linear, so the newest is the one that contains the others.
    top = None
    for v in out:
        if top is None or _ancestor(repo, f"refs/tags/vendor/{top}", f"refs/tags/vendor/{v}"):
            top = v
    return top


def judged_from(repo, deploy: str, sha: str) -> str:
    """The commit SHA's own changes are measured against."""
    v = combined_release(repo, deploy, sha)
    return _lm()._rev(repo, f"refs/tags/vendor/{v}") if v else deploy


# ---------------------------------------------------------------- the gate

_MARKER = re.compile(rb"^(<{7} |>{7} )", re.M)


def _unresolved(repo, base: str, sha: str) -> list[str]:
    """Files SHA changed that still hold git's conflict markers."""
    lm, bad = _lm(), []
    for s, p in lm.changed_paths(repo, base, sha):
        if s == "D":
            continue
        b = subprocess.run(["git", "--git-dir", str(repo), "show", f"{sha}:{p}"],
                           capture_output=True, timeout=60, env=lm._env()).stdout
        if _MARKER.search(b):
            bad.append(p)
    return bad


def check_paths(repo, deploy: str, sha: str) -> None:
    """Refuse what the updater would refuse, before anyone is asked."""
    lm, base = _lm(), judged_from(repo, deploy, sha)
    if base != deploy and (left := _unresolved(repo, base, sha)):
        raise Refused("the combined version still has unresolved conflicts in: "
                      + ", ".join(left[:8]))
    deploy = base
    paths = [p for _s, p in lm.changed_paths(repo, deploy, sha)]
    bad = lm.protected_paths(paths) + lm.release_only_changes(repo, deploy, sha)
    if bad:
        raise Refused("this change edits files only a Neo release may change (the installer, "
                      "service units, package lists): " + ", ".join(bad[:8]))
    built = [p for p in paths if p.startswith("web/dist/")]
    if built:
        raise Refused("this change commits built web files. Edit web/src instead; the server "
                      "builds the app itself: " + ", ".join(built[:4]))
    modes = {}
    for line in lm.git(repo, "ls-tree", "-r", "-z", sha).stdout.split("\0"):
        if line:
            meta, path = line.split("\t", 1)
            modes[path] = meta.split()[0]
    odd = [p for p in paths if p in modes and modes[p] not in ("100644", "100755")]
    if odd:
        raise Refused("a local change may only add ordinary files: " + ", ".join(odd[:4]))


def _clean_env(tree: Path, scratch: Path, **extra) -> dict:
    """An environment with nothing of this Neo in it: no secrets, no databases,
    no token. Unset VULCAN_ENV also blocks every outbound send."""
    home, data = scratch / "home", scratch / "data"
    home.mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    envf = scratch / "neo.env"
    envf.touch()
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(home),
           "TMPDIR": str(scratch), "NEO_HOME": str(tree), "NEO_DATA": str(data),
           "NEO_ENV_FILE": str(envf), "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONUNBUFFERED": "1", "VULCAN_ENV": "test", "NEO_ALLOW_ANY_BRANCH": "1"}
    env.update(extra)
    return env


_IMPORT = r"""
import importlib, json, sys, traceback
out = {}
for m in sys.argv[1:]:
    try:
        importlib.import_module(m)
        out[m] = None
    except BaseException as e:
        out[m] = (type(e).__name__ + ": " + str(e) + " @ "
                  + "; ".join(f"{f.filename}:{f.lineno}" for f in traceback.extract_tb(e.__traceback__)[-2:]))
print("\n@@" + json.dumps(out))
"""


def _imports(py: str, tree: Path, mods: list[str], scratch: Path) -> dict:
    p = subprocess.run([py, "-c", _IMPORT, *mods], cwd=str(tree), capture_output=True,
                       text=True, timeout=600, env=_clean_env(tree, scratch))
    line = [ln for ln in p.stdout.splitlines() if ln.startswith("@@")]
    if not line:
        return {m: f"the import check died (exit {p.returncode}): {p.stderr.strip()[-300:]}"
                for m in mods}
    return json.loads(line[-1][2:])


def _module(path: str) -> str | None:
    """The importable neo.* name of PATH. The voice service has its own venv
    and import root; its files are compiled, not imported, here."""
    if (not path.startswith("neo/") or not path.endswith(".py")
            or path.startswith("neo/channels/voice/") or path.endswith("/__main__.py")
            or "/tests/" in path or path.rsplit("/", 1)[-1].startswith(("test_", "conftest"))):
        return None
    parts = path[:-3].split("/")
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) if all(x.isidentifier() for x in parts) else None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def boot_check(py: str, tree: Path, scratch: Path, secs: int = 0) -> str | None:
    """Start the web app from TREE on a spare port with empty data. None when
    it answers healthy, else why not."""
    port, log = _free_port(), scratch / "boot.log"
    env = _clean_env(tree, scratch / "boot", VULCAN_HOST="127.0.0.1", VULCAN_PORT=str(port))
    with open(log, "wb") as fh:
        p = subprocess.Popen([py, "-m", "neo.web"], cwd=str(tree), env=env, stdout=fh,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True)
    last, end = "no answer", time.monotonic() + (secs or BOOT_SECS)
    try:
        while time.monotonic() < end:
            if p.poll() is not None:
                last = f"it exited {p.returncode}"
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
                    body = json.loads(r.read() or b"{}")
                if body.get("ok"):
                    return None
                last = json.dumps(body)[:300]
            except Exception as e:  # noqa: BLE001 — not up yet
                last = f"{type(e).__name__}: {str(e)[:120]}"
            time.sleep(0.5)
    finally:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            p.wait(10)
    tail = log.read_text(errors="replace").strip()[-900:]
    return f"{last}\n{tail}"


# What runs in the sandbox: this file's own judge(), on the change's tree.
_JUDGE = r'''
def work(app):
    import importlib.util, shutil
    spec = importlib.util.spec_from_file_location("neo_packaged", app.file("neo_packaged.py"))
    pk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pk)
    unpack("tree.tar", HERE / "tree")
    d = Path(tempfile.mkdtemp(prefix="neo-gate-"))      # short: unix sockets live here
    try:
        return pk.judge(app.params["py"], HERE / "tree", Path(app.params["home"]),
                        app.params["pys"], d)
    except pk.Refused as e:
        return {"refused": str(e)[-3000:], "environmental": e.environmental}
    finally:
        shutil.rmtree(d, ignore_errors=True)
'''


def judge(py: str, tree: Path, home: Path, pys: list[str], work: Path) -> dict:
    """Does the code of TREE compile, load, pass its own tests and start Neo?
    IN THE SANDBOX ONLY (tools/change_box.py): it runs the change."""
    if (home / ".venv").exists():
        os.symlink((home / ".venv").resolve(), tree / ".venv")
    bad = []
    for p in pys:
        try:
            compile((tree / p).read_bytes(), p, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as e:
            bad.append(f"{p}: {e}")
    if bad:
        raise Refused("this change does not compile:\n  " + "\n  ".join(bad[:10]))
    mods = list(dict.fromkeys([m for m in map(_module, pys) if m] + list(CORE_MODULES)))
    got = {m: e for m, e in _imports(py, tree, mods, work / "imp").items() if e}
    if got:   # only what THIS change broke counts
        was = _imports(py, home, list(got), work / "imp0")
        there = {_module(p) for p in pys if (home / p).is_file()} | set(CORE_MODULES)
        got = {m: e for m, e in got.items() if m not in there or not was.get(m)}
    if got:
        raise Refused("this change breaks loading Neo:\n  "
                      + "\n  ".join(f"{m}: {e}" for m, e in list(got.items())[:8]))
    tests = _run_tests(py, tree, pys, work)
    why = boot_check(py, tree, work)
    if why:
        if boot_check(py, home, work / "base"):
            raise Refused(f"the boot check fails on the running release too, so it can't "
                          f"judge this change:\n{why}", environmental=True)
        raise Refused(f"Neo does not start with this change: {why}")
    return {"tests": tests}


def _pack(tree: Path, out: Path) -> None:
    """The checked-out files as they are, not `git archive`: that one leaves out
    what a .gitattributes in the change tells it to."""
    import tarfile
    with tarfile.open(out, "w") as tf:
        for p in sorted(tree.iterdir()):
            if p.name != ".git":
                tf.add(p, arcname=p.name)


def _in_box(py: str, tree_tar: Path, home: Path, pys: list[str]) -> int:
    """judge() in the sandbox. How many tests of its own the change passed."""
    box = _box()
    try:
        with box.run(_JUDGE, {"tree.tar": tree_tar, "neo_packaged.py": Path(__file__).resolve()},
                     {"py": py, "home": str(home), "pys": pys}, secs=GATE_SECS) as (got, _file):
            if got.get("refused"):
                raise Refused(str(got["refused"]), environmental=got.get("environmental") is True)
            n = got.get("tests")
            if type(n) is not int or n < 0:
                raise Refused("the check of this change gave no usable answer")
            return n
    except box.NoBox as e:
        raise Refused("this change was not checked, because its code only runs in the sandbox: "
                      + str(e), environmental=True) from None
    except box.Stopped as e:
        raise Refused(f"the check of this change did not finish: {e}") from None


def gate(home, repo, deploy: str, sha: str, py: str) -> str:
    """Prove SHA on this box. Returns the note for the card; raises Refused.
    None of the change's own code runs here: see tools/change_box.py."""
    lm, home = _lm(), Path(home)
    release = combined_release(repo, deploy, sha)
    if release:            # tested on the release it will run on, not today's
        home, deploy = pristine_dir(home, release), judged_from(repo, deploy, sha)
        if (home / ".venv/bin/python").exists():
            py = str(home / ".venv/bin/python")
    changes = lm.changed_paths(repo, deploy, sha)
    files = [p for s, p in changes if s != "D"]
    tree_id = lm.git(repo, "rev-parse", f"{sha}^{{tree}}").stdout.strip()
    memo = Path(repo).parent / "promote" / "packaged-gate.json"
    seen = _json(memo)
    key = f"{GATE_VERSION}:{running(home)['version']}:{deploy}:{tree_id}"
    if seen.get("key") == key:
        return str(seen["note"])
    work = Path(tempfile.mkdtemp(prefix="neo-gate-"))
    tree, notes = work / "tree", []
    try:
        try:
            lm.git(repo, "worktree", "add", "-q", "--detach", str(tree), sha)
        except lm.ModsError as e:
            raise Refused(str(e), environmental=True) from e
        _pack(tree, work / "tree.tar")
        pys = [p for p in files if p.endswith(".py")]
        ran = _in_box(py, work / "tree.tar", home.resolve(), pys)
        notes.append(f"{len(pys)} Python file(s) compile and load")
        if ran:
            notes.append(f"{ran} test(s) of its own pass")
        if lm._web_changed(changes):
            try:
                lm.build_dist(sha, repo)
            except lm.ModsError as e:
                raise Refused(str(e), environmental=isinstance(e, lm.NoSandbox)) from e
            notes.append("web app builds")
        notes.append("Neo starts and answers healthy with it")
    finally:
        lm.git(repo, "worktree", "remove", "--force", str(tree), check=False)
        shutil.rmtree(work, ignore_errors=True)
        lm.git(repo, "worktree", "prune", check=False)
    note = "; ".join(notes)
    with contextlib.suppress(OSError):
        _write_json(memo, {"key": key, "note": note})
    return note


def _run_tests(py: str, tree: Path, pys: list[str], work: Path) -> int:
    """How many passed of the tests this change carries (the package ships none of Neo's own)."""
    mine = [p for p in pys if p.rsplit("/", 1)[-1].startswith("test_")]
    if not mine:
        return 0
    r = subprocess.run([py, "-m", "pytest", "-q", "-p", "no:cacheprovider", *mine],
                       cwd=str(tree), capture_output=True, text=True, timeout=1800,
                       env=_clean_env(tree, work / "tests"))
    out = (r.stdout + r.stderr).strip()
    m = re.search(r"(\d+) passed", out)
    if r.returncode != 0 or not m:
        raise Refused(f"this change's own tests fail (exit {r.returncode}):\n{out[-1200:]}")
    return int(m.group(1))


# ---------------------------------------------------------------- landing it

def merge_commit(repo, deploy: str, sha: str, message: str, who: tuple[str, str]) -> str:
    """One merge on top of DEPLOY (``local``, or the change shipping just before
    this one) = one local change (what a later release replays)."""
    lm = _lm()
    tree = f"{sha}^{{tree}}"
    if not _ancestor(repo, deploy, sha):
        r = lm.git(repo, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                   deploy, sha, check=False)
        if r.returncode == 1:
            files = ", ".join(r.stdout.split("\n")[1:6]).strip(", ")
            raise Refused(f"this change clashes with one shipping in the same batch, in {files}")
        if r.returncode:
            raise Refused(f"git could not merge this change: {r.stderr.strip()[-300:]}",
                          environmental=True)
        tree = r.stdout.split("\n")[0].strip()
    env = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER")
           for k, v in zip(("NAME", "EMAIL"), who)}
    return lm.git(repo, "commit-tree", tree, "-p", deploy, "-p", sha,
                  "-m", message, env=env).stdout.strip()


def _handoff(data) -> Path:
    return Path(data) / "promote" / "handoff.json"


def in_flight(data, branch: str | None = None) -> bool:
    """A change is with the updater. The engine that asked is usually dead by
    then (the switch restarts the service it ran under)."""
    h = _json(_handoff(data))
    if not h or time.time() - float(h.get("at") or 0) > HANDOFF_MAX_SECS:
        return False
    return branch is None or branch in [h.get("branch")] + [x.get("branch") for x in also(data, h.get("approval_id"))]


def also(data, approval_id) -> list[dict]:
    """The other approvals riding on request APPROVAL_ID: [{id, branch, sha}]."""
    h = _json(_handoff(data))
    return list(h.get("also") or []) if h.get("approval_id") == approval_id else []


def request(data, *, branch: str, sha: str, by: str, approval_id: int, also=(),
            release: str | None = None) -> None:
    """Ask the updater for commit SHA. Never replaces another request.
    RELEASE: the waiting release a combined version goes on."""
    data, req = Path(data), Path(data) / "update-request.json"
    end = time.monotonic() + PICKUP_SECS
    while req.exists():
        if time.monotonic() > end:
            raise Refused(NOT_LISTENING,
                          environmental=True)
        time.sleep(1)
    _write_json(_handoff(data), {"branch": branch, "sha": sha, "approval_id": approval_id,
                                 "also": list(also), "at": time.time()})
    _write_json(req, {"action": "apply-local", "sha": sha, "branch": branch, "by": by,
                      "approval_id": approval_id, **({"release": release} if release else {})})


def wait(data, approval_id: int, sha: str) -> dict:
    """The updater's result for this request ({ok, version, rolled_back, error})."""
    data, req = Path(data), Path(data) / "update-request.json"
    start = time.monotonic()
    while True:
        r = _json(data / "update-status.json").get("local_change") or {}
        if r.get("approval_id") == approval_id and r.get("sha") == sha and r.get("finished_at"):
            return r
        waited = time.monotonic() - start
        if waited > PICKUP_SECS and _json(req).get("approval_id") == approval_id:
            with contextlib.suppress(FileNotFoundError):
                req.unlink()
            clear_handoff(data, approval_id)
            raise Refused(NOT_LISTENING,
                          environmental=True)
        if waited > HANDOFF_MAX_SECS:
            clear_handoff(data, approval_id)
            raise Refused("the updater never reported back on this change",
                          environmental=True)
        time.sleep(1)


def clear_handoff(data, approval_id) -> None:
    if _json(_handoff(data)).get("approval_id") == approval_id:
        with contextlib.suppress(OSError):
            _handoff(data).unlink()


def landed(repo, sha: str) -> None:
    """``local`` follows what now runs."""
    lm = _lm()
    cur = lm._rev(repo, "refs/heads/local")
    if cur != sha and _ancestor(repo, cur, sha):
        lm.git(repo, "update-ref", "refs/heads/local", sha, cur)


# ------------------------------------- a release and a local change that clash

def waiting(home, data) -> str | None:
    """The release whose install paused because local changes clash with it."""
    lm = _json(Path(data) / "update-status.json").get("localmods") or {}
    ver = str(lm.get("version") or "")
    if (lm.get("ok") is not False or not ver or ver == running(home)["base"]
            or not any(m.get("state") == "conflict" for m in lm.get("mods") or [])):
        return None
    return ver


def _clone(repo, branch: str, start: str, dest: str) -> Path:
    lm, d = _lm(), Path(dest)
    if lm._rev(repo, f"refs/heads/{branch}"):
        raise Refused(f"branch {branch} already exists. Pick a different name.")
    # A clone, not a worktree: the engine moves branches in src.git, and a
    # worktree would see its own branch move underneath it.
    d.parent.mkdir(parents=True, exist_ok=True)
    lm.git(repo, "clone", "-q", "-o", "origin", "--branch", DEPLOY_BRANCH, str(repo), str(d))
    lm.git(repo, "checkout", "-q", "-b", branch, start, cwd=d)
    return d


def combine(home, data, repo, dest: str, branch: str | None = None) -> dict:
    """A working copy of the waiting release with the local changes merged in,
    stopped before the commit. ``conflicts``: the files left to settle."""
    lm, ver = _lm(), waiting(home, data)
    if not ver:
        raise Refused("no release is waiting on a local change")
    base = lm._rev(repo, f"refs/tags/vendor/{ver}")
    if not base:
        raise Refused(f"release {ver} is not on this server any more; check for updates")
    if not branch:
        branch = stem = f"selfmod/combine-{ver}"
        n = 1
        while lm._rev(repo, f"refs/heads/{branch}"):
            n += 1
            branch = f"{stem}-{n}"
    d = _clone(repo, branch, base, dest)
    r = lm.git(repo, "merge", "--no-commit", "--no-ff", f"origin/{DEPLOY_BRANCH}", cwd=d, check=False)
    files = lm.git(repo, "diff", "--name-only", "--diff-filter=U", cwd=d).stdout.splitlines()
    if r.returncode and not files:
        raise Refused(f"git could not merge: {(r.stderr or r.stdout).strip()[-300:]}",
                      environmental=True)
    return {"dir": str(d), "branch": branch, "release": ver, "conflicts": files}


def combine_done(repo, dest: str, by: str) -> str:
    """Commit and push the settled merge in DEST. Returns its branch."""
    lm, d = _lm(), Path(dest)
    branch = lm.git(repo, "symbolic-ref", "--short", "HEAD", cwd=d).stdout.strip()
    if not branch.startswith("selfmod/"):
        raise Refused(f"{branch} is not a selfmod branch")
    left = [p for p in lm.git(repo, "diff", "--name-only", "HEAD", cwd=d).stdout.splitlines()
            if (d / p).is_file() and _MARKER.search((d / p).read_bytes())]
    if left:
        raise Refused("still unresolved: " + ", ".join(left[:8]))
    lm.git(repo, "add", "-A", cwd=d)
    if lm.git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=d, check=False).returncode == 0 \
            or lm.git(repo, "diff", "--cached", "--quiet", cwd=d, check=False).returncode:
        # The release HEAD sits on; not the branch name, which may end in "-2".
        tags = lm.git(repo, "tag", "--points-at", "HEAD", "vendor/*", cwd=d).stdout.split()
        ver = tags[0].split("/", 1)[1] if tags else "(new release)"
        lm.git(repo, "commit", "-q", "-m",
               f"Local changes combined with Neo {ver}\n\nAuthorized-By: {by}\n"
               f"Agent: Neo\nAgent-Operator: {by}", cwd=d)
    lm.git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{branch}", cwd=d)
    return branch


# ---------------------------------------------------------------- suggesting a change to Neo

def suggestion(repo, sha: str) -> dict:
    """One approved local change as a patch on the release it runs on, alone:
    what a pull request to Neo's own repository would contain. Reads only."""
    lm = _lm()
    mod = next((m for m in lm.list_mods(repo) if m["sha"] == sha), None)
    if not mod:
        raise Refused("that change is not on this server any more")
    base = lm._rev(repo, "refs/heads/vendor")
    raw = lm.git(repo, "diff", "--binary", "--full-index", "--no-renames", f"{sha}^1", sha).stdout
    with tempfile.TemporaryDirectory(prefix="neo-suggest-") as d:
        idx = {"GIT_INDEX_FILE": str(Path(d) / "index")}
        lm.git(repo, "read-tree", base, env=idx)
        p = lm.git(repo, "apply", "--cached", "--3way", "-", check=False, env=idx, inp=raw)
        if p.returncode:
            raise Refused("this change builds on another change made on this server, so it "
                          "cannot be suggested on its own")
        tree = lm.git(repo, "write-tree", env=idx).stdout.strip()
    files, texts = [], []
    for status, path in lm.changed_paths(repo, base, tree):
        files.append(path)
        texts.append((path, *(b"" if skip else subprocess.run(
            ["git", "--git-dir", str(repo), "show", f"{rev}:{path}"],
            capture_output=True, timeout=60, env=lm._env()).stdout
            for rev, skip in ((base, status == "A"), (tree, status == "D")))))
    if not files:
        raise Refused("this Neo release already contains this change")
    return {"sha": sha, "title": mod["name"], "files": files, "texts": texts,
            "patch": lm.git(repo, "diff", "--binary", "--full-index", "--no-renames", base, tree).stdout}


# ---------------------------------------------------------------- CLI

def _this() -> tuple[Path, Path]:
    root = Path(__file__).resolve().parents[1]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from neo.core import paths  # noqa: WPS433 (stdlib-only)
    return Path(paths.home()), Path(paths.data())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="An installed Neo's own source repo.")
    ap.add_argument("cmd", choices=("setup", "new", "combine", "combine-done"))
    ap.add_argument("--branch")
    ap.add_argument("--dir")
    ap.add_argument("--authorized-by")
    ap.add_argument("--task")
    a = ap.parse_args(argv)
    home, data = _this()
    try:
        if not packaged(home):
            raise Refused(f"{home} is not an installed release")
        lm = _lm()
        if lm.mods_allowed() is False:
            raise Refused("changing Neo's own code is off on this server; the owner can turn it "
                          "on in Settings > Updates (Let Neo change itself)")
        repo = setup(home, data)
        if a.cmd == "setup":
            print(repo)
            return 0
        if a.cmd == "combine":
            if not a.dir:
                ap.error("combine needs --dir")
            print(json.dumps(combine(home, data, repo, a.dir, a.branch)))
            return 0
        if a.cmd == "combine-done":
            if not a.dir or not a.authorized_by:
                ap.error("combine-done needs --dir and --authorized-by")
            branch = combine_done(repo, a.dir, a.authorized_by)
            return subprocess.run(
                [sys.executable, str(Path(__file__).with_name("neo_promote.py")), "--branch", branch,
                 "--check", *(["--task", a.task] if a.task else [])]).returncode
        if not a.branch or not a.dir:
            ap.error("new needs --branch and --dir")
        _clone(repo, a.branch, f"origin/{DEPLOY_BRANCH}", a.dir)
        print(a.dir)
        return 0
    except Refused as e:
        print(f"refusing: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
