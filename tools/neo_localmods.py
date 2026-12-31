#!/usr/bin/env python3
"""Local-mods patch queue: keep an instance's own code changes across releases.

An instance that allows self-modification (org setting ``allow_neo_mods``)
keeps its changes as COMMITS, not as a dirty tree, in one bare repo::

    $NEO_DATA/src.git                (override: NEO_LOCALMODS_REPO)
      vendor   one commit per imported release, linear, tagged vendor/<version>
      local    vendor + this instance's mods (one commit per mod)

Mods are exactly ``local --not vendor``: every commit on ``local`` that no
release contains. Each new release is imported onto ``vendor`` and the mods
are replayed onto it, one at a time, and each is classified:

    applied           the change applied cleanly and is still needed
    already-upstream  the release already contains it (the replay is empty)
    conflict          it no longer applies; the update must pause

Commands (JSON on stdout with --json; exit 0 ok, 1 conflict, 3 refused):

    import-release --release-dir DIR [--version V]   advance vendor to DIR
    record --from-dir DIR --name "what changed"      snapshot DIR as a mod on local
    replay --release-dir DIR [--version V]           import + replay -> a patched tree
    accept --version V                               local := the replayed result
    export --version V --head SHA                    tar of SHA's changes to release V
    status                                           vendor version + pending mods

The updater (workstream B) calls, only when allow_neo_mods is on::

    python3 <release>/tools/neo_localmods.py replay --release-dir <dir> --json
    -> {"ok": bool, "mods": [{"name", "state", "sha"}], "tree": <dir> | null}

``tree`` is null when there are no mods (run the release as shipped). It is a
git worktree of the release WITH the mods applied otherwise; untracked build
products (.venv, node_modules, __pycache__) are not in it. On any conflict
``ok`` is false, ``tree`` is null and nothing is left half-applied.
After a successful flip, ``accept`` moves ``local`` onto the new base so the
next replay starts from it (optional: replaying from the old ``local`` gives
the same answer, already-upstream detection makes it idempotent).

No network, no DB writes, no Neo imports beyond reading the org gate.
"""
from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
IDENT = ["-c", "user.name=Neo local mods", "-c", "user.email=neo-localmods@localhost",
         "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false"]
# Build products and caches never become part of a release commit or a mod.
SKIP = (":(exclude,glob)**/.venv/**", ":(exclude,glob)**/node_modules/**",
        ":(exclude,glob)**/__pycache__/**", ":(exclude,glob)**/*.pyc",
        # Written per install, not part of any release (an installed release
        # carries its layout file and its venv as a symlink).
        ":(exclude).neo-layout", ":(exclude,glob)**/.venv",
        ":(exclude,glob).git", ":(exclude,glob)**/.git/**")
VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,80}$")
KEEP_TREES = 3
KEEP_DISTS = 5
# What a local change may never touch: files root executes or trusts, and the
# release's own identity. neo_update.py holds the same rule and is the one that
# enforces it as root; this copy lets a change be refused before anybody is
# asked to approve it (test_installed_localmods.py pins the two together).
PROTECTED = ("neo/install/", "deploy/", "MANIFEST.json", ".neo-layout", ".git",
             "requirements.txt", "requirements-lock.txt",
             "neo/channels/voice/requirements.txt",
             "neo/channels/voice/requirements-lock.txt",
             "neo/web/static/desktop/downloads.json")


def protected_paths(paths) -> list[str]:
    """The PATHS a local change may not touch."""
    bad = []
    for p in paths:
        parts = p.split("/")
        if any(p.startswith(x) if x.endswith("/") else (p == x or p.startswith(x + "/"))
               for x in PROTECTED) or ".venv" in parts or ".git" in parts:
            bad.append(p)
    return bad


# Files root runs, so only a signed release may change them. Not in PROTECTED:
# export() compares against the last signed release, so there a file that is
# already running and has not changed would refuse every later change.
# The web package lists are here for another reason: building a change installs
# and runs what they name, and a person cannot judge a package from its name.
WEB_PACKAGES = ("web/package.json", "web/package-lock.json", "web/npm-shrinkwrap.json",
                "web/.npmrc", "web/native-")
