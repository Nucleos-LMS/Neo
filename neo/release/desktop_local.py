"""The publisher's OWN desktop download follows stable.

Installs get the desktop app inside each release (staged by
tools/neo_release.py and served from the runtime static dir). The publisher never installs a release, so
its served copy only moved when someone ran tools/publish_desktop.sh by hand:
it sat at 0.6.6 while desktop/package.json said 0.8.0, and every device
attached to the publisher stayed on 0.6.6.

After a successful Publish to stable (neo.release.job), or from the
super-admin "Update desktop app from stable" button, ``sync()``:

1. reads what stable ships: the stable pointer -> its build manifest ->
   ``desktop.version`` and ``source_sha``;
2. does nothing unless that desktop version is NEWER than what this server
   serves (semver; never a downgrade, and no 10-minute build to find out);
3. builds the app from the stable commit (git archive, like cut-beta) but
   STAMPED with this server's own public origin, not neutral. Why stamped:
   desktop/server.js falls back to the bundled server-default.json when an
   install has no serverBase in its config, and installs made from Setup.exe
   or the browser .zip, or never paired, have none. 0.6.6 had the same
   fallback, so swapping such a device onto a neutral build would leave it
   asking for its server. A neutral build is right for a release (each
   instance's installer names itself); the publisher serving its own devices
   is exactly the case the stamp exists for;
4. installs it into the served dir atomically: every asset goes in first
   (os.replace, same filesystem), manifest.json is replaced LAST, so a
   device never reads a manifest naming a file that is not there yet.
   install.sh / install.ps1 / bridge.* are never touched; the Echo-* alias
   names are written like publish_desktop.sh writes them; the three newest
   versions' archives are kept.

Nothing here can fail a publish: job.py records the outcome on the publish
job as ``desktop_local`` and the Releases pane shows it.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

from neo.release import desktop_publish

# == tools/neo_release.py DESKTOP_ASSET_RE (a test pins the two together).
ASSET_RE = re.compile(
    r"^(Neo|Echo)-("
    r"\d[\w.]*-(arm64|x64|win-x64)\.tgz"
    r"|mac-(AppleSilicon|Intel)\.tgz|windows-x64\.tgz"
    r"|mac-(AppleSilicon|Intel)\.zip"
    r"|Setup(-\d[\w.]*)?\.exe)$")
BUILD_INFO = "desktop-build.json"
MANIFEST = "manifest.json"
_VERSIONED_RE = re.compile(
    r"^(?:(?:Neo|Echo)-(\d+\.\d+\.\d+)-(?:arm64|x64|win-x64)\.tgz"
    r"|Neo-Setup-(\d+\.\d+\.\d+)\.exe)$")
KEEP_VERSIONS = 3


class SyncError(Exception):
    """The served desktop copy could not be updated (recorded, never raised
    into a publish)."""


class WaitingForSignature(SyncError):
    """The build is fine; nobody has signed it yet."""


# ---------------------------------------------------------------- versions

def parse_version(v) -> tuple[int, int, int] | None:
    m = re.match(r"^\s*v?(\d+)\.(\d+)\.(\d+)", str(v or ""))
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def newer(a, b) -> bool:
    """True when version ``a`` is strictly newer than ``b`` (an unreadable
    ``b`` -- nothing served yet -- counts as older; an unreadable ``a`` never
    wins)."""
    pa, pb = parse_version(a), parse_version(b)
    if pa is None:
        return False
    return pb is None or pa > pb


# ---------------------------------------------------------------- where

def served_dir() -> Path:
    """The desktop downloads this server serves: NEO_DESKTOP_STATIC_DIR, else
    the runtime static dir's desktop/ (<NEO_DATA>/static/desktop)."""
    v = (os.environ.get("NEO_DESKTOP_STATIC_DIR") or "").strip()
    if v:
        return Path(v)
    from neo.core import paths
    return paths.runtime_static_dir() / "desktop"


def read_manifest(d: Path) -> dict | None:
    try:
        m = json.loads((Path(d) / MANIFEST).read_text())
    except (OSError, ValueError):
        return None
    return m if isinstance(m, dict) else None


def served_version(d: Path | None = None) -> str | None:
    m = read_manifest(d or served_dir())
    return str(m["version"]) if m and m.get("version") else None


def _build_manifest(version: str) -> dict | None:
    from neo.release import job as release_job
    for d in (release_job.out_dir(), release_job.feed_dir() / "artifacts"):
        try:
            m = json.loads((d / f"neo-{version}.manifest.json").read_text())
        except (OSError, ValueError):
            continue
        if isinstance(m, dict):
            return m
    return None


