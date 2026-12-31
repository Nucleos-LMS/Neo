"""App Store data model: releases, install pins, permission diff.

A release is the app as it was when it was published: its record, script and
page files, stored with a fingerprint (neo/domain/app_pins.py). The access it
lists is read from that record, never from the publisher's request, and a source
commit is noted only when it is a real one that holds the same files. An install
pins ONE release and runs exactly that; nothing moves it except an explicit
update or unpin by the installer. Growth in permissions or egress between the
pinned and the new release needs a fresh grant.

Visibility "public" stays refused in org_apps until lane I's RELEASE_GATE says
PASS; nothing here lists or installs across orgs.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time

from neo.domain import app_pins, org_apps

log = logging.getLogger(__name__)

_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
SCAN_STATES = ("pending", "pass", "fail")

# Plain-language sentence per egress change (permissions use org_apps.PERMISSIONS).
_EGRESS_ADDED = "It will now be able to contact {host}."
_EGRESS_FIRST = "Contact {host}."  # first install: reads under "this app can:"
_EGRESS_REMOVED = "It no longer contacts {host}."
_PERM_REMOVED = "It no longer asks for: {name}."


def parse_semver(v: str) -> tuple[int, int, int]:
    m = _SEMVER.match((v or "").strip())
    if not m:
        raise ValueError(f"version must be MAJOR.MINOR.PATCH, got {v!r}")
    return int(m[1]), int(m[2]), int(m[3])


def _ensure(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_releases ("
        " slug TEXT NOT NULL, version TEXT NOT NULL, commit_sha TEXT NOT NULL,"
        " permissions TEXT NOT NULL DEFAULT '[]', egress TEXT NOT NULL DEFAULT '[]',"
        " notes TEXT NOT NULL DEFAULT '', published_by TEXT NOT NULL,"
        " scan_state TEXT NOT NULL DEFAULT 'pending', scan_detail TEXT NOT NULL DEFAULT '{}',"
        " yanked_reason TEXT, created_at INTEGER NOT NULL,"
        " PRIMARY KEY (slug, version))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_store_installs ("
        " slug TEXT NOT NULL, installer TEXT NOT NULL, pinned_version TEXT NOT NULL,"
        " granted_permissions TEXT NOT NULL DEFAULT '[]',"
        " granted_egress TEXT NOT NULL DEFAULT '[]',"
        " installed_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,"
        " PRIMARY KEY (slug, installer))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_store_forks ("
        " slug TEXT PRIMARY KEY, source_slug TEXT NOT NULL,"
        " source_version TEXT, source_sha TEXT NOT NULL,"
        " forked_by TEXT NOT NULL, created_at INTEGER NOT NULL)")
    if "fingerprint" not in {r[1] for r in conn.execute("PRAGMA table_info(app_store_installs)")}:
        # NULL = pinned before releases kept their content: refused, not guessed.
        org_apps._add_column(conn, "ALTER TABLE app_store_installs ADD COLUMN fingerprint TEXT")
    app_pins.ensure(conn)


def _db() -> sqlite3.Connection:
    conn = org_apps._conn()
    _ensure(conn)
    return conn


def _row(r) -> dict:
    d = dict(r)
    d["permissions"] = json.loads(d["permissions"])
    d["egress"] = json.loads(d["egress"])
    d["scan_detail"] = json.loads(d["scan_detail"])
    d["yanked"] = d["yanked_reason"] is not None
    d["has_content"] = bool(d["has_content"])
    return d


def _norm(items) -> list[str]:
    return sorted({str(i).strip().lower() for i in (items or []) if str(i).strip()})


# --- permission diff --------------------------------------------------------

def permission_diff(old: dict | None, new: dict) -> dict:
    """Compare two releases' declared access. ``old`` None = first install.

    Returns {"added": [sentence], "removed": [sentence], "needs_grant": bool}.
    Unknown permissions are never hidden: they render as "Other access: x".
    needs_grant is True when ANYTHING was added (a removal alone never asks).
    """
    op = set((old or {}).get("permissions", []))
    oe = set((old or {}).get("egress", []))
    np_, ne = set(new.get("permissions", [])), set(new.get("egress", []))

    def sentence(p: str) -> str:
        return org_apps.PERMISSIONS.get(p) or f"Other access: {p}"

    added = [sentence(p) for p in sorted(np_ - op)]
    egress_line = _EGRESS_FIRST if old is None else _EGRESS_ADDED
    added += [egress_line.format(host=h) for h in sorted(ne - oe)]
    removed = [_PERM_REMOVED.format(name=p) for p in sorted(op - np_)]
    removed += [_EGRESS_REMOVED.format(host=h) for h in sorted(oe - ne)]
    return {"added": added, "removed": removed, "needs_grant": bool(added)}


# --- releases ---------------------------------------------------------------

_SHA = re.compile(r"^[0-9a-f]{40}\Z")
_RELEASES = ("SELECT r.*, EXISTS(SELECT 1 FROM app_release_content c WHERE c.slug = r.slug"
             " AND c.version = r.version) AS has_content FROM app_releases r WHERE r.slug = ?")
FORK_FIRST_VERSION = "0.1.0"


def _commit_holds(slug: str, sha: str, body: dict, blobs: dict[str, bytes]) -> bool:
    """Is ``sha`` a commit of this app's own history in which every page file
    is byte for byte the one being released? The tree may hold more, such as
    the sources a page was built from."""
    from neo.domain import app_git
    if app_git.head_sha(slug) is None:
        return False
    repo = app_git.ensure_repo(slug)
    try:
        app_git._git(repo, "merge-base", "--is-ancestor", sha, app_git.head_sha(slug))
        raw = app_git._git(repo, "ls-tree", "-r", "-z", sha)
    except RuntimeError:
        return False
    tree = {}
    for line in filter(None, raw.split("\0")):
        meta, _, path = line.partition("\t")
        tree[path] = meta.split()[2]
    for path, (sha256, _ctype, _size) in body["files"].items():
        data = blobs[sha256]
        if tree.get(path) != hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest():
            return False
    return True


def _commit_for(slug: str, asked: str, body: dict, blobs: dict[str, bytes]) -> str:
    """The commit to note on a release, or "" when none was asked for and the
    newest one is not what is being released."""
    if asked:
        if not _SHA.match(asked):
            raise ValueError("commit_sha must be a full 40-character git sha")
        if not _commit_holds(slug, asked, body, blobs):
            raise ValueError("that commit is not in this app's own history, or its files are not "
                             "the ones the app has now")
        return asked
    from neo.domain import app_git
    head = app_git.head_sha(slug)
    return head if head and body["files"] and _commit_holds(slug, head, body, blobs) else ""


def publish_release(slug: str, version: str, commit_sha: str = "", *, actor: str,
                    notes: str = "") -> dict:
    """Keep the app as it is now as ``version``. What it contains and what it
    may do are read from the app itself."""
    parse_semver(version)
    if not org_apps.can_manage(slug, actor):
        raise PermissionError("owner_only")
    org_apps.require_may_steer(slug, actor)
    if commit_sha and not _SHA.match(commit_sha):
        raise ValueError("commit_sha must be a full 40-character git sha")
    if fork_origin(slug) and not list_releases(slug) and version != FORK_FIRST_VERSION:
        raise ValueError(f"a fork's first release is {FORK_FIRST_VERSION}")
    seen, blobs = app_pins.read_now(slug)
    commit_sha = _commit_for(slug, commit_sha, seen, blobs)
    app_pins.tables().close()
    conn = _db()
    try:
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        body, blobs = app_pins.snapshot(conn, slug)
        if body != seen:
            raise ValueError("the app was changed while it was being published; try again")
        if org_apps.unapproved(slug, conn):
            raise org_apps.Unapproved(slug)
        prev = [r["version"] for r in conn.execute(
            "SELECT version FROM app_releases WHERE slug=?", (slug,))]
        if prev and parse_semver(version) <= max(parse_semver(v) for v in prev):
            raise ValueError("version must be higher than every existing release")
        access = app_pins.access_of(body["spec"])
        if org_apps._cannot_be_shown([access, notes]):
            raise ValueError("the release holds a number or a letter that cannot be shown")
        conn.execute(
            "INSERT INTO app_releases (slug, version, commit_sha, permissions, egress,"
            " notes, published_by, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (slug, version, commit_sha, json.dumps(_norm(access["permissions"])),
             json.dumps(_norm(access["egress"])), notes, actor.lower(), int(time.time())))
        app_pins.store(conn, slug, version, body, blobs)
        conn.commit()
    finally:
        conn.close()
    return get_release(slug, version)


def get_release(slug: str, version: str) -> dict | None:
    conn = _db()
    try:
        r = conn.execute(_RELEASES + " AND r.version = ?",
                         (slug, version)).fetchone()
        return _row(r) if r else None
    finally:
        conn.close()


def list_releases(slug: str) -> list[dict]:
    conn = _db()
    try:
        rows = [_row(r) for r in conn.execute(
            _RELEASES, (slug,))]
    finally:
        conn.close()
    return sorted(rows, key=lambda r: parse_semver(r["version"]), reverse=True)


def record_scan(slug: str, version: str, state: str, detail: dict | None = None) -> None:
    if state not in SCAN_STATES:
        raise ValueError(f"scan state must be one of {SCAN_STATES}")
    conn = _db()
    try:
        n = conn.execute("UPDATE app_releases SET scan_state=?, scan_detail=? "
                         "WHERE slug=? AND version=?",
                         (state, json.dumps(detail or {}), slug, version)).rowcount
        conn.commit()
    finally:
        conn.close()
    if not n:
        raise KeyError(f"{slug}@{version}")


def yank(slug: str, version: str, *, actor: str, reason: str) -> None:
    """Withdraw a release: no new installs or updates. Existing pins keep running
    until their installer moves (the UI shows them a warning)."""
    if not org_apps.can_manage(slug, actor):
        raise PermissionError("owner_only")
    org_apps.require_may_steer(slug, actor)
    if not reason.strip():
        raise ValueError("a yank needs a reason")
    conn = _db()
    try:
        conn.execute("UPDATE app_releases SET yanked_reason=? WHERE slug=? AND version=?",
                     (reason.strip(), slug, version))
        conn.commit()
    finally:
        conn.close()


def installable(rel: dict | None) -> bool:
    return (bool(rel) and rel["scan_state"] == "pass" and not rel["yanked"]
            and rel["has_content"])


def latest_installable(slug: str) -> dict | None:
    return next((r for r in list_releases(slug) if installable(r)), None)


# --- installs ---------------------------------------------------------------

def get_install(slug: str, installer: str) -> dict | None:
    conn = _db()
    try:
        r = next(iter(app_pins.pins_of(conn, slug, installer)), None)
    finally:
        conn.close()
    if not r:
        return None
    d = dict(r)
    d["granted_permissions"] = json.loads(d["granted_permissions"])
    d["granted_egress"] = json.loads(d["granted_egress"])
    return d


def _content_of(rel: dict) -> str:
    """The fingerprint a pin on ``rel`` keeps. The content must still be the
    published one and need exactly the access the person was shown."""
    body = app_pins.content(rel["slug"], rel["version"])
    if (not body or body["fingerprint"] != body["stored_as"]
            or body["stamp"] != list(org_apps.record_stamp(rel["slug"]) or ())
            or {k: _norm(v) for k, v in app_pins.access_of(body["spec"]).items()}
            != {k: rel[k] for k in ("permissions", "egress")}):
        raise ValueError(f"version {rel['version']} is not what was published, so it can't be used")
    return body["fingerprint"]


def _write_install(slug, installer, rel, *, new: bool) -> None:
    now, fp = int(time.time()), _content_of(rel)
    conn = _db()
    try:
        if new:
            conn.execute(
                "INSERT INTO app_store_installs (slug, installer, pinned_version,"
                " granted_permissions, granted_egress, installed_at, updated_at, fingerprint)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (slug, installer.lower(), rel["version"], json.dumps(rel["permissions"]),
                 json.dumps(rel["egress"]), now, now, fp))
        else:
            conn.execute(
                "UPDATE app_store_installs SET pinned_version=?, granted_permissions=?,"
                " granted_egress=?, updated_at=?, fingerprint=? WHERE slug=? AND installer=?",
                (rel["version"], json.dumps(rel["permissions"]), json.dumps(rel["egress"]),
                 now, fp, slug, installer.lower()))
        conn.commit()
    finally:
        conn.close()


def install(slug: str, installer: str, version: str | None = None, *,
            accept_permissions: bool) -> dict:
    """Install pins one release. The installer must have seen and accepted the
    permission list (accept_permissions) when there is anything to accept."""
    rel = get_release(slug, version) if version else latest_installable(slug)
    if not installable(rel):
        raise ValueError("no installable release (needs a passing scan, not yanked, and its "
                         "content stored; publish a new version if it is an old one)")
    if get_install(slug, installer):
        raise ValueError("already installed; use update_install")
    diff = permission_diff(None, rel)
    if diff["needs_grant"] and not accept_permissions:
        raise PermissionError("permissions_not_accepted")
    _write_install(slug, installer, rel, new=True)
    return get_install(slug, installer)


def available_update(slug: str, installer: str) -> dict | None:
    """Opt-in: reports a newer installable release and what it would change.
    Never applies anything."""
    inst = get_install(slug, installer)
    cur = get_release(slug, inst["pinned_version"]) if inst else None
    if not inst or not cur:
        return None
    new = latest_installable(slug)
    if not new or parse_semver(new["version"]) <= parse_semver(cur["version"]):
        return None
    # Compare against what was GRANTED, not what the old release declared.
    granted = {"permissions": inst["granted_permissions"], "egress": inst["granted_egress"]}
    return {"release": new, "diff": permission_diff(granted, new)}


def update_install(slug: str, installer: str, *, accept_permissions: bool = False) -> dict:
    up = available_update(slug, installer)
    if not up:
        raise ValueError("no update available")
    if up["diff"]["needs_grant"] and not accept_permissions:
        raise PermissionError("regrant_required")
    _write_install(slug, get_install(slug, installer)["installer"], up["release"], new=False)
    return get_install(slug, installer)


def unpin(slug: str, installer: str) -> None:
    """The person drops their pin and gets the app as it is now. The app
    itself, its data and what its owner allowed stay as they are."""
    conn = _db()
    try:
        mine = app_pins.pins_of(conn, slug, installer)
        if not mine:
            raise ValueError("this app is not pinned")
        conn.executemany("DELETE FROM app_store_installs WHERE slug=? AND installer=?",
                         [(slug, r["installer"]) for r in mine])
        conn.commit()
    finally:
        conn.close()


# --- fork provenance --------------------------------------------------------

def _release_at_sha(slug: str, sha: str) -> str | None:
    """Newest non-yanked release of ``slug`` cut at exactly ``sha``."""
    return next((r["version"] for r in list_releases(slug)
                 if r["commit_sha"] == sha and not r["yanked"]), None)


def record_fork(dst_slug: str, src_slug: str, source_sha: str, *, actor: str) -> dict:
    """Remember where a fork came from. Written once; a slug forks at most once.
    Grants are NEVER copied: installs are keyed by slug, so the fork has none."""
    if not _SHA.match(source_sha or ""):
        raise ValueError("source_sha must be a full 40-character git sha")
    conn = _db()
    try:
        conn.execute(
            "INSERT INTO app_store_forks (slug, source_slug, source_version, source_sha,"
            " forked_by, created_at) VALUES (?,?,?,?,?,?)",
            (dst_slug, src_slug, _release_at_sha(src_slug, source_sha), source_sha,
             actor.lower(), int(time.time())))
        conn.commit()
    except sqlite3.IntegrityError:
        raise ValueError(f"{dst_slug} already records a fork origin") from None
    finally:
        conn.close()
    return fork_origin(dst_slug)


def fork_app(src_slug: str, dst_slug: str, *, actor: str) -> dict:
    """app_git.fork (which gates on can_manage of BOTH sides) plus the provenance row."""
    from neo.domain import app_git
    out = app_git.fork(src_slug, dst_slug, actor=actor)
    if not out.get("forked"):
        return out
    src_sha = app_git.log(src_slug, limit=1)[0]["sha"]
    out["origin"] = record_fork(dst_slug, src_slug, src_sha, actor=actor)
    return out


def fork_origin(slug: str) -> dict | None:
    conn = _db()
    try:
        r = conn.execute("SELECT * FROM app_store_forks WHERE slug=?", (slug,)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def provenance_label(slug: str) -> str | None:
    """'Forked from X 1.2.0' (or the short sha when the source had no release there)."""
    o = fork_origin(slug)
    if not o:
        return None
    at = o["source_version"] or o["source_sha"][:12]
    return f"Forked from {o['source_slug']} {at}"


# --- scan runner ------------------------------------------------------------

def previous_release(slug: str, version: str) -> dict | None:
    v = parse_semver(version)
    return next((r for r in list_releases(slug) if parse_semver(r["version"]) < v), None)


def scan_release(slug: str, version: str, checks: dict) -> dict:
    """Run every check and record ONE verdict. ``checks`` maps a name to
    fn(release) -> (ok: bool, detail). Any failing or raising check fails the
    release; a check that raises is a FAIL, never a skip. A release that grows
    access over the previous one passes only as review_required (scan_state
    stays pending until a super admin approves via approve_review)."""
    rel = get_release(slug, version)
    if not rel:
        raise KeyError(f"{slug}@{version}")
    if not checks:
        raise ValueError("a scan needs at least one check")
    results, ok_all = {}, True
    for name, fn in checks.items():
        try:
            ok, detail = fn(rel)
        except Exception as e:  # noqa: BLE001 - a crashing scanner is a failure
            ok, detail = False, f"check raised {type(e).__name__}: {e}"
        results[name] = {"ok": bool(ok), "detail": detail}
        ok_all = ok_all and bool(ok)
    diff = permission_diff(previous_release(slug, version), rel)
    review = ok_all and diff["needs_grant"]
    state = "fail" if not ok_all else ("pending" if review else "pass")
    detail = {"checks": results, "diff": diff, "review_required": review}
    record_scan(slug, version, state, detail)
    return {"state": state, **detail}


def approve_review(slug: str, version: str, *, reviewer: str) -> None:
    """The human review tap for a release that grew access. The role is read
    from the users table, never taken from the caller."""
    if not org_apps._is_super(reviewer):
        raise PermissionError("super_admin_only")
    rel = get_release(slug, version)
    if not rel or not rel["scan_detail"].get("review_required"):
        raise ValueError("nothing to review")
    if rel["scan_state"] != "pending":
        raise ValueError(f"scan state is {rel['scan_state']}")
    detail = dict(rel["scan_detail"], reviewed_by=reviewer.lower(), reviewed_at=int(time.time()))
    record_scan(slug, version, "pass", detail)


# --- real scan checks -------------------------------------------------------

def _tree_sources(slug: str, sha: str) -> dict[str, str]:
    """Every .py file in the app's git tree at ``sha`` (empty without one)."""
    from neo.domain import app_git
    if not sha or app_git.head_sha(slug) is None:
        return {}
    out = {}
    for path in app_git.tracked_files(slug, rev=sha):
        if path.endswith(".py"):
            out[path] = app_git.show_file(slug, path, rev=sha).decode("utf-8", "replace")
    return out