RELEASE_ONLY = ("tools/app_launcher_", "tools/turn_users_provision.sh",
                "tools/turn_stop_root.py",
                "tools/install_web_standby.sh", "tools/nginx/",
                "tools/managed_settings_install.py", "tools/turn_firewall.py",
                *WEB_PACKAGES)


def release_only(path: str) -> bool:
    """A .gitattributes anywhere can leave files, such as the web package list,
    out of what `git archive` hands to the build."""
    return path.startswith(RELEASE_ONLY) or path.split("/")[-1] == ".gitattributes"


def release_only_changes(repo, old: str, new: str) -> list[str]:
    """RELEASE_ONLY files NEW adds or edits compared with OLD. Removing one is
    fine, except a web package list: without it npm takes the newest of everything."""
    return [p for st, p in changed_paths(repo, old, new)
            if (p.startswith(WEB_PACKAGES) if st == "D" else release_only(p))]


class ModsError(Exception):
    """Refusal: the caller must not proceed (exit 3)."""


class NoSandbox(ModsError):
    """This server cannot run a change's own build away from Neo's account."""


# ---------------------------------------------------------------- plumbing

def data_root() -> Path:
    """NEO_DATA (env, else the .neo-layout file), via neo.core.paths."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from neo.core import paths  # noqa: WPS433  (stdlib-only)
    return paths.data()


def repo_path() -> Path:
    v = os.environ.get("NEO_LOCALMODS_REPO", "").strip()
    return Path(v) if v else data_root() / "src.git"


def leave_root(repo: Path) -> None:
    """Started as root, carry on as the user who owns the data directory.

    Neo itself writes this repo later, as that user: one made by root here
    would refuse every change it ships. Updaters up to 2026.12.24.1 run the new
    release's copy of this file as root, so the fix has to live in this file."""
    if os.geteuid() != 0:
        return
    at = Path(repo).absolute().parent
    while not at.exists():
        at = at.parent
    uid = at.stat().st_uid
    if uid == 0:
        return
    who = pwd.getpwuid(uid)
    os.initgroups(who.pw_name, who.pw_gid)
    os.setgid(who.pw_gid)
    os.setuid(uid)
    os.environ.update(HOME=who.pw_dir, USER=who.pw_name, LOGNAME=who.pw_name)


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    """A program of the service user's, away from the terminal an administrator may
    have started this on: that account can take over what it runs."""
    if kw.get("input") is None:
        kw["stdin"] = subprocess.DEVNULL
    return subprocess.run(cmd, start_new_session=True, **kw)


def trees_dir(repo: Path) -> Path:
    v = os.environ.get("NEO_LOCALMODS_TREES", "").strip()
    return Path(v) if v else repo.parent / "localmods-trees"


def _env(extra: dict | None = None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    if extra:
        env.update(extra)
    return env


def _build_env(home: Path) -> dict:
    """For npm and the build: they run the change's own code and that of its
    packages, usually before anybody approved it. So nothing of this Neo is in
    it, and a home folder of its own; only what the network here needs stays."""
    keep = {"PATH", "LANG", "TZ", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS",
            "SSL_CERT_FILE", "NPM_CONFIG_REGISTRY"}
    home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    return {"PATH": os.defpath, **env, "LC_ALL": "C", "CI": "1", "HOME": str(home),
            "TMPDIR": str(home)}


def git(repo: Path, *args: str, cwd: Path | None = None, check: bool = True,
        env: dict | None = None, inp: str | None = None) -> subprocess.CompletedProcess:
    cmd = ["git", *IDENT]
    if cwd is None:
        cmd += ["--git-dir", str(repo)]
    cmd += list(args)
    p = _run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                       text=True, env=_env(env), input=inp, timeout=600)
    if check and p.returncode != 0:
        raise ModsError(f"git {args[0]} failed: {(p.stderr or p.stdout).strip()[-400:]}")
    return p


def _rev(repo: Path, ref: str) -> str | None:
    p = git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False)
    return p.stdout.strip() or None


