"""Publisher role: cut and promote Neo releases from the app (/api/neo/releases).

    GET  /api/neo/releases                      channels, artifacts, recent jobs, gates
    POST /api/neo/releases/cut-beta  {sha}       build that commit, sign, publish to beta
    POST /api/neo/releases/publish-stable {version}  point stable at a version beta already had
    POST /api/neo/releases/sync-desktop          this server's own desktop download -> stable's

Super admin only, and REFUSED (409) unless BOTH gates hold:
  * org setting ``publisher_enabled`` is on, and
  * the vault holds the signing key (a note entry, label from
    NEO_SIGNING_KEY_LABEL, default ``neo-publisher-signing-key``).
The GET still answers for a super admin with the gates off, so the UI can say
WHY the buttons are disabled.

Signing key (neo/release/keystore.py) -- super admin AND publisher_enabled,
404 otherwise (a non-publisher has no signing key to talk about):

    GET  /api/neo/releases/key                  public keys, fingerprints, rotation state, audit
    POST /api/neo/releases/key/generate         first ed25519 key, made in-process, into the vault
    GET  /api/neo/releases/key/public?which=    the PEM public key as a download
    POST /api/neo/releases/key/backup {passphrase, which?, confirm_again?}
                                                scrypt + AES-GCM encrypted PEM, served once
    POST /api/neo/releases/key/rotate/start     a NEXT key; pointers announce both
    POST /api/neo/releases/key/rotate/finish    NEXT becomes active, old private key deleted
    POST /api/neo/releases/key/rotate/cancel    drop the NEXT key

No response ever carries the private key except the passphrase-encrypted
backup, which is sent with Cache-Control: no-store and audited.

Nothing builds in the request: neo.release.job launches tools/neo_release.py
through tools/detach.py, so a 30-second build survives the request and a
service restart. The job file is the only status channel.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
import logging
import re
import subprocess

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from neo.release import job as release_job
from neo.release import keystore
from neo.core.config import env_get

router = APIRouter(prefix="/api/neo/releases")
log = logging.getLogger("neo.web.neo_releases")

VERSION_RE = re.compile(r"^\d{4}\.\d{2}\.\d{2}\.\d+(?:\+local\.\d+)?$")


def _require_super(request: Request):
    """Same super-admin gate as the org routes (DB role is authoritative)."""
    from .org import _require_super as org_require_super
    return org_require_super(request)


def _gates() -> dict:
    enabled = release_job.publisher_enabled()
    key = release_job.signing_key_entry()
    return {"publisher_enabled": enabled, "signing_key_present": key is not None,
            "signing_key_label": release_job.key_label(),
            "ready": bool(enabled and key is not None)}


def _channel(ch: str) -> dict | None:
    p = release_job.feed_dir() / "v1" / "channels" / f"{ch}.json"
    try:
        d = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    out = {k: d.get(k) for k in ("version", "sha256", "published_at", "url",
                                 "min_upgrade_from", "publisher_key")}
    sha, src = _resolve_source_sha(d)
    man = d.get("manifest") if isinstance(d.get("manifest"), dict) else {}
    return out | {"source_sha": sha, "source_sha_from": src, "release_name": man.get("release_name")}


def _manifest_sha(version: str) -> str | None:
    """source_sha from the build manifest for ``version`` on disk."""
    for d in (release_job.out_dir(), release_job.feed_dir() / "artifacts"):
        try:
            m = json.loads((d / f"neo-{version}.manifest.json").read_text())
        except (OSError, ValueError):
            continue
        if isinstance(m, dict) and m.get("source_sha"):
            return str(m["source_sha"])
    return None


def _job_sha(version: str) -> str | None:
    """The commit a successful cut-beta job built into ``version``."""
    for j in release_job.list_jobs(200):
        if j.get("action") != "cut-beta" or j.get("state") != "done":
            continue
        r = j.get("result") if isinstance(j.get("result"), dict) else {}
        if (r.get("version") or j.get("version")) == version:
            return str(r.get("source_sha") or j.get("sha") or "") or None
    return None


def _resolve_source_sha(pointer: dict) -> tuple[str | None, str | None]:
    """Every channel resolves its commit (the stable row showed
    "—"). The pointer's embedded manifest first; else the build manifest on
    disk for that version; else the cut-beta job that built it."""
    sha = (pointer.get("manifest") or {}).get("source_sha")
    if sha:
        return str(sha), "pointer"
    v = pointer.get("version")
    if not v:
        return None, None
    sha = _manifest_sha(str(v))
    if sha:
        return sha, "manifest"
    sha = _job_sha(str(v))
    return (sha, "job") if sha else (None, None)


def _history(ch: str, limit: int = 20) -> list[dict]:
    p = release_job.feed_dir() / "v1" / "channels" / f"{ch}.history.jsonl"
    try:
        lines = p.read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return list(reversed(out))


def _artifacts() -> list[dict]:
    seen: dict[str, dict] = {}
    for d in (release_job.out_dir(), release_job.feed_dir() / "artifacts"):
        if not d.is_dir():
            continue
        for p in d.glob("neo-*.manifest.json"):
            v = p.name[len("neo-"):-len(".manifest.json")]
            try:
                m = json.loads(p.read_text())
            except (OSError, ValueError):
                m = {}
            seen.setdefault(v, {"version": v, "release_name": m.get("release_name"),
                                "source_sha": m.get("source_sha"),
                                "built_at": m.get("built_at"),
                                "leakcheck": (m.get("leakcheck") or {}).get("blocking")})
    return sorted(seen.values(), key=lambda a: a["version"], reverse=True)[:50]


def _refuse_unless_ready():
    g = _gates()
    if not g["publisher_enabled"]:
        return JSONResponse({"error": "publisher_disabled",
                             "detail": "Turn on publisher_enabled for this org first."},
                            status_code=409)
    if not g["signing_key_present"]:
        return JSONResponse({"error": "no_signing_key",
                             "detail": "Generate the publisher signing key in "
                                       "Settings > Releases > Signing key."},
                            status_code=409)
    return None


_REPORT_RE = re.compile(r"Report: (\S+\.leakcheck\.md)")
_FILE_HDR_RE = re.compile(r"^### `([^`]+)` — (\d+)")


def _iso(ts) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


_LEAK_COUNTS_RE = re.compile(r"LEAK GATE: (\d+) blocking hit\(s\) in (\d+) file\(s\)")


def _error_summary(j: dict, err: str) -> str | None:
    """One short line for the timeline row; the full text sits behind Details."""
    if j.get("state") not in ("failed", "refused"):
        return None
    if j.get("stuck") == "did_not_start":
        return "Did not start"
    if j.get("stuck") == "stopped":
        return "Stopped without finishing"
    m = _LEAK_COUNTS_RE.search(err)
    if m:
        n, f = int(m.group(1)), int(m.group(2))
        return (f"Leak gate: {n} blocking hit{'s' if n != 1 else ''} in "
                f"{f} file{'s' if f != 1 else ''}")
    line = (err.split("\n")[0] or "No reason recorded").strip()
    return line if len(line) <= 120 else line[:117] + "..."


def _explain_job(job: dict) -> dict:
    """A job as the page should SAY it (a refused build sat in a
    grey line at the bottom of the page and looked like "no new release").
    Adds ``summary`` (one plain sentence) and, for a leak-gate refusal,
    ``blocked_files`` [{file, hits}] read from the build's own report. Server
    paths are stripped from what the browser sees.

    Also (same day, "there's no time stamps"): created_at / started_at /
    finished_at as ISO UTC (derived from the id stamp or file mtime for old
    jobs), duration_s, error_summary, report (file name only), and whatever
    release_job.annotate set: current, superseded, superseded_by."""
    j = dict(job)
    mtime = j.pop("_mtime", None)
    err = str(j.get("error") or "")
    m = _REPORT_RE.search(err)
    what = {"publish-stable": "Publish", "sync-desktop": "Desktop app update"}.get(
        str(j.get("action")), "Build")
    if j.get("state") in ("failed", "refused"):
        if err.startswith("LEAK GATE") and m:
            files = []
            try:
                for line in Path(m.group(1)).read_text().splitlines():
                    fm = _FILE_HDR_RE.match(line)
                    if fm:
                        files.append({"file": fm.group(1), "hits": int(fm.group(2))})
            except OSError:
                pass
            n = sum(f["hits"] for f in files)
            j["blocked_files"] = files[:40]
            j["summary"] = (f"Build refused: the leak gate found {n or 'some'} piece(s) of "
                            f"this organisation's data in {len(files) or 'some'} shipped "
                            "file(s). Nothing was published. Move that data out of the "
                            "code (into an app, skill or setting), then cut again.")
        elif isinstance(j.get("desktop"), dict) and j["desktop"].get("waiting"):
            two = j["desktop"].get("waiting_own")
            j["summary"] = ("Nothing was released: the desktop app is built and waiting for its "
                            "signature. Sign it"
                            + (" and this server's own copy" if two else "")
                            + ", then cut again.")
        else:
            j["summary"] = (f"{what} refused before it started: " if j["state"] == "refused"
                            else f"{what} failed: ") + (err.split("\n")[0][:300] or "no reason recorded")
        j["error_summary"] = _error_summary(j, err)
        if m:
            j["report"] = Path(m.group(1)).name
    created = release_job.created_at(job)
    started = j.get("started_at")
    finished = j.get("finished_at")
    if not finished and j.get("state") in ("done", "failed", "refused") and not j.get("stuck"):
        finished = mtime
    j["duration_s"] = (int(finished) - int(started or created)
                       if finished and (started or created) else None)
    j["created_at"] = _iso(created)
    j["started_at"] = _iso(started)
    j["finished_at"] = _iso(finished)
    j.pop("queued_at", None)
    sb = j.get("superseded_by")
    if isinstance(sb, dict):
        j["superseded_by"] = {**sb, "finished_at": _iso(sb.get("finished_at"))}
    if err:
        j["error"] = re.sub(r"(?<![\w.-])/(?:[\w.@-]+/)+([\w.@-]+)", r"\1", err)[:900]
    if isinstance(j.get("result"), dict) and "error" in j["result"]:
        j["result"] = {k: v for k, v in j["result"].items() if k != "error"}
    dl = j.get("desktop_local")
    if isinstance(dl, dict):
        dl = dict(dl)
        if dl.get("error"):
            dl["error"] = _strip_paths(str(dl["error"]))
        j["desktop_local"] = dl
        j["desktop_summary"] = _desktop_summary(dl)
    return j


def _strip_paths(text: str) -> str:
    return re.sub(r"(?<![\w.-])/(?:[\w.@-]+/)+([\w.@-]+)", r"\1", text)[:500]


def _desktop_summary(dl: dict) -> str:
    """One sentence about this server's own desktop download after a job."""
    st = dl.get("state")
    if st == "updated":
        return f"Desktop app on this server updated {dl.get('from') or 'none'} -> {dl.get('to')}."
    if st == "queued":
        return "Desktop app update for this server queued."
    if st == "already_running":
        return "A desktop app update for this server was already running."
    if st == "skipped":
        why = {"not_newer": "it already serves this version or newer",
               "no_stable_release": "nothing is on stable",
               "stable_has_no_desktop": "the stable release carries no desktop app",
               }.get(str(dl.get("reason")), str(dl.get("reason") or ""))
        return f"Desktop app on this server not changed: {why}."
    if st == "waiting":
        return (f"Desktop app {dl.get('to') or ''} is built and waiting for its signature; "
                "devices stay on the current version until then.")
    if st == "failed":
        return ("Desktop app on this server was NOT updated: "
                + (str(dl.get("error") or "no reason recorded").split("\n")[0][:300]))
    return ""