def _release_script(rel: dict) -> dict | None:
    """The script IN the release. No content at all fails the scan."""
    body = app_pins.content(rel["slug"], rel["version"])
    if not body or body["fingerprint"] != body["stored_as"]:
        raise ValueError("the content of this release is missing or was changed")
    if body["script"] is None:
        return None
    return {"source": body["script"], "version": body["script_version"],
            "sha256": hashlib.sha256(body["script"].encode()).hexdigest()}


def _release_files(rel: dict) -> dict[str, str]:
    """Every .py among the release's own files (a service's code)."""
    body = app_pins.content(rel["slug"], rel["version"])
    if not body:
        return {}
    conn = org_apps._conn()
    try:
        pin = app_pins.Pin(rel["slug"], rel["version"], {}, None, body["files"], "")
        return {p: pin.read(p, conn)["content"].decode("utf-8", "replace")
                for p in sorted(body["files"]) if p.endswith(".py")}
    finally:
        conn.close()


_RUN_RULE = "the script must define `def run(app):`"


def lint_check(rel: dict, *, tree_sources=_tree_sources, stored_script=None):
    """Scan check: the SAME static lint app_run --set-script applies, run over
    the release. Two inputs:

    1. the script kept IN the release (what a pinned person runs) - the full
       lint, and its version + sha256 go in the detail so the scan says
       exactly which script it passed;
    2. every .py among the release's own files, and in the git tree at its
       commit when it names one - the same import and call refusals; only the
       `def run` rule is waived, since a helper module need not be an entry
       point.

    Anything the lint refuses fails the check. A reader that raises fails the
    whole scan (scan_release treats a raising check as FAIL, never a skip).
    """
    errs: list[str] = []
    linted: list[str] = []
    from neo.domain import app_automations
    script = stored_script(rel["slug"]) if stored_script else _release_script(rel)
    if script:
        linted.append(f"script v{script['version']} sha256 {script['sha256'][:12]}")
        errs += [f"script: {e}" for e in app_automations.lint_source(script["source"])]
    sources = [*_release_files(rel).items(),
               *tree_sources(rel["slug"], rel["commit_sha"]).items()]
    for path, src in sorted(set(sources)):
        linted.append(path)
        errs += [f"{path}: {e}" for e in app_automations.lint_source(src)
                 if not e.startswith(_RUN_RULE)]
    if errs:
        return False, "; ".join(errs)
    if not linted:
        return True, "no code to lint (declarative app)"
    return True, "clean: " + ", ".join(linted)