def ensure_repo(repo: Path | None = None) -> Path:
    repo = repo or repo_path()
    if not (repo / "HEAD").is_file():
        repo.mkdir(parents=True, exist_ok=True)
        _run(["git", "init", "-q", "--bare", str(repo)], check=True,
                       capture_output=True, env=_env())
        git(repo, "symbolic-ref", "HEAD", "refs/heads/local")
    return repo


def _snapshot_tree(repo: Path, src: Path) -> str:
    """The git tree id of directory SRC, ignoring .gitignore (a release ships built files)."""
    src = Path(src).resolve()
    if not src.is_dir():
        raise ModsError(f"not a directory: {src}")
    with tempfile.TemporaryDirectory(prefix="neo-mods-idx-") as td:
        env = {"GIT_INDEX_FILE": str(Path(td) / "index"), "GIT_WORK_TREE": str(src)}
        git(repo, "add", "-A", "-f", "--", ".", *SKIP, env=env)
        return git(repo, "write-tree", env=env).stdout.strip()


def _commit(repo: Path, tree: str, parent: str | None, message: str) -> str:
    args = ["commit-tree", tree, "-m", message]
    if parent:
        args += ["-p", parent]
    return git(repo, *args).stdout.strip()


def release_version(release_dir: Path, version: str | None = None) -> str:
    if not version:
        try:
            version = json.loads((Path(release_dir) / "MANIFEST.json").read_text()).get("version")
        except (OSError, ValueError):
            version = None
    if not version:
        name = Path(release_dir).resolve().name
        version = name[len("neo-"):] if name.startswith("neo-") else name
    if not VERSION_RE.match(version or ""):
        raise ModsError(f"bad release version {version!r}")
    return version


def mods_allowed() -> bool | None:
    """allow_neo_mods for this instance; None when the setting can't be read."""
    try:
        sys.path.insert(0, str(REPO_ROOT))
        from neo.core import org_config  # noqa: WPS433
        return bool(org_config.get("allow_neo_mods", False))
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- commands

def import_release(release_dir: Path, version: str | None = None,
                   repo: Path | None = None) -> dict:
    repo = ensure_repo(repo)
    version = release_version(release_dir, version)
    tree = _snapshot_tree(repo, Path(release_dir))
    tip = _rev(repo, "refs/heads/vendor")
    tagged = _rev(repo, f"refs/tags/vendor/{version}")
    if tagged and git(repo, "rev-parse", f"{tagged}^{{tree}}").stdout.strip() != tree:
        raise ModsError(f"vendor/{version} already imported with different content; "
                        "a version is immutable")
    if tip and git(repo, "rev-parse", f"{tip}^{{tree}}").stdout.strip() == tree:
        commit, created = tip, False
    else:
        commit = _commit(repo, tree, tip, f"vendor: neo {version}")
        git(repo, "update-ref", "refs/heads/vendor", commit, *( [tip] if tip else []))
        created = True
    if not tagged:
        git(repo, "update-ref", f"refs/tags/vendor/{version}", commit)
    if not _rev(repo, "refs/heads/local"):
        git(repo, "update-ref", "refs/heads/local", commit)
    return {"ok": True, "version": version, "vendor": commit, "created": created}


def list_mods(repo: Path | None = None) -> list[dict]:
    repo = repo or repo_path()
    if not _rev(repo, "refs/heads/local"):
        return []
    # First parent only: an approved change lands on `local` as ONE merge, and
    # that merge is the mod. Its own commits (and any catch-up merges inside
    # it) are how it was made, not separate changes to replay.
    excl = ["--not", "refs/heads/vendor"] if _rev(repo, "refs/heads/vendor") else []
    out = git(repo, "rev-list", "--reverse", "--first-parent", "--format=%H%x09%s",
              "refs/heads/local", *excl).stdout
    mods = []
    for line in out.splitlines():
        if line.startswith("commit ") or "\t" not in line:
            continue
        sha, subject = line.split("\t", 1)
        mods.append({"sha": sha, "name": subject})
    return mods