# ------------------------------------------------- what is live, what is new
# The page must list the latest builds and offer the live commit, so nobody has
# to type a sha by hand.

_SEP = "\x1f"
_CATCHUP_RE = re.compile(r"^Merge (?:local |origin/|branch '|remote-tracking )")
_MERGE_BRANCH_RE = re.compile(r"^Merge (\S+) \(([0-9a-f]{7,40})\)")
CHANGES_LIMIT = 20
_changes_cache: dict = {}


def _git_out(*args: str, timeout: int = 15) -> str | None:
    try:
        r = subprocess.run(["git", "-C", str(release_job.REPO), *args],
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _promote_log() -> Path:
    import os
    from neo.core import paths as _paths
    v = env_get("NEO_PROMOTE_LOG", "").strip()
    return Path(v) if v else _paths.web_data_dir() / "promotions.jsonl"


def _approvers(tail_bytes: int = 2_000_000) -> dict[str, str]:
    """branch -> approver of its newest 'approved' row in the promotions ledger."""
    out: dict[str, str] = {}
    try:
        with open(_promote_log(), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail_bytes))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        if '"approved"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("event") == "approved" and e.get("branch") and e.get("approver"):
            out[str(e["branch"])] = str(e["approver"])
    return out


def _live() -> dict | None:
    """The commit THIS Neo is running (the deploy checkout's HEAD)."""
    raw = _git_out("log", "-1", f"--format=%H{_SEP}%s{_SEP}%ct", "HEAD")
    if not raw or _SEP not in raw:
        return None
    sha, subject, ct = raw.strip().split(_SEP, 2)
    branch = (_git_out("rev-parse", "--abbrev-ref", "HEAD") or "").strip() or None
    return {"sha": sha, "subject": subject, "committed_at": _iso(ct),
            "branch": None if branch == "HEAD" else branch}