def stable_desktop() -> dict:
    """What stable ships: {release, sha, desktop} (any may be None)."""
    from neo.release import job as release_job
    p = release_job.feed_dir() / "v1" / "channels" / "stable.json"
    try:
        ptr = json.loads(p.read_text())
    except (OSError, ValueError):
        return {"release": None, "sha": None, "desktop": None}
    release = ptr.get("version")
    emb = ptr.get("manifest") if isinstance(ptr.get("manifest"), dict) else {}
    built = _build_manifest(str(release)) if release else None
    built = built or {}
    sha = emb.get("source_sha") or built.get("source_sha")
    desk = emb.get("desktop") or built.get("desktop") or {}
    return {"release": release, "sha": sha,
            "desktop": (desk or {}).get("version") if isinstance(desk, dict) else None}


def status() -> dict:
    """For GET /api/neo/releases: what this server serves vs what stable ships."""
    served = served_version()
    st = stable_desktop()
    stable = st["desktop"]
    return {"served": served, "stable": stable, "stable_release": st["release"],
            # Only "behind" is worth a warning: a promotion can put this
            # server AHEAD of stable (desktop follows promotions too), and
            # it is never downgraded.
            "differs": bool(stable) and served != stable,
            "ahead": bool(stable) and newer(served, stable),
            "update_available": bool(stable) and newer(stable, served)}


# ---------------------------------------------------------------- build

def neo_twin(origin: str) -> str:
    """``https://echo.<org>`` -> ``https://neo.<org>`` (scheme and port kept);
    "" for any origin that is not an ``echo.`` host. The product was renamed
    Echo -> Neo and an instance served at echo.<org> is ALSO served at
    neo.<org>; this names the new host, it does not say the host exists."""
    from urllib.parse import urlsplit
    o = str(origin or "").strip().rstrip("/")
    try:
        u = urlsplit(o)
    except ValueError:
        return ""
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https") or not host.startswith("echo.") or len(host) <= 5:
        return ""
    port = f":{u.port}" if u.port else ""
    return f"{u.scheme}://neo.{host[5:]}{port}"


