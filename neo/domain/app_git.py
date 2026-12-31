"""A real git repository per Neo app, stored in the Neo DB.

WHY. An app's history today is ``app_ui_versions``: one row
per file per ``put_file``, keyed ``(slug, version, path)``. That gives content
history and attribution, but no CHANGESET. Uploading seven files for one ask
makes seven unrelated versions; nothing records that they changed TOGETHER and
BECAUSE OF one request. You can roll back a file. You cannot roll back a
change. That is the hole this closes.

It is real git rather than a ``changesets`` table, because once the objects are
real, ``log``, ``diff``, ``blame``, ``bisect`` and ``bundle`` are all free. The
export case in particular becomes one file the owner can ``git clone``, with no
exporter to write and no format to invent.

THE DB IS AUTHORITATIVE; DISK IS A CACHE.
Git objects are content-addressed and immutable, which makes them a perfect fit
for rows: ``(slug, sha) -> loose object bytes``, append-only, deduplicating by
construction. Refs are a tiny second table. The working copy under
``<apps root>/<slug>/git`` can be deleted at any moment and rebuilt
from those rows, so a Neo DB backup carries every app's full history and a
non-technical owner never has to know git is involved.

SOURCE ONLY — NEVER BUILD ARTIFACTS (see ``_artifact_reason``).
Product13 is the proof: its ``app-dist`` is a 2.2 MB ``better_sqlite3.node`` plus a
2.6 MB esbuild bundle that differs byte-for-byte on every rebuild. Fifty
revisions of that is ~250 MB of undedupable binary in the Neo DB for ONE app.
Source plus a build recipe goes in git; built releases stay in the file store
they already live in (``app_ui_files`` / the release dirs).

This module is deliberately NOT wired into ``app_ui.put_file``. Those files are
the DEPLOYED BUNDLE — for Product13, build output. The git tree is the app's
source, a separate thing with a separate lifecycle.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import zlib
from pathlib import Path

from neo.domain import org_apps
from neo.core.config import env_get

# A single commit may not exceed these. Generous for source, far under the size
# where a binary would slip through unnoticed.
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_TREE_BYTES = 32 * 1024 * 1024
MAX_FILES = 2_000
# Matches app_ui's identifier rules; the slug becomes a directory name.
_SLUG_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DEFAULT_BRANCH = "main"
# Neo writes this file; a caller never does. It is the app's CONFIGURATION
# rendered as source, so "who changed the egress domains, and when" is the
# same question as "who changed this line of code" and has the same answer.
CONFIG_PATH = "echo.app.json"

def _apps_root() -> Path:
    """Resolved per call, never cached at import.

    ``update_app`` now syncs config into the tree, so this module gets
    imported deep inside callers that never meant to touch git — and a root
    frozen at import time would point at the LIVE apps root for any of
    them, where ``ensure_repo`` creates directories. Reading the env each
    time means setting NEO_APPS_ROOT actually works, whenever it is set.
    The same root app_service.SERVICE_ROOT uses: ``<root>/<slug>/git``.
    """
    from neo.core import paths as _paths
    return Path(env_get("NEO_APPS_ROOT") or _paths.apps_root())

# --- the source-only rule ---------------------------------------------------
#
# Extensions that are compiled output or an archive, never something a human
# edits. A dependency directory is matched as a PATH SEGMENT so a legitimate
# file merely named "dist.ts" is unaffected.
_ARTIFACT_SUFFIXES = {
    ".node", ".so", ".dylib", ".dll", ".exe", ".a", ".o", ".obj", ".class",
    ".pyc", ".pyo", ".wasm", ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz",
    ".7z", ".rar", ".jar", ".war", ".whl", ".deb", ".rpm", ".dmg", ".pdb",
}
_ARTIFACT_DIRS = {
    "node_modules", "dist", "build", "out", "target", ".venv", "venv",
    "__pycache__", ".next", ".nuxt", ".cache", "coverage", "app-dist",
    ".git", "releases",
}


def _artifact_reason(path: str) -> str | None:
    """Why this path is build output, or None if it is source.

    Returns a SENTENCE, not a bool, because the caller surfaces it to whoever
    tried the commit and "refused" with no reason is how a rule gets worked
    around instead of followed.
    """
    parts = [p for p in path.split("/") if p]
    for seg in parts[:-1]:
        if seg in _ARTIFACT_DIRS:
            return (f"{path} is under {seg}/, which is build output or a "
                    "dependency tree — the app's git tree holds SOURCE, and a "
                    "rebuild belongs in the release store")
    suffix = Path(parts[-1]).suffix.lower() if parts else ""
    if suffix in _ARTIFACT_SUFFIXES:
        return (f"{path} is a {suffix} binary — compiled output does not "
                "dedupe between revisions and would grow the Neo DB without "
                "bound; commit the source and the build recipe instead")
    return None


# --- schema -----------------------------------------------------------------


def _conn() -> sqlite3.Connection:
    conn = org_apps._conn()
    conn.execute(
        # Content-addressed and immutable, so this is append-only and dedupes
        # by construction: the same blob across fifty revisions is ONE row.
        # `data` is the LOOSE OBJECT bytes exactly as git wrote them (zlib of
        # "<type> <len>\0<payload>"), so a restore is a byte copy rather than
        # a re-encode that has to agree with git on framing.
        "CREATE TABLE IF NOT EXISTS app_git_objects ("
        " slug TEXT NOT NULL,"
        " sha TEXT NOT NULL,"
        " data BLOB NOT NULL,"
        " bytes INTEGER NOT NULL,"
        " created_at INTEGER NOT NULL,"
        " PRIMARY KEY (slug, sha))"
    )
    conn.execute(
        # Refs are the only MUTABLE git state, which is why they are a separate
        # table: restoring a repo is "copy every object, then set the refs".
        "CREATE TABLE IF NOT EXISTS app_git_refs ("
        " slug TEXT NOT NULL,"
        " ref TEXT NOT NULL,"
        " sha TEXT NOT NULL,"
        " updated_by TEXT NOT NULL,"
        " updated_at INTEGER NOT NULL,"
        " PRIMARY KEY (slug, ref))"
    )
    return conn


# --- the working copy -------------------------------------------------------


def repo_path(slug: str) -> Path:
    if not _SLUG_RE.fullmatch(slug or ""):
        raise ValueError("slug must be lowercase [a-z0-9_]")
    return _apps_root() / slug / "git"


def _git(repo: Path, *args: str, env: dict | None = None,
         check: bool = True) -> str:
    """Run git in ``repo``. Hooks off, auto-gc off, no ambient config.

    ``gc.auto=0`` matters for correctness here, not performance: packing would
    replace the loose objects this module reads back into the DB with a
    packfile, and the restore path expects loose bytes.
    """
    base = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo),                 # never read the agent's ~/.gitconfig
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    if env:
        base.update(env)
    out = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null",
         "-c", "gc.auto=0", "-c", "gc.autoDetach=false",
         "-c", "core.autocrlf=false", "-c", "core.fsmonitor=false", *args],
        capture_output=True, text=True, env=base, timeout=120,
    )
    if check and out.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args[:2])} failed for {repo.name}: "
            f"{(out.stderr or out.stdout).strip()[:400]}"
        )
    return out.stdout


def _init(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "-b", DEFAULT_BRANCH, str(repo)],
        capture_output=True, text=True, check=True, timeout=60,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
             "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"},
    )


def ensure_repo(slug: str) -> Path:
    """The materialized working copy for ``slug``, rebuilt from the DB if the
    directory is missing or empty.

    Safe to call on every operation: disk is a cache, and this is the function
    that makes "delete the directory" a non-event.
    """
    repo = repo_path(slug)
    if (repo / ".git").is_dir():
        return repo
    _init(repo)
    restore(slug)
    return repo


def restore(slug: str) -> int:
    """Write every stored object and ref back onto disk, then check out HEAD.

    Returns the number of objects written. The inverse of ``persist``.
    """
    repo = repo_path(slug)
    if not (repo / ".git").is_dir():
        _init(repo)
    conn = _conn()
    try:
        objs = conn.execute(
            "SELECT sha, data FROM app_git_objects WHERE slug = ?", (slug,)
        ).fetchall()
        refs = conn.execute(
            "SELECT ref, sha FROM app_git_refs WHERE slug = ?", (slug,)
        ).fetchall()
    finally:
        conn.close()
    objdir = repo / ".git" / "objects"
    for row in objs:
        sha = row["sha"]
        target = objdir / sha[:2] / sha[2:]
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(row["data"])
    head = None
    for row in refs:
        ref = row["ref"]
        if "/" not in ref:          # defensive: only refs/... live on disk
            continue
        p = repo / ".git" / ref
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(row["sha"] + "\n")
        if ref == f"refs/heads/{DEFAULT_BRANCH}":
            head = row["sha"]
    if head:
        (repo / ".git" / "HEAD").write_text(f"ref: refs/heads/{DEFAULT_BRANCH}\n")
        _git(repo, "reset", "--hard", "-q", head)
    return len(objs)


def persist(slug: str, *, actor: str) -> dict:
    """Copy the repo's loose objects and refs into the DB.

    Called at the end of every write. Objects are inserted with INSERT OR
    IGNORE: a sha that is already stored is the SAME BYTES by definition, so
    re-inserting it is a no-op rather than a conflict to resolve.
    """
    repo = repo_path(slug)
    objdir = repo / ".git" / "objects"
    now = int(time.time())
    rows = []
    for shard in sorted(objdir.glob("??")):
        if not shard.is_dir():
            continue
        for obj in sorted(shard.iterdir()):
            if not obj.is_file():
                continue
            sha = shard.name + obj.name
            if not _SHA_RE.fullmatch(sha):
                continue
            data = obj.read_bytes()
            rows.append((slug, sha, data, len(data), now))
    refs = []
    for line in _git(repo, "show-ref").splitlines():
        sha, _, ref = line.strip().partition(" ")
        if _SHA_RE.fullmatch(sha) and ref:
            refs.append((slug, ref, sha, actor, now))
    conn = _conn()
    try:
        conn.executemany(
            "INSERT OR IGNORE INTO app_git_objects (slug, sha, data, bytes,"
            " created_at) VALUES (?,?,?,?,?)", rows,
        )
        conn.executemany(
            "INSERT INTO app_git_refs (slug, ref, sha, updated_by, updated_at)"
            " VALUES (?,?,?,?,?) ON CONFLICT(slug, ref) DO UPDATE SET"
            " sha=excluded.sha, updated_by=excluded.updated_by,"
            " updated_at=excluded.updated_at", refs,
        )
        conn.commit()
    finally:
        conn.close()
    return {"objects": len(rows), "refs": len(refs)}


# --- the commit-on-changeset path -------------------------------------------


def _authorize(slug: str, actor: str, *, steers: bool = True) -> str:
    """One gate for every write. An app's source is what it DOES, so who may
    change it is the same question as who may change the app."""
    actor = (actor or "").strip().lower()
    if not org_apps.can_manage(slug, actor):
        raise PermissionError("owner_only")
    if steers:
        org_apps.require_may_steer(slug, actor)
    if org_apps.get_spec(slug) is None:
        raise ValueError(f"no app {slug!r}")
    return actor


def commit_changeset(
    slug: str,
    files: dict[str, bytes] | None = None,
    *,
    message: str,
    actor: str,
    deletes: tuple[str, ...] = (),
) -> dict:
    """Write N files and remove M others as ONE commit, then store it.

    This is the whole point of the module: a changeset is the unit, so one ask
    is one commit that can be read, diffed and reverted as a thing. Callers
    that write files one at a time get the old ``app_ui_versions`` behaviour
    back, which is what this exists to replace.
    """
    actor = _authorize(slug, actor)
    message = (message or "").strip()
    if not message:
        raise ValueError("a commit needs a message — it is the record of WHY")
    files = dict(files or {})
    deletes = tuple(deletes or ())
    if not files and not deletes:
        raise ValueError("nothing to commit")

    staged: dict[str, bytes] = {}
    for path, body in files.items():
        stored = _normalize(path)
        if stored == CONFIG_PATH:
            raise ValueError(
                f"{CONFIG_PATH} is Neo's own render of the app record — edit "
                "the record (org_apps.update_app) and the next commit picks "
                "it up; a hand-written copy would just disagree with the DB")
        reason = _artifact_reason(stored)
        if reason:
            raise ValueError(reason)
        body = bytes(body or b"")
        if not body:
            raise ValueError(f"{stored} is empty — delete it instead")
        if len(body) > MAX_FILE_BYTES:
            raise ValueError(
                f"{stored} is {len(body) // 1024} KB, over the "
                f"{MAX_FILE_BYTES // 1024 // 1024} MB per-file limit for source"
            )
        staged[stored] = body
    removed = tuple(_normalize(p) for p in deletes)
    return _commit(slug, staged, removed, message=message, actor=actor)


def _commit(slug: str, staged: dict[str, bytes], removed: tuple[str, ...],
            *, message: str, actor: str) -> dict:
    """The single write path: stage, re-render the manifest, cap, commit,
    persist. Every caller goes through here so no commit can ever carry a
    stale ``echo.app.json``."""
    repo = ensure_repo(slug)
    for stored, body in staged.items():
        target = repo / stored
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
    for stored in removed:
        target = repo / stored
        if target.is_file():
            target.unlink()
    # Re-rendered on EVERY commit, not just a config sync: a source commit
    # that left the manifest at an older revision of the record would make
    # `git show <sha>:echo.app.json` lie about how the app was configured
    # when that code shipped, which is the one question this file exists to
    # answer. Unchanged config writes identical bytes, so git ignores it.
    (repo / CONFIG_PATH).write_bytes(render_config(slug))
    _git(repo, "add", "-A", "--", ".")

    # The tree as a whole, not just what this commit touched: a cap that only
    # counted the delta would let fifty small commits walk past it.
    listing = [l for l in _git(repo, "ls-files", "-z").split("\0") if l]
    if len(listing) > MAX_FILES:
        raise ValueError(f"an app's source tree is capped at {MAX_FILES} files")
    total = sum((repo / p).stat().st_size for p in listing if (repo / p).is_file())
    if total > MAX_TREE_BYTES:
        raise ValueError(
            f"that would put the source tree over "
            f"{MAX_TREE_BYTES // 1024 // 1024} MB — build output belongs in the "
            "release store, not in git"
        )

    ident = {
        "GIT_AUTHOR_NAME": actor, "GIT_AUTHOR_EMAIL": actor,
        "GIT_COMMITTER_NAME": actor, "GIT_COMMITTER_EMAIL": actor,
    }
    out = _git(repo, "status", "--porcelain")
    if not out.strip():
        return {"slug": slug, "committed": False, "reason": "no change",
                "sha": head_sha(slug)}
    _git(repo, "commit", "-q", "-m", message, env=ident)
    sha = _git(repo, "rev-parse", "HEAD").strip()
    stats = persist(slug, actor=actor)
    return {
        "slug": slug, "committed": True, "sha": sha, "message": message,
        "actor": actor, "files": sorted(staged), "deleted": sorted(removed),
        **stats,
    }


def _normalize(path: str) -> str:
    """One repo-relative path, or ValueError. No escape, no absolutes, no dot
    dirs — the same discipline app_ui applies, for the same reason: these
    become real filesystem writes."""
    p = (path or "").strip().replace("\\", "/")
    if not p:
        raise ValueError("empty path")
    if p.startswith("/"):
        # REFUSED, not silently relocated. Quietly turning "/etc/passwd" into
        # "etc/passwd" lands the bytes somewhere the caller did not name, and a
        # leading slash in a source tree is a mistake every time.
        raise ValueError(f"{path!r} is absolute — source paths are relative "
                         "to the app's tree")
    parts = [seg for seg in p.split("/") if seg]
    if any(seg in (".", "..") for seg in parts):
        raise ValueError(f"{path!r} must not traverse directories")
    if any(seg.startswith(".") and seg != ".gitignore" for seg in parts):
        raise ValueError(f"{path!r}: dotfiles other than .gitignore are not "
                         "part of an app's source")
    out = "/".join(parts)
    if len(out) > 300:
        raise ValueError("path too long")
    return out


# --- config is source too ---------------------------------------------------
#
# An app is its code AND its record: the start command, the port, the API
# base, the egress domains, which credential file it binds to, which
# entitlements a human granted. Change the egress list and the app behaves
# differently with not one line of code touched. So the record is rendered
# into the tree and committed by the same path, and one `git log` answers
# both halves of "what changed".
#
# WHAT IS NOT IN HERE: a secret VALUE, ever. A record names its credential
# (`token_file`, `flag_file`) and the choke point resolves it at run time —
# the bytes live in the credentials dir and the vault, and nothing in this
# module reads them. The rendered record is also no wider than what
# ``get_spec`` already returns to anyone who can VIEW the app, while the tree
# is gated on ``can_manage``, so committing it discloses nothing new.


def render_config(slug: str, org: str = "default") -> bytes:
    """The app record as committable bytes. Deterministic: sorted keys and a
    stable shape, so an update that changes nothing produces no commit."""
    spec = org_apps.get_spec(slug, org)
    if spec is None:
        raise ValueError(f"no app {slug!r}")
    doc = {
        "_comment": "Neo renders this from the app record. Edit the record, "
                    "not this file. No secret value is ever stored here.",
        "slug": slug,
        "config": {k: v for k, v in sorted(spec.items()) if k != "slug"},
        "granted_permissions": sorted(org_apps.granted_permissions(slug)),
    }
    return (json.dumps(doc, indent=2, sort_keys=True, default=str) + "\n").encode()


def sync_config(slug: str, *, actor: str, reason: str | None = None,
                org: str = "default") -> dict:
    """Record the app's CURRENT configuration in its tree. Call after any
    mutation of the record.

    A no-op when the app has no tree yet, and deliberately so: creating a git
    repo as a side effect of editing a note on an api_key connection would
    sprout an empty repo per record. The tree is opt-in — someone commits
    source — and from then on config changes join that history. The first
    commit carries the manifest regardless, because ``_commit`` renders it.
    """
    actor = _authorize(slug, actor, steers=False)       # it records, and changes nothing
    if head_sha(slug) is None:
        return {"slug": slug, "committed": False, "reason": "no source tree"}
    message = (reason or "").strip() or "Update app configuration"
    return _commit(slug, {}, (), message=message, actor=actor)


# --- the slug moves, the tree moves with it ---------------------------------


def rename(old_slug: str, new_slug: str, *, actor: str) -> dict:
    """MOVE a tree from one slug to another. The only correct response to a
    slug change.

    There is no rename in ``org_apps`` today — ``update_app`` refuses a slug
    change because credentials are filed under it, and ``copy_app`` makes a
    genuinely different app. This exists so that if one ever lands it has a
    primitive to call, and nobody reaches for "copy the objects across",
    which would leave the old rows behind and give one app TWO trees whose
    histories diverge from the first commit after the split.

    THIS MOVES THE TREE ONLY — it is NOT an app rename, and calling it alone
    ships a half-rename that looks like it worked. A slug is also the key
    for, and each of these has to move in the same breath:
      * the credential files, filed under the ``<slug>_...`` name space in
        the credentials dir (``_delete_credential_files``) — the reason the
        slug was made immutable in the first place;
      * ``app_ui``'s files and their version history, keyed by slug;
      * the systemd unit ``neo-app-<slug>.service`` and the release dir
        ``<apps root>/<slug>/`` (``service_unit_name``);
      * the live host ``<slug-with-dashes>.<apps_base_domain>`` and its
        nginx region — a moved tree behind a stale host is still the old app;
      * the assigned port row, and the share / owner / permission rows.
    Whoever builds the real rename owns that list; this function owns one
    line of it.

    Rows move in ONE transaction and the directory follows; a target that
    already has a tree is refused rather than merged, because two histories
    do not have a correct union.
    """
    actor = (actor or "").strip().lower()
    if not _SLUG_RE.fullmatch(old_slug or "") or not _SLUG_RE.fullmatch(new_slug or ""):
        raise ValueError("slug must be lowercase [a-z0-9_]")
    if old_slug == new_slug:
        return {"from": old_slug, "to": new_slug, "moved": False,
                "reason": "same slug"}
    # Authorized against the NEW record: after a rename that is the app, and
    # it is the one whose owner must have said yes. The old slug no longer
    # resolves, so gating on it would make every rename unauthorizable.
    actor = _authorize(new_slug, actor)
    if org_apps.get_spec(old_slug) is not None:
        _authorize(old_slug, actor)     # still an app: its source is not a stranger's to take
    if head_sha(new_slug) is not None:
        raise ValueError(
            f"{new_slug} already has a source tree — refusing to merge two "
            "histories; export one with bundle() and remove it first")
    conn = _conn()
    try:
        moved = conn.execute(
            "UPDATE app_git_objects SET slug = ? WHERE slug = ?",
            (new_slug, old_slug)).rowcount
        conn.execute("UPDATE app_git_refs SET slug = ? WHERE slug = ?",
                     (new_slug, old_slug))
        conn.commit()
    finally:
        conn.close()
    # The DB is authoritative, so the directory is just a cache being kept
    # warm: if the move fails the next ensure_repo rebuilds it from the rows.
    src, dst = repo_path(old_slug), repo_path(new_slug)
    try:
        if src.is_dir() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
        else:
            shutil.rmtree(src, ignore_errors=True)
    except OSError:
        shutil.rmtree(src, ignore_errors=True)
    out = {"from": old_slug, "to": new_slug, "moved": True,
           "objects": int(moved or 0), "head": head_sha(new_slug)}
    if out["head"]:
        # The manifest names the slug, so it is wrong the instant the slug
        # moves. Committing the correction keeps the rename IN the history.
        try:
            _commit(new_slug, {}, (), actor=actor,
                    message=f"Renamed from {old_slug} to {new_slug}")
        except Exception:  # noqa: BLE001
            pass
    return out


def fork(src_slug: str, dst_slug: str, *, actor: str) -> dict:
    """Seed ``dst``'s tree with ``src``'s files as ONE first commit.

    For ``copy_app``, which makes a genuinely separate app — so this is a
    fresh history that starts where the original stood, NOT a shared one and
    NOT a move. Gated on ``can_manage`` of the SOURCE as well as the copy:
    ``copy_app`` itself only requires that the actor can VIEW the original,
    and a viewer who cannot manage it must not walk away with its source.
    """
    actor = (actor or "").strip().lower()
    if not org_apps.can_manage(src_slug, actor):
        raise PermissionError("owner_only")
    actor = _authorize(dst_slug, actor)
    head = head_sha(src_slug)
    if head is None:
        return {"from": src_slug, "to": dst_slug, "forked": False,
                "reason": "no source tree"}
    if head_sha(dst_slug) is not None:
        raise ValueError(f"{dst_slug} already has a source tree")
    files = {p: show_file(src_slug, p) for p in tracked_files(src_slug)
             if p != CONFIG_PATH}
    if not files:
        return {"from": src_slug, "to": dst_slug, "forked": False,
                "reason": "nothing to copy"}
    out = _commit(dst_slug, files, (), actor=actor,
                  message=f"Forked from {src_slug} at {head[:12]}")
    out.update({"from": src_slug, "to": dst_slug, "forked": True})
    return out


# --- reading it back --------------------------------------------------------


def head_sha(slug: str) -> str | None:
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT sha FROM app_git_refs WHERE slug = ? AND ref = ?",
            (slug, f"refs/heads/{DEFAULT_BRANCH}"),
        ).fetchone()
        return row["sha"] if row else None
    finally:
        conn.close()


def tracked_files(slug: str, *, rev: str = "HEAD") -> list[str]:
    """Every path in the tree at ``rev``, manifest included."""
    if head_sha(slug) is None:
        return []
    repo = ensure_repo(slug)
    raw = _git(repo, "ls-tree", "-r", "--name-only", "-z", rev)
    return sorted(p for p in raw.split("\0") if p)


def log(slug: str, *, limit: int = 50) -> list[dict]:
    """The app's changesets, newest first. Empty list when it has no tree."""
    if head_sha(slug) is None:
        return []
    repo = ensure_repo(slug)
    fmt = "%H%x1f%an%x1f%at%x1f%s"
    raw = _git(repo, "log", f"-{int(limit)}", f"--format={fmt}")
    out = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        sha, _, rest = line.partition("\x1f")
        who, _, rest = rest.partition("\x1f")
        when, _, subject = rest.partition("\x1f")
        out.append({"sha": sha, "actor": who, "at": int(when or 0),
                    "message": subject})
    return out