def _change_title(sha: str, subject: str, parents: list[str]) -> tuple[str, str | None, int]:
    """(title, branch, commits). A promotion merge reads as its branch's FIRST
    own commit subject (the feature; later ones are usually follow-up fixes),
    not "Merge selfmod/... into the batch candidate"."""
    m = _MERGE_BRANCH_RE.match(subject)
    branch = m.group(1) if m else None
    if len(parents) > 1:
        t = _git_out("log", "--no-merges", "--reverse", "--format=%s",
                     f"{parents[0]}..{parents[1]}")
        subs = [x for x in (t or "").splitlines() if x.strip()]
        if subs:
            return subs[0].strip(), branch, len(subs)
    return subject, branch, 1


def _changes_since(base: str | None, head: str) -> dict:
    """Changes on the deploy branch since ``base`` (the beta's commit):
    first-parent history, catch-up merges dropped, newest first."""
    if not base:
        return {"base": None, "count": None, "items": [], "truncated": False}
    key = (base, head)
    if key in _changes_cache:
        return _changes_cache[key]
    raw = _git_out("log", "--first-parent", f"--format=%H{_SEP}%P{_SEP}%s{_SEP}%ct",
                   f"{base}..{head}")
    if raw is None:  # base unknown to this repo (or not an ancestor at all)
        return {"base": base, "count": None, "items": [], "truncated": False,
                "unknown_base": True}
    approvers = _approvers()
    items = []
    for line in raw.splitlines():
        parts = line.split(_SEP, 3)
        if len(parts) != 4:
            continue
        sha, parents, subject, ct = parts
        if _CATCHUP_RE.match(subject):
            continue
        items.append((sha, parents.split(), subject, ct))
    out = []
    for sha, parents, subject, ct in items[:CHANGES_LIMIT]:
        title, branch, n = _change_title(sha, subject, parents)
        out.append({"sha": sha, "title": title, "branch": branch, "at": _iso(ct),
                    "merge": len(parents) > 1, "commits": n,
                    "approver": approvers.get(branch) if branch else None})
    res = {"base": base, "count": len(items), "items": out,
           "truncated": len(items) > CHANGES_LIMIT}
    if len(_changes_cache) > 64:
        _changes_cache.clear()
    _changes_cache[key] = res
    return res