def default_checks() -> dict:
    """The checks every release scan runs. The adversarial run slots in
    here when it lands; until then lint is the floor, never zero checks."""
    return {"script_lint": lint_check}


# --- catalog (what the App Store screen browses) ----------------------------

def _pin_problem(slug: str, viewer: str) -> str | None:
    """Why the version ``viewer`` is pinned to does not run, or None."""
    try:
        app_pins.resolve(slug, viewer)
    except app_pins.PinBroken as e:
        return str(e)
    return None


def catalog(viewer: str, *, specs=None) -> list[dict]:
    """Apps ``viewer`` can already see (org_apps visibility; never across
    orgs, never "public") that have an installable release, with the plain-
    language access list an install would grant and the viewer's pin."""
    viewer = (viewer or "").strip().lower()
    if not viewer:
        return []
    if specs is None:
        specs = org_apps.list_specs(viewer=viewer)
    out = []
    for spec in specs:
        slug = spec.get("slug")
        if not slug:
            continue
        try:
            rel = latest_installable(slug)
            inst = get_install(slug, viewer)
            if not rel and not inst:
                continue
            # A pinned person always finds the app here, also when nothing newer can
            # be installed: this page is where they update or drop the pin.
            rel = rel or {"version": inst["pinned_version"], "notes": "", "permissions": [], "egress": []}
            out.append({
                "slug": slug,
                "name": spec.get("display_name") or slug,
                "category": spec.get("category") or "",
                "icon": spec.get("icon") or "",
                "description": spec.get("description") or "",
                "publisher": spec.get("_owner") or "",
                "provenance": provenance_label(slug),
                "latest": {"version": rel["version"], "notes": rel["notes"]},
                "access": permission_diff(None, rel)["added"],
                "installed": inst["pinned_version"] if inst else None,
                "update": available_update(slug, viewer) if inst else None,
                "problem": _pin_problem(slug, viewer) if inst else None,
            })
        except Exception:  # noqa: BLE001 (one damaged release must not empty the store)
            log.warning("app_store: %s cannot be listed", slug, exc_info=True)
    return sorted(out, key=lambda a: a["name"].lower())
