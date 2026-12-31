#!/usr/bin/env python3
"""Neo release builder: build, verify, sign and publish release artifacts.

A release is a signed tarball cut from a git ref of the source repo. It is not
a checkout: no history, no publishing-org data. Any Neo with the publisher role
(org setting publisher_enabled) runs this; CI can run it identically, because
nothing here touches a database, the network or Neo's runtime.

    keygen   --out DIR                       write publisher.key (0600) + .pub
    decrypt-backup FILE --out KEY            restore a Settings > Releases key backup (DR / CI)

KEY may be a file path (CI: a 0600 PEM) or ``vault:LABEL`` (the app: the PEM
is read from the org vault into memory and never written to disk). With a vault
key, published pointers announce every public key in the publisher keyring
(``publisher_keys``) so a rotation's NEXT key reaches instances under the
signature of the key they already trust; CI passes ``--announce-keys FILE``.
    build    --ref REF --version V [--channel beta] --key KEY [--out DIR]
    build    --from-dir PATH --version V --key KEY      (a plain tree, no git needed)
    verify   TARBALL [--pubkey PUB]          signature + every file vs MANIFEST
    publish  --version V --channel stable --key KEY --artifacts DIR --feed DIR
    cut-beta --ref REF [--version V] --key KEY --out DIR --feed DIR   (build + publish beta)

Artifact (see neo-swarm CONTRACT.md):
    neo-<v>.tar.zst (.tar.gz without zstd) with top dir neo-<v>/ = code tree
    (EXCLUDE applied) + web/dist (built SPA) + MANIFEST.json
    neo-<v>.tar.zst.sig   base64 ed25519 over the raw sha256 of the tarball
    neo-<v>.manifest.json copy of MANIFEST.json for the feed

Feed (a plain directory C's routes serve):
    <feed>/artifacts/neo-<v>.tar.zst{,.sig}, neo-<v>.manifest.json
    <feed>/v1/channels/<channel>.json(.sig) {"version","url","sha256","sig","manifest",...}
    <feed>/v1/channels/<channel>.history.jsonl
"""
from __future__ import annotations

import argparse
import datetime as _dt
import fnmatch
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from neo.release import desktop_publish, key_change, signing  # noqa: E402
import neo_leakcheck  # noqa: E402

EXCLUDE_FILE = REPO / "neo" / "release" / "EXCLUDE"
# Extra paths dropped only from the server artifact (tests, desktop, mac bridge).
EXCLUDE_ARTIFACT_FILE = REPO / "neo" / "release" / "EXCLUDE.artifact-only"
PROFILES = ("artifact", "source")
EXCLUDE_SOURCE_FILE = REPO / "neo" / "release" / "EXCLUDE.source-only"
EXPORT_REWRITES_FILE = REPO / "neo" / "release" / "EXPORT_REWRITES"
VERSION_RE = re.compile(r"^\d{4}\.\d{2}\.\d{2}\.\d+(?:\+local\.\d+)?$")
CHANNELS = ("beta", "stable")
BUILDER_VERSION = 1
# What C's feed routes serve <feed>/artifacts/ as (pointer urls are relative to
# the feed host; the instance client joins them with its feed base).
DEFAULT_ARTIFACT_URL = "/api/neo/feed/v1/artifacts"

# Extension points a release promises not to break (design §6): apps, skills
# and settings written against these survive an update.
STABLE_APIS = [
    "POST /api/org/apps (runtime app registration, X-Neo-Turn-Token)",
    "neo/domain/app_harness.py def run(app) (app.page/context/secret/params/scratch/log/card/file)",
    "tools/app_run.py (--set-script/--grant/--task)",
    "tools/skill.py (save/list/read)",
    "neo/core/org_config.py get/set/all + REGISTRY",
    "GET /healthz",
]


class ReleaseError(Exception):
    """A refusal: the message says what to fix."""


def _git(repo: Path, *args: str, binary: bool = False):
    # safe.directory=*: the release job runs as root over a service-user-owned checkout,
    # often with no HOME; without it every call dies on dubious ownership.
    r = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(repo), *args],
                       capture_output=True,
                       text=not binary, timeout=600)
    if r.returncode != 0:
        err = r.stderr if not binary else r.stderr.decode("utf-8", "replace")
        raise ReleaseError(f"git {' '.join(args[:2])} failed: {err.strip()[:300]}")
    return r.stdout


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def release_name(tree: Path) -> str | None:
    """The public name of the release in TREE ("3.7"), from its one source,
    neo/install/RELEASE_NAME. Shown to people only: the build number is what is
    compared, signed for and used in file names. A tree without one has no name."""
    try:
        name = (tree / "neo" / "install" / "RELEASE_NAME").read_text().strip()
    except FileNotFoundError:
        return None
    if not re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3}){1,3}", name):
        raise ReleaseError(f"neo/install/RELEASE_NAME must look like 3.7 or 3.7.1, not {name[:40]!r}")
    return name


# ---------------------------------------------------------------- export

def _read_globs(path: Path) -> list[str]:
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def load_excludes(path: Path = EXCLUDE_FILE, profile: str = "artifact") -> list[str]:
    """Globs for a release profile.

    "artifact" (default, the server tarball) = EXCLUDE + EXCLUDE.artifact-only.
    "source" (a public source tree) = EXCLUDE + EXCLUDE.source-only: it keeps
    tests and clients but drops shims, previews and marketing copies.
    A missing artifact-only file next to a custom `path` is fine (no extras).
    """
    if profile not in PROFILES:
        raise ReleaseError(f"unknown profile {profile!r} (want one of {PROFILES})")
    out = _read_globs(path)
    if profile == "artifact":
        extra = (EXCLUDE_ARTIFACT_FILE if path == EXCLUDE_FILE
                 else path.with_name(path.name + ".artifact-only"))
        if extra.is_file():
            out += _read_globs(extra)
    elif profile == "source":
        extra = (EXCLUDE_SOURCE_FILE if path == EXCLUDE_FILE
                 else path.with_name(path.name + ".source-only"))
        if extra.is_file():
            out += _read_globs(extra)
    return out


def load_rewrites(path: Path = EXPORT_REWRITES_FILE) -> list[tuple[str, str]]:
    """(old, new) literal pairs from EXPORT_REWRITES; tab-separated."""
    out = []
    if not path.is_file():
        return out
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        old, sep, new = line.partition("\t")
        if not sep or not old:
            raise ReleaseError(f"bad EXPORT_REWRITES line: {line!r}")
        out.append((old, new))
    return out


def apply_rewrites(dest: Path, pairs: list[tuple[str, str]] | None = None) -> dict:
    """Rewrite every UTF-8 text file under dest. Binary files and symlinks are
    left alone. Returns {"files": n, "replacements": n}."""
    pairs = load_rewrites() if pairs is None else pairs
    files = reps = 0
    for p in sorted(dest.rglob("*")):
        if (p.is_symlink() or not p.is_file() or p.name == EXPORT_REWRITES_FILE.name
                or ".git" in p.relative_to(dest).parts):
            continue
        try:
            s = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        n = sum(s.count(old) for old, _ in pairs)
        if not n:
            continue
        for old, new in pairs:
            s = s.replace(old, new)
        p.write_text(s, encoding="utf-8")
        files += 1
        reps += n
    return {"files": files, "replacements": reps}