def show_file(slug: str, path: str, *, rev: str = "HEAD") -> bytes:
    repo = ensure_repo(slug)
    stored = _normalize(path)
    proc = subprocess.run(
        ["git", "-C", str(repo), "show", f"{rev}:{stored}"],
        capture_output=True, check=False, timeout=60,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
             "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"},
    )
    if proc.returncode != 0:
        raise FileNotFoundError(f"{stored} is not in {slug} at {rev}")
    return proc.stdout


def diff(slug: str, rev: str = "HEAD") -> str:
    """What one changeset changed. The thing app_ui_versions cannot answer."""
    repo = ensure_repo(slug)
    return _git(repo, "show", "--stat", "--patch", "--format=%H%n%an%n%s%n",
                rev, check=False)


def bundle(slug: str, dest: Path) -> Path:
    """Export the whole history as ONE file the owner can ``git clone``.

    This is the export path Avery asked for: no exporter to write, no format to
    invent, and what comes out is a real repository.
    """
    if head_sha(slug) is None:
        raise ValueError(f"{slug} has no source tree yet")
    repo = ensure_repo(slug)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "bundle", "create", str(dest), "--all")
    return dest


def remove(slug: str) -> int:
    """Drop an app's tree, on disk and in the DB. Called when the app dies."""
    conn = _conn()
    try:
        n = conn.execute(
            "DELETE FROM app_git_objects WHERE slug = ?", (slug,)
        ).rowcount
        conn.execute("DELETE FROM app_git_refs WHERE slug = ?", (slug,))
        conn.commit()
    finally:
        conn.close()
    try:
        shutil.rmtree(repo_path(slug), ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass
    return int(n or 0)


def stats(slug: str) -> dict:
    """Size of the stored history — what a backup actually carries."""
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(bytes), 0) AS b"
            " FROM app_git_objects WHERE slug = ?", (slug,)
        ).fetchone()
    finally:
        conn.close()
    return {"slug": slug, "objects": int(row["n"] or 0),
            "bytes": int(row["b"] or 0), "head": head_sha(slug)}