def record(from_dir: Path, name: str, repo: Path | None = None) -> dict:
    """Snapshot FROM_DIR as one mod commit on top of local."""
    repo = ensure_repo(repo)
    name = " ".join((name or "").split())
    if not name:
        raise ModsError("a mod needs a name (--name)")
    base = _rev(repo, "refs/heads/local")
    if not base:
        raise ModsError("no release imported yet; run import-release first")
    tree = _snapshot_tree(repo, Path(from_dir))
    if git(repo, "rev-parse", f"{base}^{{tree}}").stdout.strip() == tree:
        return {"ok": True, "recorded": False, "reason": "no changes against local"}
    commit = _commit(repo, tree, base, name)
    git(repo, "update-ref", "refs/heads/local", commit, base)
    return {"ok": True, "recorded": True, "sha": commit, "name": name}


def _remove_tree(repo: Path, path: Path) -> None:
    git(repo, "worktree", "remove", "--force", str(path), check=False)
    shutil.rmtree(path, ignore_errors=True)
    git(repo, "worktree", "prune", check=False)


def _prune_trees(repo: Path, keep: Path) -> None:
    d = trees_dir(repo)
    if not d.is_dir():
        return
    olds = sorted((p for p in d.iterdir() if p.is_dir() and p != keep),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    for p in olds[KEEP_TREES - 1:]:
        _remove_tree(repo, p)


def replay(release_dir: Path, version: str | None = None, repo: Path | None = None,
           allowed: bool | None = None) -> dict:
    """Import the release and replay every mod onto it (see module doc)."""
    if allowed is None:
        allowed = mods_allowed()
    if allowed is None:
        return {"ok": False, "mods": [], "tree": None,
                "error": "could not read the allow_neo_mods setting; refusing to "
                         "guess (dropping mods silently would undo local changes)"}
    if not allowed:
        return {"ok": True, "mods": [], "tree": None, "skipped": "allow_neo_mods is off"}
    repo = ensure_repo(repo)
    imp = import_release(Path(release_dir), version, repo)
    version = imp["version"]
    mods = list_mods(repo)
    if not mods:
        return {"ok": True, "mods": [], "tree": None, "version": version}

    tdir = trees_dir(repo)
    tdir.mkdir(parents=True, exist_ok=True)
    wt = tdir / f"neo-{version}"
    if wt.exists():
        _remove_tree(repo, wt)
    git(repo, "worktree", "add", "-q", "--detach", str(wt), imp["vendor"])

    results, conflicts = [], 0
    for m in mods:
        parents = git(repo, "rev-list", "--parents", "-n1", m["sha"]).stdout.split()[1:]
        mainline = ["-m", "1"] if len(parents) > 1 else []
        r = git(repo, "cherry-pick", "--no-commit", *mainline, m["sha"], cwd=wt, check=False)
        if r.returncode != 0:
            files = git(repo, "diff", "--name-only", "--diff-filter=U", cwd=wt,
                        check=False).stdout.split()
            git(repo, "cherry-pick", "--abort", cwd=wt, check=False)
            git(repo, "reset", "-q", "--hard", "HEAD", cwd=wt, check=False)
            results.append({**m, "state": "conflict", "files": files})
            conflicts += 1
            continue
        if git(repo, "diff", "--cached", "--quiet", cwd=wt, check=False).returncode == 0:
            git(repo, "cherry-pick", "--abort", cwd=wt, check=False)
            git(repo, "reset", "-q", "--hard", "HEAD", cwd=wt, check=False)
            results.append({**m, "state": "already-upstream"})
            continue
        git(repo, "commit", "-q", "--no-verify", "-C", m["sha"], cwd=wt)
        results.append({**m, "state": "applied"})

    if conflicts:
        _remove_tree(repo, wt)
        return {"ok": False, "mods": results, "tree": None, "version": version,
                "error": f"{conflicts} mod(s) conflict with {version}; update paused"}
    head = git(repo, "rev-parse", "HEAD", cwd=wt).stdout.strip()
    git(repo, "update-ref", f"refs/neo/replayed/{version}", head)
    _prune_trees(repo, wt)
    applied = [r for r in results if r["state"] == "applied"]
    return {"ok": True, "mods": results, "version": version, "head": head,
            "tree": str(wt) if applied else None}


def accept(version: str, repo: Path | None = None) -> dict:
    repo = repo or repo_path()
    if not VERSION_RE.match(version or ""):
        raise ModsError(f"bad version {version!r}")
    head = _rev(repo, f"refs/neo/replayed/{version}") or _rev(repo, f"refs/tags/vendor/{version}")
    if not head:
        raise ModsError(f"nothing replayed for {version}")
    git(repo, "update-ref", "refs/heads/local", head)
    return {"ok": True, "version": version, "local": head}


def changed_paths(repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    """[(A|M|D|T, path)] between two commits, renames spelled as delete + add."""
    out = git(repo, "diff", "--name-status", "--no-renames", "-z", base, head).stdout
    f = out.split("\0")
    return [(f[i][:1], f[i + 1]) for i in range(0, len(f) - 1, 2)]


def _web_changed(changes) -> bool:
    return any(p.startswith("web/") and not p.startswith("web/dist/") for _s, p in changes)


def dist_dir(repo: Path, head: str) -> Path:
    """Named by the web/ sources it was built from, so the merge that ships a
    change reuses the build its check made."""
    tree = git(repo, "rev-parse", f"{head}:web").stdout.strip()
    return repo.parent / "localmods-dist" / tree


# Runs in the sandbox: vite, and with it whatever the change says.
_BUILD = r'''
def work(app):
    unpack("web.tar", HERE)
    unpack("node_modules.tgz", HERE / "web")
    web, home, dist = HERE / "web", HERE / "home", HERE / "dist"
    home.mkdir()
    p = subprocess.run(
        [str(web / "node_modules/.bin/vite"), "build", "--configLoader", "runner",
         "--outDir", str(dist), "--emptyOutDir", "--logLevel", "warn"],
        cwd=str(web), stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LC_ALL": "C", "CI": "1",
             "HOME": str(home), "TMPDIR": str(home)})
    if p.returncode or not (dist / "index.html").is_file():
        return {"failed": (p.stderr or p.stdout).strip()[-600:] or "exit %d" % p.returncode}
    subprocess.run(["tar", "-cf", str(app.scratch / "dist.tar"), "-C", str(dist), "."], check=True)
    return {}
'''
BUILD_SECS = 1500
DIST_MAX, DIST_FILES = 128 * 1024 * 1024, 5000


def _box():
    import importlib.util
    name = "_neo_change_box"
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().with_name("change_box.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


def _unpack_dist(tar: Path, into: Path) -> None:
    """What the sandbox hands back is the change's word: ordinary files with
    ordinary names below INTO, and not too much of them."""
    import tarfile
    left, count = DIST_MAX, 0
    try:
        fd = os.open(tar, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as f, tarfile.open(fileobj=f, mode="r:") as tf:
            for m in tf:
                parts = [x for x in m.name.split("/") if x != "."]
                if m.isdir() and ".." not in parts:
                    continue
                left, count = left - m.size, count + 1
                if (not m.isreg() or m.issparse() or not parts or m.name.startswith("/")
                        or ".." in parts or "" in parts or left < 0 or count > DIST_FILES):
                    raise ModsError("the built web app holds something other than plain files, "
                                    "or too many of them")
                to = into.joinpath(*parts)
                to.parent.mkdir(parents=True, exist_ok=True)
                with open(to, "xb") as out:
                    shutil.copyfileobj(tf.extractfile(m), out)
    except (tarfile.TarError, OSError, EOFError, ValueError) as e:
        raise ModsError(f"the built web app could not be read: {e}") from None


def _packages(web: Path, repo: Path, home: Path) -> Path:
    """node_modules for this package-lock as one compressed tar, fetched once.

    npm needs the network, so this part runs here, on a list only a signed
    release can change (WEB_PACKAGES) and with no package's install script."""
    import hashlib
    lock = web / "package-lock.json"
    cache = repo.parent / "localmods-npm" / hashlib.sha256(lock.read_bytes()).hexdigest()[:16]
    tgz = cache / "node_modules.tgz"
    if tgz.is_file():
        return tgz
    shutil.rmtree(cache, ignore_errors=True)
    cache.mkdir(parents=True)
    for item in web.iterdir():
        if item.name in ("package.json", "package-lock.json"):
            shutil.copy2(item, cache / item.name)
        elif (item / "package.json").is_file() and not item.is_symlink():
            # As links: what one in a change points at is not copied.
            shutil.copytree(item, cache / item.name, symlinks=True)
    r = _run(["npm", "ci", "--ignore-scripts", "--include=dev", "--no-audit", "--no-fund"],
             cwd=str(cache), capture_output=True, text=True, env=_build_env(home), timeout=1500)
    if r.returncode != 0:
        raise ModsError("web dependencies did not install: " + (r.stderr or r.stdout).strip()[-500:])
    part = cache / "node_modules.part"
    r = _run(["tar", "-I", "gzip -1", "-cf", str(part), "-C", str(cache), "node_modules"],
             capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        raise ModsError("web dependencies could not be packed: " + r.stderr.strip()[-300:])
    os.replace(part, tgz)
    shutil.rmtree(cache / "node_modules", ignore_errors=True)
    return tgz


def build_dist(head: str, repo: Path | None = None) -> Path:
    """Build the web app of commit HEAD into dist_dir(HEAD). Runs as the
    service user, but the build itself, which is the change's code, runs in the
    sandbox (tools/change_box.py) or not at all. Needs node + npm on the box."""
    repo = repo or repo_path()
    head = _rev(repo, head) or head
    out = dist_dir(repo, head)
    if (out / "index.html").is_file():
        return out
    for tool in ("node", "npm"):
        if not shutil.which(tool):
            raise ModsError(f"this change edits the web app, and building it needs {tool} "
                            "on the server")
    box = _box()
    with tempfile.TemporaryDirectory(prefix="neo-web-") as td:
        src = Path(td) / "src"
        src.mkdir()
        arc = _run(["git", "--git-dir", str(repo), "archive", head, "web"],
                             capture_output=True, env=_env(), timeout=600)
        if arc.returncode != 0:
            raise ModsError("cannot read web/ from the change")
        _run(["tar", "-x", "-C", str(src)], input=arc.stdout, capture_output=True, check=True)
        web = src / "web"
        shutil.rmtree(web / "dist", ignore_errors=True)
        # The phone-only plugins are not in the package; npm only needs the
        # folders package.json names to exist.
        pkg = json.loads((web / "package.json").read_text())
        for name, spec in {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}.items():
            if str(spec).startswith("file:"):
                d = web / spec[5:]
                if not (d / "package.json").is_file():
                    d.mkdir(parents=True, exist_ok=True)
                    (d / "package.json").write_text(json.dumps({"name": name, "version": "0.0.0"}))
        if not (web / "package-lock.json").is_file():   # npm would fetch the newest of everything, unseen
            raise ModsError("web/package-lock.json is missing from the change")
        modules = _packages(web, repo, Path(td) / "home")
        _run(["tar", "-cf", str(Path(td) / "web.tar"), "-C", str(src), "web"],
             capture_output=True, check=True)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".dist-", dir=out.parent))
        try:
            try:
                with box.run(_BUILD, {"web.tar": Path(td) / "web.tar", "node_modules.tgz": modules},
                             {}, secs=BUILD_SECS) as (got, file):
                    if got.get("failed"):
                        raise ModsError("the web app does not build with this change: "
                                        + str(got["failed"])[-600:])
                    built = file("dist.tar")
                    if built is None:
                        raise ModsError("the built web app did not come back from the sandbox: it "
                                        "is over its size limit, or this server's disk is nearly full")
                    _unpack_dist(built, tmp)
            except box.NoBox as e:
                raise NoSandbox("the web app of this change was not built, because a change only "
                                f"builds in the sandbox: {e}") from None
            except box.Stopped as e:
                raise ModsError(f"the web app does not build with this change: {e}") from None
            if not (tmp / "index.html").is_file():
                raise ModsError("the web app does not build with this change: no index.html")
            os.chmod(tmp, 0o755)
            shutil.rmtree(out, ignore_errors=True)
            os.replace(tmp, out)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    olds = sorted((p for p in out.parent.iterdir() if p.is_dir() and p != out),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    for p in olds[KEEP_DISTS - 1:]:
        shutil.rmtree(p, ignore_errors=True)
    return out


def export(head: str, version: str, out, repo: Path | None = None) -> dict:
    """Write to OUT (a binary stream) a tar of what commit HEAD changes against
    release VERSION: ``delta.json`` ({head, base, delete, files}) then
    ``files/<path>`` for each added or changed file. When the web sources
    changed, the built web app replaces the release's.

    The updater runs this as the service user and reads the stream as root, so
    root never opens a file the service user controls."""
    import io
    import tarfile
    repo = repo or repo_path()
    base, sha = _rev(repo, f"refs/tags/vendor/{version}"), _rev(repo, head)
    if not base:
        raise ModsError(f"release {version} was never imported")
    if not sha:
        raise ModsError(f"unknown commit {head!r}")
    # HEAD must carry both the release and every change already running.
    # Otherwise the diff below reads "undo the update" or "undo the last
    # change": both happen when a change waits while another one lands.
    def has(ref: str) -> bool:
        return git(repo, "merge-base", "--is-ancestor", ref, sha, check=False).returncode == 0
    local = _rev(repo, "refs/heads/local")
    if not has(base):
        raise ModsError(f"this change was built before release {version} was installed; "
                        "approve it again to bring it up to date")
    if sha != _rev(repo, f"refs/neo/replayed/{version}") and local and not has(local):
        raise ModsError("another change landed after this one was built; "
                        "approve it again to bring it up to date")
    changes = changed_paths(repo, base, sha)
    bad = protected_paths(p for _s, p in changes)
    bad += set(release_only_changes(repo, local or base, sha)) & {p for _s, p in changes}
    if bad:
        raise ModsError("a local change may not touch: " + ", ".join(bad[:5]))
    modes = {}
    for line in git(repo, "ls-tree", "-r", "-z", sha).stdout.split("\0"):
        if line:
            meta, path = line.split("\t", 1)
            modes[path] = meta.split()
    delete, files = [], []
    for st, path in changes:
        if path.startswith("web/dist/") and _web_changed(changes):
            continue
        if st == "D":
            delete.append(path)
        elif modes[path][0] not in ("100644", "100755"):
            raise ModsError(f"a local change may only add ordinary files: {path}")
        else:
            files.append(path)
    built = []
    if _web_changed(changes):
        dist = build_dist(sha, repo)
        built = [p for p in sorted(dist.rglob("*")) if p.is_file() and not p.is_symlink()]
        new = {f"web/dist/{p.relative_to(dist).as_posix()}" for p in built}
        old = git(repo, "ls-tree", "-r", "-z", "--name-only", base, "web/dist").stdout.split("\0")
        delete += [p for p in old if p and p not in new]
    info = {"head": sha, "base": version, "delete": delete}

    with tarfile.open(fileobj=out, mode="w|") as tf:
        def add(name: str, body: bytes, mode: int = 0o644) -> None:
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode = len(body), mode
            tf.addfile(ti, io.BytesIO(body))
        add("delta.json", json.dumps(info).encode())
        for path in files:
            blob = _run(["git", "--git-dir", str(repo), "cat-file", "blob",
                                   modes[path][2]], capture_output=True, check=True, env=_env())
            add(f"files/{path}", blob.stdout, 0o755 if modes[path][0] == "100755" else 0o644)
        for p in built:
            add(f"files/web/dist/{p.relative_to(dist).as_posix()}", p.read_bytes())
    return {"ok": True, "head": sha, "files": len(files) + len(built), "deleted": len(delete)}


def status(repo: Path | None = None) -> dict:
    repo = repo or repo_path()
    if not (repo / "HEAD").is_file():
        return {"ok": True, "repo": None, "vendor": None, "mods": []}
    tags = git(repo, "tag", "--points-at", "refs/heads/vendor", "-l", "vendor/*",
               check=False).stdout.split()
    return {"ok": True, "repo": str(repo),
            "vendor": tags[0][len("vendor/"):] if tags else None,
            "mods": list_mods(repo)}


# ---------------------------------------------------------------- CLI

def made_of(head: str, version: str, repo: Path | None = None) -> list[str]:
    """The commits HEAD merges on top of what runs now (``local``, or release
    VERSION). Refuses when HEAD holds anything else: a commit that is no merge,
    or a merge whose files are not what git makes of its two sides. The updater
    compares the answer with the commits a person approved."""
    repo = repo or repo_path()
    at = _rev(repo, head)
    if not at:
        raise ModsError(f"unknown commit {head!r}")
    stops = [r for r in (_rev(repo, "refs/heads/local"), _rev(repo, f"refs/tags/vendor/{version}")) if r]
    out: list[str] = []
    while not any(git(repo, "merge-base", "--is-ancestor", at, s, check=False).returncode == 0
                  for s in stops):
        parents = git(repo, "rev-list", "--parents", "-n1", at).stdout.split()[1:]
        if len(parents) != 2 or len(out) >= 100:
            raise ModsError("this commit is not made of approved changes only")
        under, change = parents
        if git(repo, "merge-base", "--is-ancestor", under, change, check=False).returncode == 0:
            want = git(repo, "rev-parse", f"{change}^{{tree}}").stdout.strip()
        else:
            m = git(repo, "merge-tree", "--write-tree", "--no-messages", under, change, check=False)
            want = m.stdout.split("\n")[0].strip() if m.returncode == 0 else ""
        if git(repo, "rev-parse", f"{at}^{{tree}}").stdout.strip() != want:
            raise ModsError("this commit holds more than the changes it merges")
        out.append(change)
        at = under
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="neo_localmods", description=__doc__.split("\n")[0])
    ap.add_argument("--repo", help="bare repo (default $NEO_DATA/src.git)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("import-release", "replay"):
        s = sub.add_parser(name)
        s.add_argument("--release-dir", required=True)
        s.add_argument("--version")
        s.add_argument("--allowed", action="store_true",
                       help="the caller already read allow_neo_mods")
        s.add_argument("--json", action="store_true")
    s = sub.add_parser("record")
    s.add_argument("--from-dir", required=True)
    s.add_argument("--name", required=True)
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("accept")
    s.add_argument("--version", required=True)
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("export")
    s.add_argument("--version", required=True)
    s.add_argument("--head", required=True)
    s = sub.add_parser("made-of")
    s.add_argument("--version", required=True)
    s.add_argument("--head", required=True)
    s.add_argument("--json", action="store_true")
    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    repo = Path(a.repo) if a.repo else None
    leave_root(repo or repo_path())
    if a.cmd == "export":
        try:
            export(a.head, a.version, sys.stdout.buffer, repo)
            return 0
        except (ModsError, OSError, subprocess.SubprocessError) as e:
            print(str(e), file=sys.stderr)
            return 3
    try:
        if a.cmd == "import-release":
            out = import_release(Path(a.release_dir), a.version, repo)
        elif a.cmd == "replay":
            out = replay(Path(a.release_dir), a.version, repo, True if a.allowed else None)
        elif a.cmd == "record":
            out = record(Path(a.from_dir), a.name, repo)
        elif a.cmd == "accept":
            out = accept(a.version, repo)
        elif a.cmd == "made-of":
            out = {"ok": True, "commits": made_of(a.head, a.version, repo)}
        else:
            out = status(repo)
        rc = 0 if out.get("ok") else (1 if any(m.get("state") == "conflict"
                                               for m in out.get("mods", [])) else 3)
    except ModsError as e:
        out, rc = {"ok": False, "mods": [], "tree": None, "error": str(e)}, 3
    print(json.dumps(out, indent=None if getattr(a, "json", False) else 1, sort_keys=True))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