def is_excluded(rel: str, patterns: list[str]) -> bool:
    # "!path" keeps one exact file that a broader pattern drops (e.g. the
    # operator guide docs/SELF-HOST.md under the internal docs/ tree).
    if any(p.startswith("!") and fnmatch.fnmatch(rel, p[1:]) for p in patterns):
        return False
    for pat in patterns:
        if pat.endswith("/"):
            d = pat.rstrip("/")
            # "dir/" excludes the directory at any depth matched by the glob
            parts = rel.split("/")
            for i in range(1, len(parts)):
                if fnmatch.fnmatch("/".join(parts[:i]), d):
                    return True
        elif fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel.rsplit("/", 1)[-1], pat) and "/" not in pat:
            return True
    return False


def resolve_ref(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def export_tree(repo: Path, ref: str, dest: Path, patterns: list[str] | None = None,
                profile: str = "artifact") -> dict:
    """git archive <ref> into dest, dropping EXCLUDE matches. Returns stats."""
    patterns = load_excludes(profile=profile) if patterns is None else patterns
    sha = resolve_ref(repo, ref)
    raw = _git(repo, "archive", "--format=tar", sha, binary=True)
    dest.mkdir(parents=True, exist_ok=True)
    kept = dropped = 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
        for m in tf.getmembers():
            rel = m.name[2:] if m.name.startswith("./") else m.name
            if not rel or m.isdir():
                continue
            if rel.startswith("/") or ".." in rel.split("/"):
                raise ReleaseError(f"unsafe path in archive: {rel}")
            if is_excluded(rel, patterns):
                dropped += 1
                continue
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if m.issym():
                # keep in-tree relative symlinks only
                link = m.linkname
                if link.startswith("/") or not (target.parent / link).resolve().is_relative_to(dest.resolve()):
                    dropped += 1
                    continue
                os.symlink(link, target)
            elif m.isfile():
                with tf.extractfile(m) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                os.chmod(target, 0o755 if m.mode & 0o111 else 0o644)
            else:
                dropped += 1
                continue
            kept += 1
    commit_time = int(_git(repo, "show", "-s", "--format=%ct", sha).strip())
    res = {"sha": sha, "kept": kept, "dropped": dropped, "commit_time": commit_time}
    if profile == "source":
        res["rewrites"] = apply_rewrites(dest)
    return res


# Never copied out of a plain source directory: build output, VCS metadata
# and caches are not source (a self-builder's tree usually has all three).
FROM_DIR_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", ".pytest_cache"}


def export_dir(src: Path, dest: Path, patterns: list[str] | None = None,
               profile: str = "artifact") -> dict:
    """Copy a plain (non-git) source tree into dest, dropping EXCLUDE matches.

    The self-host path: the open-source export is not a git repo, so a
    stranger builds from the directory itself. Same rules as export_tree:
    relative in-tree symlinks only, regular files only. The "sha" is a
    sha256 over the kept files (path + content), since there is no commit."""
    import hashlib
    patterns = load_excludes(profile=profile) if patterns is None else patterns
    src = Path(src)
    if not src.is_dir():
        raise ReleaseError(f"--from-dir {src}: not a directory")
    src_r = src.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    kept = dropped = 0
    newest = 0
    tree = hashlib.sha256()
    for root, dirs, files in os.walk(src):
        dirs[:] = sorted(d for d in dirs if d not in FROM_DIR_SKIP_DIRS)
        for name in sorted(files):
            path = Path(root) / name
            rel = path.relative_to(src).as_posix()
            if is_excluded(rel, patterns):
                dropped += 1
                continue
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if path.is_symlink():
                link = os.readlink(path)
                if link.startswith("/") or not (path.parent / link).resolve().is_relative_to(src_r):
                    dropped += 1
                    continue
                os.symlink(link, target)
                tree.update(f"L {rel}\0{link}\0".encode())
            elif path.is_file():
                shutil.copyfile(path, target)
                st = path.stat()
                os.chmod(target, 0o755 if st.st_mode & 0o111 else 0o644)
                newest = max(newest, int(st.st_mtime))
                tree.update(f"F {rel}\0{signing.sha256_file(target)}\0".encode())
            else:
                dropped += 1
                continue
            kept += 1
    if not kept:
        raise ReleaseError(f"--from-dir {src}: no files to build")
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    return {"sha": None, "tree_sha256": tree.hexdigest(), "kept": kept, "dropped": dropped,
            "commit_time": int(epoch) if epoch and epoch.isdigit() else newest}


# ---------------------------------------------------------------- SPA

MIN_NODE_MAJOR = 20


def _node_major() -> int | None:
    """Major version of the `node` on PATH, or None when there is none."""
    try:
        r = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.match(r"v?(\d+)", (r.stdout or "").strip())
    return int(m.group(1)) if r.returncode == 0 and m else None


def check_node_for_spa() -> None:
    """Fail clearly, before vite runs, when Node is missing or older than 20."""
    major = _node_major()
    if major is None:
        raise ReleaseError(f"--spa build needs Node.js {MIN_NODE_MAJOR}+ and `node` is not on PATH "
                           "(see docs/SELF-HOST.md, 'What you need')")
    if major < MIN_NODE_MAJOR:
        raise ReleaseError(f"--spa build needs Node.js {MIN_NODE_MAJOR}+ but found node v{major} "
                           "(Ubuntu 24.04's apt nodejs is 18: see docs/SELF-HOST.md for the "
                           "NodeSource install)")


def keygen_location_problem(out: Path) -> str | None:
    """Why writing a private key to `out` is unsafe, or None. A key inside a
    git work tree or inside the source tree gets committed or swept into the
    next build (the leak gate then refuses the build, correctly)."""
    out = Path(out).resolve()
    probe = out
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        r = subprocess.run(["git", "-c", "safe.directory=*", "-C", str(probe), "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, text=True, timeout=15)
        if r.returncode == 0 and r.stdout.strip() == "true":
            return f"{out} is inside a git work tree"
    except (OSError, subprocess.SubprocessError):
        pass
    for base in (Path.cwd().resolve(), REPO.resolve()):
        if (base / "tools" / "neo_release.py").exists() and (out == base or base in out.parents):
            return f"{out} is inside the source tree {base}"
    return None


def find_node_modules(node_modules: Path | None, source_dir: Path | None = None) -> Path | None:
    """The installed web packages the SPA is built from."""
    if node_modules is not None:
        return node_modules
    for cand in ([source_dir / "web" / "node_modules"] if source_dir else []) + \
            [REPO / "web" / "node_modules"]:
        if cand.is_dir():
            return cand
    return None


def build_spa(stage: Path, node_modules: Path | None, mode: str,
              source_dir: Path | None = None) -> dict:
    """Build web into <stage>/web/dist. mode: auto|build|skip.

    The CLI defaults to "build": a release without its web UI installs and
    runs headless, which is a broken Neo, so it must fail here, loudly.
    "auto" (skip when no node_modules) is an explicit opt-in for dry runs."""
    spa_src = stage / "web"
    if mode == "skip":
        return {"built": False, "note": "skipped (--spa skip)"}
    if not (spa_src / "package.json").exists():
        if mode == "build":
            raise ReleaseError("--spa build: web/ is not in the tree")
        return {"built": False, "note": "no web/ in tree"}
    nm = find_node_modules(node_modules, source_dir)
    if nm is None or not (nm / ".bin" / "vite").exists():
        if mode == "build":
            raise ReleaseError("--spa build: no node_modules with vite (pass --node-modules "
                               "or run `npm ci` in web first)")
        return {"built": False, "note": "no node_modules with vite available; SPA not built"}
    check_node_for_spa()
    # A real directory of symlinks, so vite's config-bundling temp files land
    # in the STAGE, never in the source tree's node_modules.
    local_nm = spa_src / "node_modules"
    local_nm.mkdir()
    for entry in nm.iterdir():
        os.symlink(entry, local_nm / entry.name)
    out = stage / "web" / "dist"
    try:
        r = subprocess.run(
            [str(nm / ".bin" / "vite"), "build", "--configLoader", "runner",
             "--outDir", str(out), "--emptyOutDir",
             "--logLevel", "warn"],
            cwd=str(spa_src), capture_output=True, text=True, timeout=900,
            env={**os.environ, "CI": "1"})
    finally:
        shutil.rmtree(local_nm, ignore_errors=True)
    if r.returncode != 0:
        raise ReleaseError("SPA build failed: " + ((r.stderr or r.stdout) or "").strip()[-600:])
    return {"built": True, "path": "web/dist"}


# ---------------------------------------------------------------- manifest + tar

def _files_sha256(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            rel = p.relative_to(root).as_posix()
            if rel != "MANIFEST.json":
                out[rel] = signing.sha256_file(p)
    return out


def _requirements(root: Path) -> dict:
    """{component: relative path of its lock/requirements file} (B's updater
    keys venvs on these)."""
    out = {}
    # component -> directory holding its requirements: the one app venv at
    # the root, and the phone agent's own venv.
    for comp, rel in (("app", ""), ("voice", "neo/channels/voice")):
        for name in ("requirements-lock.txt", "requirements.txt"):
            p = root / rel / name
            if p.exists():
                out[comp] = f"{rel}/{name}" if rel else name
                break
    return out


def _migrations(root: Path) -> list[str]:
    d = root / "neo" / "migrations"
    if not d.is_dir():
        return []
    return sorted(p.relative_to(root).as_posix() for p in d.glob("*.py") if p.name != "__init__.py")


def write_tar(stage_parent: Path, top: str, out_path: Path, mtime: int) -> Path:
    """Deterministic tar (sorted, fixed owner/mtime), zstd if available else gzip."""
    raw = out_path.with_suffix("")  # .tar
    root = stage_parent / top
    with tarfile.open(raw, "w", format=tarfile.PAX_FORMAT) as tf:
        paths = [root] + sorted(root.rglob("*"))
        for p in paths:
            ti = tf.gettarinfo(str(p), arcname=p.relative_to(stage_parent).as_posix())
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = ""
            ti.mtime = mtime
            if ti.isdir():
                ti.mode = 0o755
            elif ti.isfile():
                ti.mode = 0o755 if ti.mode & 0o111 else 0o644
            if ti.isfile():
                with open(p, "rb") as fh:
                    tf.addfile(ti, fh)
            else:
                tf.addfile(ti)
    if out_path.suffix == ".zst":
        subprocess.run(["zstd", "-q", "-f", "-19", "-T0", "--rm", str(raw), "-o", str(out_path)],
                       check=True, timeout=1800)
    else:
        with open(raw, "rb") as src, open(out_path, "wb") as dst:
            with gzip.GzipFile(filename="", mode="wb", fileobj=dst, mtime=0) as gz:
                shutil.copyfileobj(src, gz)
        raw.unlink()
    return out_path


def _have_zstd() -> bool:
    return shutil.which("zstd") is not None


def roster_configured() -> bool:
    """True when a roster was NAMED for this build: $NEO_LEAK_ROSTER is set or
    the installed default roster file exists. A publisher box always has one;
    a stranger's self-build has neither."""
    env = getattr(neo_leakcheck, "ROSTER_ENV", "NEO_LEAK_ROSTER")
    if os.environ.get(env):
        return True
    default = getattr(neo_leakcheck, "DEFAULT_ROSTER", None)
    return bool(default is not None and Path(default).is_file())


def roster_loaded() -> bool:
    """True when the leak gate has its name roster. A scanner that predates
    rosters (names compiled in) has no ``load_roster`` and counts as loaded."""
    loader = getattr(neo_leakcheck, "load_roster", None)
    if loader is None:
        return True
    try:
        r = loader()
    except Exception:  # noqa: BLE001 — an unreadable roster is no roster
        return False
    if r is None:
        return False
    try:
        return len(r) > 0
    except TypeError:
        return True


# ---------------------------------------------------------------- desktop
# The neutral desktop app: built ONCE by
# `publish_desktop.sh --neutral --out DIR` with no server stamp and served by
# each instance from its own origin (its installer writes that origin into the
# app's config). Only the names publish_desktop.sh writes are taken.
#
# A release has two parts. The signed package carries only the LIST
# (neo/web/static/desktop/downloads.json: platform, version, size, sha256 and
# feed path per name); the files go to <feed>/v1/desktop/<sha256>, each
# distinct file once, and a server gets one when somebody first needs it
# (neo/core/desktop_files.py). --desktop-in-package puts the files inside the
# package instead, the way it was before.
DESKTOP_ASSET_RE = re.compile(
    r"^(Neo|Echo)-("
    r"\d[\w.]*-(arm64|x64|win-x64)\.tgz"
    r"|mac-(AppleSilicon|Intel)\.tgz|windows-x64\.tgz"
    r"|mac-(AppleSilicon|Intel)\.zip"
    r"|Setup(-\d[\w.]*)?\.exe)$")
# The build's description (signature mode, notarized, which mac zips exist):
# small JSON the web app reads through /static/desktop/available.json.
DESKTOP_BUILD_INFO = "desktop-build.json"
# Inside an archive, OUR code and the bundle's own metadata are scanned; the
# Electron runtime around it is third-party (the same line publish_desktop.sh's
# gate draws, which scans desktop/ minus vendor/ before packaging).
_DESKTOP_OWN = re.compile(
    r"^[^/]+\.app/Contents/(Info\.plist|Resources/app/.+)$"
    r"|^[^/]+/resources/app/.+$")


def _refuse_stamp(archive: str, name: str) -> None:
    """A build stamped with one server's address (publish_desktop.sh without
    --neutral) sends every app installed from it to that server."""
    if name.rsplit("/", 1)[-1].lower() == "server-default.json":
        raise ReleaseError(f"--desktop: {archive} is stamped with a server's address ({name}); "
                           "build it with tools/publish_desktop.sh --neutral --out DIR")


def _scan_desktop_archive(tgz: Path, allow: list[dict]) -> list:
    hits = []
    with tempfile.TemporaryDirectory(prefix="neo-desk-") as t:
        root = Path(t)
        n = 0
        with tarfile.open(tgz, "r:gz") as tf:
            for m in tf:
                name = m.name.lstrip("./")
                _refuse_stamp(tgz.name, name)
                if not m.isfile() or ".." in Path(name).parts or not _DESKTOP_OWN.match(name):
                    continue
                dest = root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(m)
                if src is None:
                    continue
                dest.write_bytes(src.read())
                n += 1
        if n == 0:
            raise ReleaseError(f"--desktop: {tgz.name} holds no app code "
                               "(expected *.app/Contents/Resources/app or */resources/app)")
        for h in neo_leakcheck.scan_tree(root, allow):
            h.file = f"neo/web/static/desktop/{tgz.name}!{h.file}"
            hits.append(h)
    return hits


def _scan_desktop_zip(zpath: Path, allow: list[dict]) -> list:
    """The browser-download .zip (a signed Neo.app, symlinks stored as
    links): same scope as _scan_desktop_archive."""
    import stat as _stat
    import zipfile
    hits = []
    with tempfile.TemporaryDirectory(prefix="neo-deskz-") as t:
        root = Path(t)
        n = 0
        with zipfile.ZipFile(zpath) as zf:
            for zi in zf.infolist():
                name = zi.filename.lstrip("./")
                _refuse_stamp(zpath.name, name)
                mode = zi.external_attr >> 16
                if (zi.is_dir() or _stat.S_ISLNK(mode) or ".." in Path(name).parts
                        or not _DESKTOP_OWN.match(name)):
                    continue
                dest = root / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(zf.read(zi))
                n += 1
        if n == 0:
            raise ReleaseError(f"--desktop: {zpath.name} holds no app code "
                               "(expected *.app/Contents/Resources/app)")
        for h in neo_leakcheck.scan_tree(root, allow):
            h.file = f"neo/web/static/desktop/{zpath.name}!{h.file}"
            hits.append(h)
    return hits


def _desktop_entry(name: str, version: str, size: int, sha: str) -> dict:
    mac = "mac" in name or not re.search(r"win|Setup", name)
    m = re.match(r"^(?:Neo|Echo)-(?:Setup-)?(\d[\w.]*?)(?:-(?:arm64|x64|win-x64)\.tgz|\.exe)$", name)
    return {"platform": "mac" if mac else "win",
            "arch": "arm64" if re.search(r"arm64|AppleSilicon", name) else "x64",
            "version": m.group(1) if m else version,
            "size": size, "sha256": sha, "path": f"v1/desktop/{sha}"}


def _place_file(src: Path, dest: Path, sha: str) -> None:
    """Copy ``src`` to ``dest`` and prove the copy is the listed file."""
    if dest.is_file() and not dest.is_symlink() and signing.sha256_file(dest) == sha:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp")
    tmp.unlink(missing_ok=True)
    shutil.copyfile(src, tmp)
    if signing.sha256_file(tmp) != sha:
        tmp.unlink()
        raise ReleaseError(f"desktop app file {src.name} is not the one the release lists "
                           f"(sha256 {sha[:12]}...)")
    os.replace(tmp, dest)


def place_desktop_files(downloads: dict, sources: list[Path], feed: Path) -> int:
    """Every file a release lists, on the feed and checked, or ReleaseError.
    Runs before the channel moves, so no server is ever sent to a gap."""
    shas = {e["sha256"]: n for n, e in sorted(downloads.items())}
    for sha, name in shas.items():
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ReleaseError(f"the release lists {name} with a bad checksum")
        dest = feed / "v1" / "desktop" / sha
        src = next((d / sha for d in sources if (d / sha).is_file()), dest)
        if not src.is_file():
            raise ReleaseError(f"the release lists {name}, but its file (sha256 {sha[:12]}...) "
                               "is not in the build output or on the feed")
        _place_file(src, dest, sha)
        if dest.stat().st_size != downloads[name]["size"]:
            raise ReleaseError(f"the release lists {name} with a different size")
    return len(shas)


def stage_desktop(src: Path, dest: Path, allow: list[dict],
                  parts: Path | None = None) -> tuple[dict, list]:
    """Leak-scan the prebuilt neutral desktop assets in ``src``. With
    ``parts`` the files go there (named by sha256) and ``dest`` gets the list;
    without it the files themselves go into the release at ``dest``.
    Returns (manifest info, hits)."""
    src = Path(src)
    mf_path = src / "manifest.json"
    if not mf_path.is_file():
        raise ReleaseError(f"--desktop {src}: no manifest.json "
                           "(build it with tools/publish_desktop.sh --neutral --out DIR)")
    mf_text = mf_path.read_text()
    try:
        mf = json.loads(mf_text)
    except ValueError as e:
        raise ReleaseError(f"--desktop {src}: manifest.json is not JSON ({e})") from e
    files = sorted(p for p in src.iterdir() if p.is_file() and DESKTOP_ASSET_RE.match(p.name))
    names = {p.name for p in files}

    def _urls(sect):
        for k, u in (sect or {}).items():
            if k == "version":
                continue
            if isinstance(u, dict):
                yield from _urls(u)
            elif isinstance(u, str):
                yield u
    missing = [u for sect in ("mac", "win") for u in _urls(mf.get(sect))
               if Path(u).name not in names]
    if missing:
        raise ReleaseError(f"--desktop {src}: manifest names assets that are not there: "
                           + ", ".join(missing))
    if not any(n.endswith(".tgz") for n in names):
        raise ReleaseError(f"--desktop {src}: no app archives")
    hits = [h for h in neo_leakcheck.scan_text("neo/web/static/desktop/manifest.json", mf_text)
            if not neo_leakcheck._allowed(h, allow)]
    info_path = src / DESKTOP_BUILD_INFO
    info_text = None
    if info_path.is_file():
        info_text = info_path.read_text()
        try:
            info = json.loads(info_text)
        except ValueError as e:
            raise ReleaseError(f"--desktop {src}: {DESKTOP_BUILD_INFO} is not JSON ({e})") from e
        gone = [z for z in (info.get("mac_zip") or {}).values() if z not in names]
        if gone:
            raise ReleaseError(f"--desktop {src}: {DESKTOP_BUILD_INFO} names zips that are "
                               "not there: " + ", ".join(gone))
        hits += [h for h in neo_leakcheck.scan_text(f"neo/web/static/desktop/{DESKTOP_BUILD_INFO}",
                                                    info_text)
                 if not neo_leakcheck._allowed(h, allow)]
    seen: set[str] = set()
    digests = {p.name: signing.sha256_file(p) for p in files}
    for n, e in (mf.get("files") or {}).items():
        if n in digests and isinstance(e, dict) and (
                e.get("sha256") != digests[n] or e.get("size") != (src / n).stat().st_size):
            raise ReleaseError(f"--desktop {src}: {n} is not the file manifest.json describes")
    for p in files:
        if p.suffix not in (".tgz", ".zip"):
            continue
        digest = digests[p.name]
        if digest in seen:          # the -mac-*/-windows-* aliases are copies
            continue
        seen.add(digest)
        scan = _scan_desktop_zip if p.suffix == ".zip" else _scan_desktop_archive
        hits += [h for h in scan(p, allow)
                 if not neo_leakcheck._allowed(h, allow)]
    # A build with update keys pinned is worthless unsigned: every app made
    # from it would refuse the next update this release's servers offer.
    try:
        desktop_publish.check(src)
    except desktop_publish.PublishError as e:
        raise ReleaseError(f"--desktop {src}: {e}") from e
    dest.mkdir(parents=True, exist_ok=True)
    out: dict = {}
    if parts is None:
        for p in files:
            shutil.copy2(p, dest / p.name)
    elif not any(h for h in neo_leakcheck.blocking(hits)):
        downloads = {p.name: _desktop_entry(p.name, str(mf.get("version")), p.stat().st_size,
                                            digests[p.name]) for p in files}
        for p in files:
            _place_file(p, parts / digests[p.name], digests[p.name])
        (dest / "downloads.json").write_text(
            json.dumps({"version": mf.get("version"), "files": downloads},
                       indent=1, sort_keys=True) + "\n")
        out["downloads"] = downloads
    (dest / "manifest.json").write_text(mf_text)
    extra = {"manifest.json"}
    if (src / "manifest.json.sig").is_file():
        shutil.copyfile(src / "manifest.json.sig", dest / "manifest.json.sig")
        extra.add("manifest.json.sig")
    if info_text is not None:
        (dest / DESKTOP_BUILD_INFO).write_text(info_text)
        extra.add(DESKTOP_BUILD_INFO)
    return {"version": mf.get("version"), "files": sorted(names | extra), **out}, hits


def build(*, repo: Path, ref: str | None, version: str, channel: str, key_path: Path | None = None,
          out_dir: Path, key=None, spa: str = "auto", node_modules: Path | None = None,
          min_upgrade_from: str | None = None, changelog: str = "",
          allowlist: Path | None = neo_leakcheck.DEFAULT_ALLOWLIST,
          compression: str = "auto", unsigned: bool = False,
          allow_no_roster: bool = False, desktop: Path | None = None,
          desktop_in_package: bool = False, from_dir: Path | None = None, require_roster: bool = False) -> dict:
    if from_dir is not None:
        # vite runs with cwd = the stage, so a relative path must be made
        # absolute here or node_modules/.bin/vite is not found.
        from_dir = Path(from_dir).resolve()
    if (ref is None) == (from_dir is None):
        raise ReleaseError("give exactly one of --ref (a git ref) or --from-dir (a plain tree)")
    if not VERSION_RE.match(version):
        raise ReleaseError(f"version {version!r} must look like YYYY.MM.DD.N")
    if channel not in CHANNELS:
        raise ReleaseError(f"channel must be one of {CHANNELS}")
    if unsigned:
        key = None
    else:
        if key is None and key_path is None:
            raise ReleaseError("a signing key is required (--key or NEO_SIGNING_KEY); "
                               "--unsigned is for local dry runs only")
        if key is None:
            key = signing.load_private_key(key_path)
    roster_note = None
    if not allow_no_roster and not roster_loaded():
        if not require_roster and not roster_configured():
            # A self-build: no roster exists anywhere, so there are no names
            # to look for. The generic detectors (keys, tokens, paths) still run.
            roster_note = ("no leak roster file found: building without one "
                           "(same as --allow-no-roster; generic leak checks still run)")
            print(f"neo_release: {roster_note}", file=sys.stderr)
        else:
            raise ReleaseError(
                "no leak roster loaded (NEO_LEAK_ROSTER is unset or empty): the gate cannot "
                "see person/org names without it. Point NEO_LEAK_ROSTER at the roster file, "
                "or pass --allow-no-roster for a deliberate exception")
    allow = neo_leakcheck.load_allowlist(allowlist)
    ext = ".tar.zst" if (compression == "zstd" or (compression == "auto" and _have_zstd())) else ".tar.gz"
    out_dir.mkdir(parents=True, exist_ok=True)
    top = f"neo-{version}"
    artifact = out_dir / f"{top}{ext}"
    if artifact.exists():
        raise ReleaseError(f"{artifact} already exists — a version is immutable once built")

    with tempfile.TemporaryDirectory(prefix="neo-build-") as tmp:
        stage = Path(tmp) / top
        if from_dir is not None:
            stats = export_dir(Path(from_dir), stage)
        else:
            stats = export_tree(repo, ref, stage)
        spa_info = (build_spa(stage, node_modules, spa, source_dir=Path(from_dir))
                    if from_dir is not None else build_spa(stage, node_modules, spa))
        # The gate runs on EXACTLY what would ship, SPA included.
        if spa_info.get("built"):
            allow = neo_leakcheck.bind_vendor(
                allow, find_node_modules(node_modules, from_dir), stage / "web" / "package-lock.json")
        hits = neo_leakcheck.scan_tree(stage, allow)
        if changelog:
            hits += [h for h in neo_leakcheck.scan_text("CHANGELOG(manifest)", changelog)
                     if not neo_leakcheck._allowed(h, allow)]
        desktop_info = None
        if desktop is not None:
            # Staged AFTER the tree scan: the archives are scanned by their
            # own rule (our code inside them, not the Electron runtime).
            desktop_info, dhits = stage_desktop(Path(desktop),
                                                stage / "neo" / "web" / "static" / "desktop", allow,
                                                None if desktop_in_package else out_dir / "desktop")
            hits += dhits
        bad = neo_leakcheck.blocking(hits)
        if bad:
            report = out_dir / f"{top}.leakcheck.md"
            report.write_text(neo_leakcheck.markdown(hits))
            raise ReleaseError(
                f"LEAK GATE: {len(bad)} blocking hit(s) in "
                f"{len({h.file for h in bad})} file(s); refusing to build. "
                f"Report: {report}. First: {bad[0].file}:{bad[0].line} [{bad[0].pattern}]")
        manifest = {
            "name": "neo",
            "version": version,
            "release_name": release_name(stage),
            "source_sha": stats["sha"],
            "source_ref": ref if from_dir is None else "dir",
            "source_tree_sha256": stats.get("tree_sha256"),
            "built_at": _now(),
            "channel": channel,
            "min_upgrade_from": min_upgrade_from,
            "migrations": _migrations(stage),
            "python": _requirements(stage),
            "python_sha256": {c: signing.sha256_file(stage / f)
                              for c, f in _requirements(stage).items()},
            "spa": spa_info,
            "desktop": desktop_info,
            "stable_apis": STABLE_APIS,
            "changelog": changelog,
            "builder": {"version": BUILDER_VERSION, "excluded_files": stats["dropped"],
                        "roster": roster_note is None},
            "leakcheck": neo_leakcheck.summarize(hits),
            "files_sha256": _files_sha256(stage),
        }
        (stage / "MANIFEST.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
        write_tar(Path(tmp), top, artifact, stats["commit_time"])

    digest = signing.sha256_file(artifact)
    (out_dir / f"{artifact.name}.sha256").write_text(f"{digest}  {artifact.name}\n")
    (out_dir / f"{top}.manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
    sig = None
    if key is not None:
        sig = signing.sign_file(key, artifact)["sig"]
    return {"ok": True, "artifact": str(artifact), "sha256": digest, "signed": sig is not None,
            "version": version, "source_sha": stats["sha"], "files": len(manifest["files_sha256"]),
            "spa": spa_info, "leakcheck": manifest["leakcheck"],
            **({"note": roster_note} if roster_note else {})}


# ---------------------------------------------------------------- verify

def _open_stream(path: Path):
    """(tarfile stream, proc-or-None) for .tar.zst / .tar.gz / .tar."""
    name = path.name
    if name.endswith(".tar.zst"):
        proc = subprocess.Popen(["zstd", "-dc", "-q", str(path)], stdout=subprocess.PIPE)
        return tarfile.open(fileobj=proc.stdout, mode="r|"), proc
    if name.endswith(".tar.gz") or name.endswith(".tgz"):
        return tarfile.open(path, mode="r|gz"), None
    return tarfile.open(path, mode="r|"), None


def verify(tarball: Path, pubkey: Path | None, sig_path: Path | None = None) -> dict:
    errors: list[str] = []
    res: dict = {"artifact": str(tarball), "sha256": None, "signature": None}
    if not tarball.is_file():
        return {**res, "ok": False, "errors": [f"no such file: {tarball}"]}
    res["sha256"] = signing.sha256_file(tarball)
    if pubkey is not None:
        pub = signing.load_public_key(pubkey)
        ok = signing.verify_file(pub, tarball, sig_path=sig_path)
        res["signature"] = "valid" if ok else "INVALID"
        if not ok:
            errors.append("signature missing or does not match the pinned public key")
    else:
        res["signature"] = "not checked (no --pubkey)"
    m = re.match(r"^(neo-(.+?))\.tar(?:\.zst|\.gz)?$", tarball.name)
    top = m.group(1) if m else None
    seen: dict[str, str] = {}
    manifest = None
    import hashlib
    try:
        tf, proc = _open_stream(tarball)
        with tf:
            for mem in tf:
                name = mem.name
                if name.startswith("/") or ".." in name.split("/"):
                    errors.append(f"unsafe path: {name}")
                    continue
                if top and not (name == top or name.startswith(top + "/")):
                    errors.append(f"entry outside {top}/: {name}")
                    continue
                if not (mem.isfile() or mem.isdir() or mem.issym()):
                    errors.append(f"special file not allowed: {name}")
                    continue
                if mem.issym():
                    tgt = os.path.normpath(os.path.join(os.path.dirname(name), mem.linkname))
                    if mem.linkname.startswith("/") or not (tgt == top or tgt.startswith(top + "/")):
                        errors.append(f"symlink escapes the release: {name} -> {mem.linkname}")
                    continue
                if not mem.isfile():
                    continue
                rel = name[len(top) + 1:] if top else name.split("/", 1)[-1]
                fh = tf.extractfile(mem)
                data_h = hashlib.sha256()
                buf = b"" if rel == "MANIFEST.json" else None
                for block in iter(lambda: fh.read(1 << 20), b""):
                    data_h.update(block)
                    if buf is not None:
                        buf += block
                if buf is not None:
                    manifest = json.loads(buf)
                else:
                    seen[rel] = data_h.hexdigest()
        if proc:
            proc.wait(timeout=60)
            if proc.returncode:
                errors.append(f"zstd exited {proc.returncode}")
    except (tarfile.TarError, OSError, ValueError) as exc:
        errors.append(f"unreadable archive: {type(exc).__name__}: {exc}")
    if manifest is None:
        errors.append("MANIFEST.json missing")
    else:
        res["version"] = manifest.get("version")
        res["source_sha"] = manifest.get("source_sha")
        res["channel"] = manifest.get("channel")
        if top and f"neo-{manifest.get('version')}" != top:
            errors.append(f"manifest version {manifest.get('version')} does not match {top}")
        want = manifest.get("files_sha256") or {}
        missing = sorted(set(want) - set(seen))
        extra = sorted(set(seen) - set(want))
        changed = sorted(k for k in set(want) & set(seen) if want[k] != seen[k])
        if missing:
            errors.append(f"{len(missing)} file(s) in MANIFEST missing from archive, e.g. {missing[:3]}")
        if extra:
            errors.append(f"{len(extra)} file(s) not in MANIFEST, e.g. {extra[:3]}")
        if changed:
            errors.append(f"{len(changed)} file(s) differ from MANIFEST sha256, e.g. {changed[:3]}")
        res["files"] = len(seen)
        res["desktop"] = manifest.get("desktop")
    res["ok"] = not errors
    res["errors"] = errors
    return res


# ---------------------------------------------------------------- publish

def _find_artifact(d: Path, version: str) -> Path | None:
    for ext in (".tar.zst", ".tar.gz"):
        p = d / f"neo-{version}{ext}"
        if p.exists():
            return p
    return None


def _vkey(v: str) -> tuple:
    base = v.split("+", 1)[0]
    return tuple(int(x) for x in base.split("."))


def read_channel(feed: Path, channel: str) -> dict | None:
    p = feed / "v1" / "channels" / f"{channel}.json"
    return json.loads(p.read_text()) if p.exists() else None


def record_days(asked: int | None) -> int:
    """How long the record about to be signed is good for."""
    if asked is not None:
        return asked
    from neo.core import org_config
    try:
        return org_config.update_record_days()
    except ValueError:
        raise ReleaseError("NEO_POINTER_TTL_DAYS must be a whole number of days") from None


def publish(*, version: str, channel: str, key_path: Path | None = None, artifacts: Path,
            feed: Path, base_url: str | None = None, allow_downgrade: bool = False,
            skip_beta: bool = False, published_by: str | None = None, key=None,
            announce: list[dict] | None = None, bootstrap_feed_url: str | None = None,
            pointer_ttl_days: int = 0) -> dict:
    if channel not in CHANNELS:
        raise ReleaseError(f"channel must be one of {CHANNELS}")
    if pointer_ttl_days < 0:
        raise ReleaseError("--pointer-ttl-days must be >= 0")
    if bootstrap_feed_url is not None:
        from neo.release import bootstrap as _bs
        try:
            bootstrap_feed_url = _bs.check_feed_url(bootstrap_feed_url)
        except _bs.BootstrapError as exc:
            raise ReleaseError(str(exc)) from None
    if key is None:
        if key_path is None:
            raise ReleaseError("publish needs --key or NEO_SIGNING_KEY")
        key = signing.load_private_key(key_path)
    art_dir = feed / "artifacts"
    art = _find_artifact(art_dir, version) or _find_artifact(artifacts, version)
    if art is None:
        raise ReleaseError(f"no artifact for {version} in {artifacts} or {art_dir}")
    # The artifact must verify against THIS key before anyone is pointed at it.
    with tempfile.TemporaryDirectory() as td:
        pub = Path(td) / "pub"
        pub.write_bytes(signing.public_pem(key.public_key()))
        v = verify(art, pub)
    if not v["ok"]:
        raise ReleaseError(f"artifact {art.name} does not verify: {v['errors']}")
    if channel == "stable" and not skip_beta:
        hist = feed / "v1" / "channels" / "beta.history.jsonl"
        was_beta = hist.exists() and any(
            json.loads(l).get("version") == version for l in hist.read_text().splitlines() if l.strip())
        if not was_beta:
            raise ReleaseError(f"{version} was never on beta; stable takes the SAME artifact "
                               "after beta testing (--skip-beta to override deliberately)")
    # Would the apps of the last release still take updates after this one?
    try:
        key_change.check_package(feed, channel, art, version)
    except key_change.KeyChangeError as exc:
        raise ReleaseError(str(exc)) from None
    cur = read_channel(feed, channel)
    if cur and not allow_downgrade and _vkey(version) < _vkey(cur["version"]):
        raise ReleaseError(f"{channel} is at {cur['version']}; refusing to move it back to "
                           f"{version} (--allow-downgrade)")
    # The app files this package lists go up first; the list is the signed one
    # inside the package, not the loose manifest next to it.
    place_desktop_files((v.get("desktop") or {}).get("downloads") or {},
                        [artifacts / "desktop"], feed)
    art_dir.mkdir(parents=True, exist_ok=True)
    if art.parent.resolve() != art_dir.resolve():
        for src in (art, Path(str(art) + ".sig"), artifacts / f"neo-{version}.manifest.json"):
            if src.exists():
                shutil.copy2(src, art_dir / src.name)
        art = art_dir / art.name
    mpath = art_dir / f"neo-{version}.manifest.json"
    manifest = json.loads(mpath.read_text()) if mpath.exists() else {}
    slim = {k: v_ for k, v_ in manifest.items() if k != "files_sha256"}
    url = (base_url.rstrip("/") if base_url else DEFAULT_ARTIFACT_URL) + "/" + art.name
    pointer = {
        "channel": channel,
        "version": version,
        "url": url,
        "sha256": signing.sha256_file(art),
        "sig": (Path(str(art) + ".sig")).read_text().strip(),
        "manifest": slim,
        "min_upgrade_from": manifest.get("min_upgrade_from"),
        "published_at": _now(),
        # Machine-checkable age: the one-line installer refuses a pointer whose
        # expires_at has passed (a feed replaying an old signed record).
        "issued_at": int(_dt.datetime.now(_dt.timezone.utc).timestamp()),
        "publisher_key": signing.fingerprint(signing.public_pem(key.public_key())),
        "publisher_keys": announce_list(key, announce),
    }
    if pointer_ttl_days:
        pointer["expires_at"] = pointer["issued_at"] + int(pointer_ttl_days) * 86400
    ch_dir = feed / "v1" / "channels"
    ch_dir.mkdir(parents=True, exist_ok=True)
    body = (json.dumps(pointer, indent=1, sort_keys=True) + "\n").encode()
    tmp = ch_dir / f".{channel}.json.tmp"
    tmp.write_bytes(body)
    sig = signing.sign_digest(key, signing.sha256_bytes(body))
    (ch_dir / f".{channel}.json.sig.tmp").write_text(sig + "\n")
    os.replace(ch_dir / f".{channel}.json.sig.tmp", ch_dir / f"{channel}.json.sig")
    os.replace(tmp, ch_dir / f"{channel}.json")
    with open(ch_dir / f"{channel}.history.jsonl", "a") as fh:
        fh.write(json.dumps({"version": version, "release_name": manifest.get("release_name"),
                             "sha256": pointer["sha256"],
                             "published_at": pointer["published_at"],
                             "by": published_by}) + "\n")
    res = {"ok": True, "channel": channel, "version": version,
           "pointer": str(ch_dir / f"{channel}.json"), "sha256": pointer["sha256"]}
    if bootstrap_feed_url:
        res["bootstrap"] = emit_bootstrap(feed=feed, feed_url=bootstrap_feed_url, key=key)
    return res


def emit_bootstrap(*, feed: Path, feed_url: str, key) -> dict:
    """(Re)write feed/install.sh(.sig/.sha256) with this key + feed URL embedded,
    plus the open-channel install-open.sh. The open one is inert until the
    publisher turns feed_open_channel on (its routes 404 until then)."""
    from neo.release import bootstrap as _bs
    try:
        res = _bs.emit(feed, feed_url=feed_url, key=key)
        res["open"] = _bs.emit(feed, feed_url=feed_url, key=key, mode="open")
        return res
    except _bs.BootstrapError as exc:
        raise ReleaseError(str(exc)) from None


def announce_list(key, extra: list[dict] | None) -> list[dict]:
    """``publisher_keys`` for a pointer: the signing key first, then the others.

    Each item is {fingerprint, public_key (PEM), status}. The signing key is
    always present and always "active", whatever the keyring says; an extra
    whose PEM does not match its fingerprint is dropped rather than announced.
    """
    pem = signing.public_pem(key.public_key()).decode()
    me = signing.fingerprint(pem.encode())
    out = [{"fingerprint": me, "public_key": pem, "status": "active"}]
    for k in extra or []:
        try:
            fp = signing.fingerprint(str(k["public_key"]).encode())
        except (KeyError, signing.SigningError):
            continue
        if fp == me or fp != k.get("fingerprint") or any(o["fingerprint"] == fp for o in out):
            continue
        st = k.get("status") if k.get("status") in ("next", "retired") else "retired"
        out.append({"fingerprint": fp, "public_key": k["public_key"], "status": st})
    return out


def load_key(spec: str):
    """A signing key object from ``vault:LABEL`` (in memory) or a 0600 file."""
    if spec.startswith("vault:"):
        from neo.release import keystore
        label = spec[len("vault:"):].strip() or None
        try:
            return keystore.load_signing_key(label)
        except keystore.KeystoreError as exc:
            raise ReleaseError(str(exc)) from None
    return signing.load_private_key(Path(spec))


def load_announce(path: str | None, spec: str | None) -> list[dict] | None:
    """Extra public keys to announce: a keyring/list JSON file, else the
    publisher keyring when signing from the vault, else none."""
    if path:
        data = json.loads(Path(path).read_text())
        return data.get("keys", []) if isinstance(data, dict) else list(data)
    if spec and spec.startswith("vault:"):
        from neo.release import keystore
        return keystore.announced_keys()
    return None


def decrypt_backup_to(backup: Path, out: Path, passphrase: str) -> dict:
    from neo.release import keystore
    try:
        pem = keystore.decrypt_backup(backup.read_bytes(), passphrase)
    except keystore.KeystoreError as exc:
        raise ReleaseError(str(exc)) from None
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, pem)
    finally:
        os.close(fd)
    del pem
    pub = signing.public_pem(signing.load_private_key(out).public_key())
    return {"ok": True, "private_key": str(out), "fingerprint": signing.fingerprint(pub)}


def verify_channel(feed_or_file: Path, pubkey: Path) -> dict:
    """Check a channel pointer's signature (what B's updater does after download)."""
    p = feed_or_file
    body = p.read_bytes()
    sig = Path(str(p) + ".sig").read_text()
    ok = signing.verify_bytes(signing.load_public_key(pubkey), body, sig)
    return {"ok": ok, "pointer": json.loads(body) if ok else None}


def next_version(feed: Path | None, out_dir: Path | None, today: str | None = None) -> str:
    """YYYY.MM.DD.N with N one past anything already built/published today."""
    day = today or _dt.datetime.now(_dt.timezone.utc).strftime("%Y.%m.%d")
    n = 0
    for d in [x for x in (out_dir, feed and feed / "artifacts") if x and x.is_dir()]:
        for p in d.glob(f"neo-{day}.*"):
            m = re.match(rf"neo-{re.escape(day)}\.(\d+)", p.name)
            if m:
                n = max(n, int(m.group(1)))
    return f"{day}.{n + 1}"


# ---------------------------------------------------------------- CLI

def _key_arg(v: str | None) -> str | None:
    return v or os.environ.get("NEO_SIGNING_KEY") or None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="neo_release", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    k = sub.add_parser("keygen", help="generate a publisher signing keypair")
    k.add_argument("--out", required=True)
    k.add_argument("--name", default="publisher")
    k.add_argument("--allow-in-tree", action="store_true",
                   help="allow --out inside a git work tree or the source tree (not recommended)")

    db = sub.add_parser("decrypt-backup", help="restore a passphrase-encrypted key backup")
    db.add_argument("backup")
    db.add_argument("--out", required=True, help="new 0600 PEM file (never overwritten)")

    def _build_args(p, need_version=True):
        p.add_argument("--repo", default=str(REPO))
        src = p.add_mutually_exclusive_group(required=True)
        src.add_argument("--ref", help="git ref of --repo to build")
        src.add_argument("--from-dir", help="build from a plain source tree (no git needed)")
        p.add_argument("--version", required=need_version)
        p.add_argument("--key")
        p.add_argument("--out", default="dist-releases")
        p.add_argument("--spa", choices=["auto", "build", "skip"], default="build",
                       help="build (default): fail if the web UI cannot be built; "
                       "auto: skip it when node_modules is missing; skip: never")
        p.add_argument("--node-modules")
        p.add_argument("--min-upgrade-from")
        p.add_argument("--changelog-file")
        p.add_argument("--allowlist", default=str(neo_leakcheck.DEFAULT_ALLOWLIST))
        p.add_argument("--compression", choices=["auto", "zstd", "gzip"], default="auto")
        p.add_argument("--desktop", help="dir from `publish_desktop.sh --neutral --out DIR`: "
                       "list the neutral desktop app in the package and put its files in "
                       "OUT/desktop/ (publish copies them to the feed)")
        p.add_argument("--desktop-in-package", action="store_true",
                       help="with --desktop: put the app files inside the package instead "
                       "(about 1 GB more per download)")
        p.add_argument("--allow-no-roster", action="store_true",
                       help="build even though NEO_LEAK_ROSTER is unset (names go unscanned). "
                       "Implied when no roster file exists at all (a self-build)")
        p.add_argument("--require-roster", action="store_true",
                       help="publisher builds: refuse when no roster loads, even if none "
                       "is configured")

    b = sub.add_parser("build", help="build + sign an artifact from a git ref")
    _build_args(b)
    b.add_argument("--channel", default="beta", choices=CHANNELS)
    b.add_argument("--unsigned", action="store_true", help="local dry run; never publishable")

    v = sub.add_parser("verify", help="verify an artifact")
    v.add_argument("tarball")
    # install.sh pins the publisher key in NEO_ETC.
    etc_pub = Path(os.environ["NEO_ETC"], "publisher.pub") if os.environ.get("NEO_ETC") else None
    v.add_argument("--pubkey", default=os.environ.get("NEO_PUBLISHER_PUB") or
                   (str(etc_pub) if etc_pub and etc_pub.exists() else None))
    v.add_argument("--sig")

    p = sub.add_parser("publish", help="point a channel at a built artifact (signed)")
    p.add_argument("--version", required=True)
    p.add_argument("--channel", required=True, choices=CHANNELS)
    p.add_argument("--key")
    p.add_argument("--artifacts", default="dist-releases")
    p.add_argument("--feed", required=True)
    p.add_argument("--base-url")
    p.add_argument("--allow-downgrade", action="store_true")
    p.add_argument("--skip-beta", action="store_true")
    p.add_argument("--by")
    p.add_argument("--announce-keys", help="JSON keyring/list of extra public keys to announce")
    p.add_argument("--bootstrap-feed-url",
                   help="https://<feed-host>/api/neo/feed: also emit the one-line install.sh")
    p.add_argument("--pointer-ttl-days", type=int, default=None,
                   help="pointer expires_at = issued_at + N days (0 = none). Default: "
                        "NEO_POINTER_TTL_DAYS, else the org setting update_record_days")

    eb = sub.add_parser("emit-bootstrap", help="write the signed one-line install.sh into a feed")
    eb.add_argument("--feed", required=True)
    eb.add_argument("--feed-url", required=True, help="https://<feed-host>/api/neo/feed")
    eb.add_argument("--key")

    c = sub.add_parser("cut-beta", help="build from a ref and publish it to beta")
    _build_args(c, need_version=False)
    c.add_argument("--feed", required=True)
    c.add_argument("--base-url")
    c.add_argument("--by")
    c.add_argument("--announce-keys", help="JSON keyring/list of extra public keys to announce")
    c.add_argument("--bootstrap-feed-url")

    rw = sub.add_parser("rewrite", help="apply EXPORT_REWRITES to an exported source tree")
    rw.add_argument("dir")

    vc = sub.add_parser("verify-channel", help="verify a signed channel pointer")
    vc.add_argument("pointer")
    vc.add_argument("--pubkey", required=True)

    a = ap.parse_args(argv)
    try:
        if a.cmd == "keygen":
            problem = keygen_location_problem(Path(a.out))
            if problem and not a.allow_in_tree:
                raise ReleaseError(f"refusing to write a private key: {problem}. Use a directory "
                                   "outside the source tree, e.g. --out ~/neo-keys "
                                   "(--allow-in-tree overrides)")
            res = signing.generate_keypair(a.out, a.name)
        elif a.cmd == "decrypt-backup":
            pw = os.environ.get("NEO_BACKUP_PASSPHRASE")
            if pw is None:
                import getpass
                pw = getpass.getpass("backup passphrase: ")
            res = decrypt_backup_to(Path(a.backup), Path(a.out), pw)
        elif a.cmd in ("build", "cut-beta"):
            spec = _key_arg(a.key)
            key = load_key(spec) if spec and not getattr(a, "unsigned", False) else None
            version = a.version or next_version(Path(a.feed), Path(a.out))
            res = build(repo=Path(a.repo), ref=a.ref, version=version,
                        channel=getattr(a, "channel", "beta"), key=key,
                        out_dir=Path(a.out), spa=a.spa,
                        node_modules=Path(a.node_modules) if a.node_modules else None,
                        min_upgrade_from=a.min_upgrade_from,
                        changelog=Path(a.changelog_file).read_text() if a.changelog_file else "",
                        allowlist=Path(a.allowlist) if a.allowlist else None, compression=a.compression,
                        unsigned=getattr(a, "unsigned", False),
                        allow_no_roster=a.allow_no_roster,
                        require_roster=a.require_roster,
                        from_dir=Path(a.from_dir) if a.from_dir else None,
                        desktop=Path(a.desktop) if a.desktop else None,
                        desktop_in_package=a.desktop_in_package)
            if a.cmd == "cut-beta":
                res["publish"] = publish(version=version, channel="beta", key=key,
                                         artifacts=Path(a.out), feed=Path(a.feed),
                                         base_url=a.base_url, published_by=a.by,
                                         announce=load_announce(a.announce_keys, spec),
                                         bootstrap_feed_url=a.bootstrap_feed_url,
                                         pointer_ttl_days=record_days(None))
        elif a.cmd == "verify":
            res = verify(Path(a.tarball), Path(a.pubkey) if a.pubkey else None,
                         Path(a.sig) if a.sig else None)
        elif a.cmd == "publish":
            spec = _key_arg(a.key)
            if spec is None:
                raise ReleaseError("publish needs --key or NEO_SIGNING_KEY")
            res = publish(version=a.version, channel=a.channel, key=load_key(spec),
                          artifacts=Path(a.artifacts), feed=Path(a.feed), base_url=a.base_url,
                          allow_downgrade=a.allow_downgrade, skip_beta=a.skip_beta,
                          published_by=a.by, announce=load_announce(a.announce_keys, spec),
                          bootstrap_feed_url=a.bootstrap_feed_url,
                          pointer_ttl_days=record_days(a.pointer_ttl_days))
        elif a.cmd == "emit-bootstrap":
            spec = _key_arg(a.key)
            if spec is None:
                raise ReleaseError("emit-bootstrap needs --key or NEO_SIGNING_KEY")
            res = emit_bootstrap(feed=Path(a.feed), feed_url=a.feed_url, key=load_key(spec))
        elif a.cmd == "rewrite":
            res = apply_rewrites(Path(a.dir))
        elif a.cmd == "verify-channel":
            res = verify_channel(Path(a.pointer), Path(a.pubkey))
        else:  # pragma: no cover
            raise ReleaseError(f"unknown command {a.cmd}")
    except (ReleaseError, signing.SigningError, neo_leakcheck.AllowlistError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stdout)
        return 3
    print(json.dumps(res, indent=1))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