def _same_instance(a: str, b: str, timeout: float = 6.0) -> bool:
    """Do origins ``a`` and ``b`` serve the SAME instance? Both must answer
    /static/desktop/manifest.json with identical, non-empty bytes (one file on
    one disk). Any error is "no": a stamp must never name a host that might be
    some other server."""
    import urllib.request

    def get(o: str) -> bytes:
        req = urllib.request.Request(o.rstrip("/") + "/static/desktop/manifest.json",
                                     headers={"Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 — https origins only
            return r.read(65536)
    try:
        x, y = get(a), get(b)
    except Exception:  # noqa: BLE001
        return False
    return bool(x.strip()) and x == y


def public_base(*, probe: bool = True) -> str:
    """The origin a desktop build is stamped with (and installers name).

    NEO_PUBLIC_BASE_URL wins. Otherwise public_base_url(), EXCEPT that an
    ``echo.<org>`` base whose ``neo.<org>`` twin serves the same instance
    gives the twin (Avery: the desktop apps must not still name
    the echo.<org> host). The twin counts when it is a configured alias
    (public_origins) or, with ``probe``, when it answers with the same
    desktop manifest. The old host keeps working: installs saved on it move
    themselves to the stamped twin (desktop/server.js renamedTwin)."""
    v = (os.environ.get("NEO_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if v:
        return v
    from neo.core import org_config
    base = (org_config.public_base_url() or "").strip().rstrip("/")
    twin = neo_twin(base)
    if not twin:
        return base
    try:
        origins = [o.rstrip("/").lower() for o in org_config.public_origins()]
    except Exception:  # noqa: BLE001 — an unreadable alias list is "no alias"
        origins = []
    if twin.lower() in origins:
        return twin
    if probe and _same_instance(base, twin):
        return twin
    return base


def reg_vendor() -> str:
    """The NSIS registry vendor publish_desktop.sh would read in-tree (the
    git-archive copy has no venv to read it with, so it is passed in)."""
    v = (os.environ.get("NEO_DESKTOP_REG_VENDOR") or "").strip()
    if v:
        return v
    try:
        from neo.core import org_config
        n = org_config.get("org_name") or ""
    except Exception:  # noqa: BLE001 — the product name is the safe default
        n = ""
    return re.sub(r"[^A-Za-z0-9 ._-]", "", str(n)).strip() or "Neo"


def build_stamped(sha: str, *, wait: bool = True) -> Path:
    """The desktop app at ``sha`` stamped with this server's origin."""
    from neo.release import job as release_job
    base = public_base()
    if not base:
        raise SyncError("this server has no public_base_url: a stamped build would "
                        "name no server, so it was not built")
    vendor = reg_vendor()
    # This server's own paired Macs keep taking remote updates with no pinned
    # key: the stamped build carries the opt-in, a release
    # never does. An operator turns it off with NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES=0.
    unsigned = (os.environ.get("NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES") or "1").strip()
    tag = hashlib.sha256(f"{base}\n{vendor}\n{unsigned}".encode()).hexdigest()[:10]
    root = release_job.out_dir() / "desktop-cache-stamped"
    try:
        root.mkdir(parents=True, exist_ok=True)
        # A release job and a desktop update may both want it: one builds, the
        # other waits and finds it, or with wait=False leaves it alone.
        with open(root / ".lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            d, _ = release_job.build_desktop(
                sha, neutral=False, cache_suffix=f"stamped-{tag}",
                env_extra={"NEO_PUBLIC_BASE_URL": base, "NEO_DESKTOP_REG_VENDOR": vendor,
                           "NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES": unsigned})
    except BlockingIOError:
        raise SyncError("another job is building this server's own copy right now") from None
    except (release_job.DesktopBuildError, OSError) as e:
        raise SyncError(f"desktop build failed: {e}") from e
    return d


# ---------------------------------------------------------------- install

def _urls(sect):
    for k, u in (sect or {}).items():
        if k == "version":
            continue
        if isinstance(u, dict):
            yield from _urls(u)
        elif isinstance(u, str):
            yield u


def _manifest_files(m: dict) -> list[str]:
    return [Path(u).name for s in ("mac", "win") for u in _urls(m.get(s))]


_replace = os.replace  # tests record the order of the swaps


def install(src: Path, dest: Path | None = None, *, force: bool = False) -> dict:
    """Put the build in ``src`` into the served ``dest``. Skips (never
    downgrades) unless the build is newer than what is served."""
    src = Path(src)
    dest = Path(dest) if dest else served_dir()
    m = read_manifest(src)
    if not m or not m.get("version"):
        raise SyncError("the build has no readable manifest.json")
    new_v = str(m["version"])
    names = {p.name for p in src.iterdir() if p.is_file() and ASSET_RE.match(p.name)}
    missing = [f for f in _manifest_files(m) if f not in names]
    if missing:
        raise SyncError("the build's manifest names assets that are not there: "
                        + ", ".join(sorted(missing)))
    old_v = served_version(dest)
    if not force and not newer(new_v, old_v):
        return {"state": "skipped", "reason": "not_newer", "served": old_v, "built": new_v}
    dest.mkdir(parents=True, exist_ok=True)
    stage = dest / f".sync-{os.getpid()}-{int(time.time())}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()
    try:
        extra = [BUILD_INFO] if (src / BUILD_INFO).is_file() else []
        for n in sorted(names) + extra + [MANIFEST]:
            shutil.copy2(src / n, stage / n)
        # The signature belongs to these exact manifest bytes: it goes where they
        # go. With update keys pinned it must be there and valid.
        signed = (src / desktop_publish.SIG).is_file()
        if signed:
            shutil.copy2(src / desktop_publish.SIG, stage / desktop_publish.SIG)
        try:
            desktop_publish.check(stage, dest)
        except desktop_publish.SignatureNeeded as e:
            raise WaitingForSignature(str(e)) from e
        except desktop_publish.PublishError as e:
            raise SyncError(str(e)) from e
        # Assets first: a device that reads the new manifest must find every
        # file it names. A build that could not sign has no zip; a stale
        # signed zip of an older version must not stay beside it.
        for n in sorted(names) + extra:
            _replace(stage / n, dest / n)
        for z in ("Neo-mac-AppleSilicon.zip", "Neo-mac-Intel.zip"):
            if z not in names and (dest / z).exists():
                (dest / z).unlink()
        # A device reading between these two swaps sees a mismatch, refuses,
        # and takes the update on its next check.
        if signed:
            _replace(stage / desktop_publish.SIG, dest / desktop_publish.SIG)
        else:  # an older version's signature says nothing about this one
            (dest / desktop_publish.SIG).unlink(missing_ok=True)
        _replace(stage / MANIFEST, dest / MANIFEST)  # LAST
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    pruned = _prune(dest)
    gone = [f for f in _manifest_files(read_manifest(dest) or {}) if not (dest / f).is_file()]
    if gone:
        raise SyncError("after install the manifest names missing files: " + ", ".join(gone))
    return {"state": "updated", "from": old_v, "to": new_v, "files": len(names) + len(extra) + 1,
            "pruned": pruned}


def _prune(dest: Path) -> list[str]:
    """Keep the KEEP_VERSIONS newest versions' archives; aliases, scripts and
    unversioned files are never touched."""
    by_v: dict[tuple, list[Path]] = {}
    for p in dest.iterdir():
        mm = _VERSIONED_RE.match(p.name)
        if p.is_file() and mm:
            by_v.setdefault(parse_version(mm[1] or mm[2]), []).append(p)
    out = []
    for v in sorted(by_v, reverse=True)[KEEP_VERSIONS:]:
        for p in by_v[v]:
            p.unlink(missing_ok=True)
            out.append(p.name)
    return sorted(out)


# ---------------------------------------------------------------- the job

def desktop_version_at(sha: str) -> str | None:
    """desktop/package.json's version at commit ``sha`` (None if unreadable)."""
    import subprocess
    from neo.release import job as release_job
    try:
        p = subprocess.run([*release_job.GIT, "-C", str(release_job.REPO), "show",
                            f"{sha}:desktop/package.json"],
                           capture_output=True, text=True, timeout=30)
        if p.returncode != 0:
            return None
        v = json.loads(p.stdout).get("version")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return str(v) if parse_version(v) else None


def promoted_desktop(sha: str) -> dict:
    """The same shape as stable_desktop(), for a promoted deploy commit."""
    return {"release": f"promotion {str(sha)[:12]}", "sha": sha,
            "desktop": desktop_version_at(sha)}


def sync(*, force: bool = False, sha: str | None = None) -> dict:
    """One sync: a result dict, state in updated / skipped / failed.

    With no ``sha`` the source is stable (after a Publish to stable, or the
    Settings button). With ``sha`` it is that commit: a promotion just put it
    live on this server, so the devices attached to this server get the
    desktop app that ships with the code they talk to (Avery: the
    0.8 update arrived only after a manual sync, "not after the last
    promotion"). Either way: semver-newer than served, or nothing happens.
    """
    st = promoted_desktop(sha) if sha else stable_desktop()
    served = served_version()
    base = {"source": "promotion" if sha else "stable",
            "stable_release": st["release"], "stable": st["desktop"], "served": served}
    if not st["release"]:
        return base | {"state": "skipped", "reason": "no_stable_release"}
    if not st["desktop"]:
        return base | {"state": "skipped", "reason": (
            "commit_has_no_desktop" if sha else "stable_has_no_desktop")}
    if not force and not newer(st["desktop"], served):
        return base | {"state": "skipped", "reason": "not_newer"}
    if not st["sha"]:
        return base | {"state": "failed", "error": "stable has no source commit to build from"}
    try:
        built = build_stamped(str(st["sha"]))
        r = install(built, force=force)
    except WaitingForSignature:
        return base | {"state": "waiting", "reason": "needs_signature", "to": st["desktop"],
                       **desktop_publish.describe(built)}
    except SyncError as e:
        return base | {"state": "failed", "error": str(e)[:600]}
    return base | r | {"served": served_version()}


# ---------------------------------------------------------------- promotion

def follow_promotion(sha: str, *, by: str = "") -> dict:
    """Called by tools/neo_promote.py after a HEALTHY promotion landed ``sha``.

    Queues the detached sync-desktop job (built from ``sha``) only when the
    desktop version at ``sha`` is newer than what this server serves, so an
    ordinary promotion costs one ``git show`` and no build. Never raises: the
    promotion already succeeded, this is bookkeeping on top of it.
    """
    from neo.release import job as release_job
    try:
        if not release_job.desktop_enabled():
            return {"state": "skipped", "reason": "NEO_RELEASE_DESKTOP=off"}
        ver = desktop_version_at(sha)
        served = served_version()
        if not ver:
            return {"state": "skipped", "reason": "commit_has_no_desktop", "served": served}
        if not newer(ver, served):
            return {"state": "skipped", "reason": "not_newer", "to": ver, "served": served}
        started = release_job.launch_detached("sync-desktop", sha=sha, by=by,
                                              via="promotion")
        return {"state": "queued", "job": started["job"], "to": ver, "served": served}
    except release_job.AlreadyRunning as e:
        return {"state": "already_running", "job": e.job_id}
    except Exception as e:  # noqa: BLE001 — recorded, never fatal
        return {"state": "failed", "error": f"{type(e).__name__}: {e}"[:300]}


if __name__ == "__main__":  # python3 -m neo.release.desktop_local follow <sha> [by]
    import sys
    if len(sys.argv) >= 3 and sys.argv[1] == "follow":
        print(json.dumps(follow_promotion(sys.argv[2],
                                          by=sys.argv[3] if len(sys.argv) > 3 else "")))
        raise SystemExit(0)
    raise SystemExit("usage: python3 -m neo.release.desktop_local follow <sha> [by]")