_GH_RE = re.compile(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


def _commit_url_base() -> str | None:
    """https://github.com/<owner>/<repo>/commit/ for the deploy repo's origin,
    rebuilt from owner/repo only so no credential in the remote URL ever
    reaches the browser. None for a non-GitHub origin."""
    m = _GH_RE.search((_git_out("remote", "get-url", "origin") or "").strip())
    return f"https://github.com/{m.group(1)}/{m.group(2)}/commit/" if m else None


def _same_sha(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    n = min(len(a), len(b))
    return n >= 7 and a[:n].lower() == b[:n].lower()


def _release_state(channels: dict) -> dict:
    """live commit + which channels already carry it + what beta is missing."""
    live = _live()
    beta = (channels.get("beta") or {}).get("source_sha")
    if live:
        live["in_channels"] = [c for c, v in channels.items()
                               if v and _same_sha(v.get("source_sha"), live["sha"])]
        live["in_artifacts"] = [a["version"] for a in _artifacts()
                                if _same_sha(a.get("source_sha"), live["sha"])]
    since = (_changes_since(beta, live["sha"]) if live and not _same_sha(beta, live["sha"])
             else {"base": beta, "count": 0, "items": [], "truncated": False})
    return {"live": live, "since_beta": since, "commit_url_base": _commit_url_base(),
            "beta_up_to_date": bool(live and _same_sha(beta, live["sha"]))}


def _safe_release_state(channels: dict) -> dict:
    try:
        return _release_state(channels)
    except Exception:  # noqa: BLE001 — a git hiccup never 500s the pane
        log.warning("neo releases: live/changes read failed", exc_info=True)
        return {"live": None, "since_beta": None, "beta_up_to_date": False,
                "commit_url_base": None}


def _via(user: dict) -> str:
    """Who really started a job: a Neo thread over loopback (X-Neo-Turn-Token,
    turn_auth marks the session user) or a person in the browser."""
    from neo.web.turn_auth import INJECTED_MARK
    n = (user or {}).get(INJECTED_MARK)
    return f"neo task {n}" if n is not None else "browser"


@router.get("")
def list_releases(request: Request):
    _, err = _require_super(request)
    if err:
        return err
    channels = {c: _channel(c) for c in ("beta", "stable")}
    return {"gates": _gates(),
            "channels": channels,
            **_safe_release_state(channels),
            "history": {c: _history(c) for c in ("beta", "stable")},
            "artifacts": _artifacts(),
            "bootstrap": _bootstrap(),
            "desktop": _desktop_status(),
            "jobs": [_explain_job(j) for j in release_job.annotate(release_job.list_jobs(50))]}


def _desktop_status() -> dict:
    """The desktop app THIS server hands its devices vs the one stable ships,
    and the newest sync-desktop job (neo.release.desktop_local)."""
    from neo.release import desktop_local
    try:
        st = desktop_local.status()
    except Exception:  # noqa: BLE001 — a status read never 500s the pane
        log.warning("neo releases: desktop status read failed", exc_info=True)
        st = {"served": None, "stable": None, "stable_release": None,
              "differs": False, "update_available": False}
    last = next((j for j in release_job.annotate(release_job.list_jobs(50))
                 if j.get("action") == "sync-desktop"), None)
    st["last_sync"] = _explain_job(last) if last else None
    return st


def _bootstrap() -> dict:
    """The one-line installer as emitted: its sha256 and the key fingerprint
    embedded in it, so an admin can read them to whoever runs the install."""
    from neo.release import bootstrap

    try:
        st = bootstrap.status(release_job.feed_dir())
    except Exception:  # noqa: BLE001 — a status read never 500s the pane
        st = {"present": False}
    from neo.web.routes.neo_feed import install_command

    st["install_command"] = install_command()
    return st


@router.get("/jobs/{job_id}")
def get_job(request: Request, job_id: str):
    _, err = _require_super(request)
    if err:
        return err
    j = release_job.read_job(job_id)
    if j is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return j


def _commit_exists(sha: str) -> bool:
    try:
        r = subprocess.run(["git", "-C", str(release_job.REPO), "cat-file", "-e",
                            f"{sha}^{{commit}}"], capture_output=True, timeout=15)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _already_running(e) -> JSONResponse:
    what = {"publish-stable": "publish", "sync-desktop": "desktop app update"}.get(
        e.action, "build")
    return JSONResponse({"error": "already_running", "job": e.job_id,
                         "detail": f"A {what} is already in progress. Wait for it to finish."},
                        status_code=409)


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
        return b if isinstance(b, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


@router.post("/cut-beta")
async def cut_beta(request: Request):
    user, err = _require_super(request)
    if err:
        return err
    refused = _refuse_unless_ready()
    if refused:
        return refused
    sha = str((await _body(request)).get("sha") or "").strip().lower()
    if not release_job.SHA_RE.match(sha):
        return JSONResponse({"error": "bad_sha", "detail": "sha must be 7-40 hex chars"},
                            status_code=400)
    if not _commit_exists(sha):
        return JSONResponse({"error": "unknown_commit"}, status_code=404)
    by = (user.get("email") or "").strip().lower()
    try:
        started = release_job.launch_detached("cut-beta", sha=sha, by=by,
                                               via=_via(user))
    except release_job.AlreadyRunning as e:
        return _already_running(e)
    except release_job.GateError as e:
        return JSONResponse({"error": "launch_failed", "detail": str(e)}, status_code=503)
    log.info("neo release: cut-beta %s by %s -> %s", sha, by, started["job"])
    return JSONResponse(started, status_code=202)


@router.post("/publish-stable")
async def publish_stable(request: Request):
    user, err = _require_super(request)
    if err:
        return err
    refused = _refuse_unless_ready()
    if refused:
        return refused
    version = str((await _body(request)).get("version") or "").strip()
    if not VERSION_RE.match(version):
        return JSONResponse({"error": "bad_version"}, status_code=400)
    if not any(h.get("version") == version for h in _history("beta", limit=10_000)):
        return JSONResponse({"error": "not_on_beta",
                             "detail": "Stable takes a version beta already shipped."},
                            status_code=409)
    by = (user.get("email") or "").strip().lower()
    try:
        started = release_job.launch_detached("publish-stable", version=version, by=by,
                                               via=_via(user))
    except release_job.AlreadyRunning as e:
        return _already_running(e)
    except release_job.GateError as e:
        return JSONResponse({"error": "launch_failed", "detail": str(e)}, status_code=503)
    log.info("neo release: publish-stable %s by %s -> %s", version, by, started["job"])
    return JSONResponse(started, status_code=202)


@router.post("/sync-desktop")
def sync_desktop(request: Request):
    """Move THIS server's served desktop app to the one stable ships (never a
    downgrade). The same job runs by itself after every Publish to stable."""
    user, err = _require_super(request)
    if err:
        return err
    refused = _refuse_unless_ready()
    if refused:
        return refused
    by = (user.get("email") or "").strip().lower()
    try:
        started = release_job.launch_detached("sync-desktop", by=by, via=_via(user))
    except release_job.AlreadyRunning as e:
        return _already_running(e)
    except release_job.GateError as e:
        return JSONResponse({"error": "launch_failed", "detail": str(e)}, status_code=503)
    log.info("neo release: sync-desktop by %s -> %s", by, started["job"])
    return JSONResponse(started, status_code=202)


# ---------------------------------------------------------------- schedule
# How often to release automatically (daily, weekly, monthly, quarterly).
# (The train itself is neo/release/auto_release.py.)

@router.get("/auto")
def auto_release_status(request: Request):
    _, err = _require_super(request)
    if err:
        return err
    from neo.release import auto_release
    return {"schedule": auto_release.status(), "gates": _gates()}


@router.post("/auto")
async def auto_release_set(request: Request):
    """{cadence, hour?, soak_hours?, tz?}. Turning it on (or changing it)
    makes the caller the person the jobs run as, and arms the CURRENT slot
    as handled, so the first scheduled release is the next one."""
    user, err = _require_super(request)
    if err:
        return err
    from neo.core import org_config
    from neo.release import auto_release
    body = await _body(request)
    by = (user.get("email") or "").strip().lower()
    cadence = str(body.get("cadence") or "").strip().lower()
    if cadence not in ("off",) + auto_release.CADENCES:
        return JSONResponse({"error": "bad_cadence"}, status_code=400)
    if cadence != "off":
        refused = _refuse_unless_ready()
        if refused:
            return refused
    updates: dict = {"auto_release_cadence": cadence}
    if "hour" in body:
        try:
            h = int(body.get("hour"))
        except (TypeError, ValueError):
            return JSONResponse({"error": "bad_hour"}, status_code=400)
        if not 0 <= h <= 23:
            return JSONResponse({"error": "bad_hour"}, status_code=400)
        updates["auto_release_hour"] = str(h)
    if "soak_hours" in body:
        soak = str(body.get("soak_hours"))
        if soak not in ("0", "4", "24", "72", "beta_only"):
            return JSONResponse({"error": "bad_soak"}, status_code=400)
        updates["auto_release_soak_hours"] = soak
    if body.get("tz"):
        tz = str(body.get("tz"))
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "bad_tz"}, status_code=400)
        updates["auto_release_tz"] = tz
    if cadence != "off":
        updates["auto_release_by"] = by
    try:
        org_config.set_many(updates, by=by)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": "save_failed", "detail": str(e)[:200]}, status_code=400)
    if cadence != "off":
        await run_in_threadpool(auto_release.arm)
    log.info("neo release: schedule %s by %s", cadence, by)
    return {"schedule": auto_release.status(), "gates": _gates()}


# ---------------------------------------------------------------- signing key

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _key_gate(request: Request):
    """(email, None) or (None, error). 404 unless this org is a publisher."""
    user, err = _require_super(request)
    if err:
        return None, err
    if not release_job.publisher_enabled():
        return None, JSONResponse({"error": "not_found"}, status_code=404)
    return (user.get("email") or "").strip().lower(), None


def _key_state() -> dict:
    return {"key": keystore.status(), "audit": keystore.read_audit(20)}


async def _key_op(request: Request, fn):
    by, err = await run_in_threadpool(_key_gate, request)  # role read: off the loop
    if err:
        return err
    try:
        await run_in_threadpool(fn, by)
    except keystore.KeystoreError as e:
        return JSONResponse({"error": "refused", "detail": str(e)}, status_code=409)
    except Exception as e:  # noqa: BLE001 — VaultDisabled/VaultError; never key bytes
        log.warning("neo signing key op failed: %s", type(e).__name__)
        return JSONResponse({"error": "vault_error", "detail": type(e).__name__},
                            status_code=503)
    log.info("neo signing key: %s by %s", fn.__name__, by)
    return JSONResponse(await run_in_threadpool(_key_state), headers=_NO_STORE)


@router.get("/key")
async def key_status(request: Request):
    _, err = await run_in_threadpool(_key_gate, request)  # role read: off the loop
    if err:
        return err
    return JSONResponse(await run_in_threadpool(_key_state), headers=_NO_STORE)


@router.post("/key/generate")
async def key_generate(request: Request):
    return await _key_op(request, keystore.generate)


@router.post("/key/rotate/start")
async def key_rotate_start(request: Request):
    return await _key_op(request, keystore.start_rotation)


@router.post("/key/rotate/finish")
async def key_rotate_finish(request: Request):
    return await _key_op(request, keystore.finish_rotation)


@router.post("/key/rotate/cancel")
async def key_rotate_cancel(request: Request):
    return await _key_op(request, keystore.cancel_rotation)


@router.get("/key/public")
async def key_public(request: Request, which: str = "active"):
    _, err = await run_in_threadpool(_key_gate, request)  # role read: off the loop
    if err:
        return err
    try:
        pem, fp = await run_in_threadpool(keystore.public_key_pem, which)
    except keystore.KeystoreError as e:
        return JSONResponse({"error": "not_found", "detail": str(e)}, status_code=404)
    name = "neo-publisher-" + fp.split(":", 1)[-1] + ".pub"
    return Response(pem, media_type="application/x-pem-file",
                    headers={"Content-Disposition": f'attachment; filename="{name}"',
                             "X-Key-Fingerprint": fp})


@router.post("/key/backup")
async def key_backup(request: Request):
    by, err = await run_in_threadpool(_key_gate, request)  # role read: off the loop
    if err:
        return err
    body = await _body(request)
    passphrase = body.get("passphrase")
    if not isinstance(passphrase, str):
        return JSONResponse({"error": "bad_passphrase"}, status_code=400)
    which = str(body.get("which") or "active")
    again = bool(body.get("confirm_again"))
    try:
        blob, fp = await run_in_threadpool(
            lambda: keystore.backup(passphrase, by, which=which, confirm_again=again))
    except keystore.KeystoreError as e:
        code = "already_downloaded" if "already downloaded" in str(e) else "refused"
        return JSONResponse({"error": code, "detail": str(e)}, status_code=409)
    except Exception as e:  # noqa: BLE001
        log.warning("neo signing key backup failed: %s", type(e).__name__)
        return JSONResponse({"error": "vault_error", "detail": type(e).__name__},
                            status_code=503)
    finally:
        passphrase = None  # noqa: F841 — drop the reference promptly
    log.info("neo signing key: backup %s by %s", fp, by)
    name = "neo-signing-key-" + fp.split(":", 1)[-1] + ".backup.json"
    return Response(blob, media_type="application/json",
                    headers={**_NO_STORE,
                             "Content-Disposition": f'attachment; filename="{name}"'})


def register_router(app) -> None:
    app.include_router(router)
