"""FastAPI application factory for the web app.

`create_app()` is the seam used by tests + `python3 -m neo.web`. Tests
override `state.store` with a temp Store; production reads
``NEO_STATE_DB`` so it shares the live SQLite file with the Slack surface.
"""
from __future__ import annotations

# Repo-relative paths (never hardcode an install path — worktrees,
# alternate checkouts, and other orgs' installs all break on it).
from pathlib import Path as _PathForRepoDir
_REPO_DIR = str(_PathForRepoDir(__file__).resolve().parents[2])

import asyncio
import logging
import os
from neo.core.config import setting
import re
import secrets
import sys
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from .auth import build_oauth
from neo.core import paths as _neo_paths  # instance layout (NEO_DATA)
from neo.core import public_urls as _neo_public_urls  # noqa: F401 — registers the domain org keys

# Strict CSP for the web app responses. Pins out 'unsafe-eval' + 'unsafe-inline'
# (re-loosened in nginx during the Alpine hotfix, then walked
# back here as part of web-tech-debt-csp-and-ux-cleanup). Alpine now
# uses the @alpinejs/csp build; all inline scripts/styles are extracted
# to /static/. NO off-origin script host: Alpine is vendored at
# /static/js/alpine-csp-3.17.6.min.js and htmx at /static/htmx.min.js.
# unpkg was dropped — allowing it
# turned any HTML injection into script execution, since unpkg serves any
# published npm package. The header is sent at the app layer too — not just
# nginx — so direct uvicorn / TestClient traffic still gets the same guarantee.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

# The site-preview subtree (/static/site-preview/) is a faithful mirror of
# the redesigned marketing site, which deploys to GitHub Pages with NO CSP.
# The app-wide strict policy strips the site's inline <style> blocks and
# style="" attributes, so the preview renders "broken" in ways production
# never will. Serve the preview with a policy that matches its real host:
# allow inline styles + Google Fonts + off-origin images so what the owner
# reviews is exactly what ships. Scripts stay locked down.
SITE_PREVIEW_PATHS = ("/static/site-preview/",)
SITE_PREVIEW_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "img-src 'self' data: https:; "
    "font-src 'self' data: https://fonts.gstatic.com; "
    "connect-src 'self'; "
    # Ported blog/news articles embed YouTube testimonials. Production
    # (GitHub Pages, no CSP) frames them fine; the preview must too, or the
    # videos render as blocked/broken boxes and read as "lost media."
    "frame-src https://www.youtube.com https://www.youtube-nocookie.com; "
    "base-uri 'self'"
)



class CSPMiddleware(BaseHTTPMiddleware):
    """Stamp the strict Content-Security-Policy on every web app response.

    Belt-and-suspenders with nginx: even when nginx config drifts (the
    hotfix is exactly that), the app layer keeps the policy
    intact for any caller that hits uvicorn directly.
    """

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith(SITE_PREVIEW_PATHS):
            # Force the preview policy (override any stricter default) so the
            # mirror renders exactly like its GitHub Pages production host.
            response.headers["Content-Security-Policy"] = SITE_PREVIEW_CSP
        else:
            response.headers.setdefault(
                "Content-Security-Policy", CONTENT_SECURITY_POLICY
            )
        return response

# --- slow requests: the question "which endpoint is slow right now" ---------
# It took most of a day to name the handlers that held the loop,
# because nothing in the journal said how long any request took. uvicorn's
# access line has the status, not the duration. Every request is timed here;
# the slow ones (>= SLOW_REQUEST_MS) are kept for five minutes, summarised on
# /healthz as slow_requests_5m, and logged (once a minute per path, so a
# storm is one line, not a thousand).
SLOW_REQUEST_MS = float(os.environ.get("VULCAN_SLOW_REQUEST_MS", "1000"))
SLOW_WINDOW_SECS = 300.0
_PATH_NUM = re.compile(r"/\d+(?=/|$)")
_PATH_TOKEN = re.compile(r"^/t/[^/]+/")


def _norm_path(path: str) -> str:
    """'/api/tasks/3691/messages' -> '/api/tasks/{n}/messages'; a token path
    keeps its shape, never its token."""
    return _PATH_TOKEN.sub("/t/{token}/", _PATH_NUM.sub("/{n}", path or "/"))


# Endpoints that are SLOW BY DESIGN: they hold the request open on purpose,
# so their duration says nothing about whether Neo is slow. Counting them made
# the "Neo is answering slowly" ops alert fire every 30 minutes on a healthy
# box (66 slow in 5m, 24 of them the desktop poll at
# ~25s). Keyed by "METHOD normalised-path"; each entry says why.
# Websockets never reach the recorder (RequestTimingMiddleware times only
# scope type "http"), so /ws/* and /api/transcribe/live need no entry.
LONG_HOLD_ENDPOINTS: dict[str, str] = {
    # routes/devices.py desktop_poll: the desktop bridge's command LONG-POLL,
    # held up to POLL_HOLD_SECS (25s) until a command arrives.
    "POST /api/desktop/commands/poll": "desktop bridge long-poll (POLL_HOLD_SECS)",
    # routes/api.py api_tts_stream_audio: a StreamingResponse relaying a TTS
    # clip as it is synthesised; it lasts as long as the audio takes to make.
    "GET /api/tts/stream/{key}": "streamed TTS audio (StreamingResponse)",
    # routes/devices.py home_vm_frame / home_vm_input: the VM pane
    # holds a frame request until the next frame (or VM_FRAME_WAIT_SECS), and
    # typing goes at the VM's own key rate. A round trip to a Mac, not Neo.
    "GET /api/devices/{device_id}/vm/frame": "home VM pane frame long-poll",
    "POST /api/devices/{device_id}/vm/input": "home VM pane input (device round trip)",
    # routes/vm.py (`neo vm`): each call is a round trip to the
    # requester's Mac; a lease call may wait in the queue up to 40s on purpose.
    "POST /api/vm/{task}/act": "home VM step (device round trip)",
    "POST /api/vm/{task}/tabs": "home VM new window (device round trip)",
    "GET /api/vm/{task}/tabs": "home VM window list (device round trip)",
    "POST /api/vm/{task}/ensure": "home VM start (boots a Lima VM)",
    "POST /api/vm/{task}/lease": "home VM lease queue wait (up to 40s)",
    # routes/apps_run.py: awaits the whole app_runner.run by design - an app
    # automation runs to completion (minutes); 406,804ms counted as "slow"
    # before this entry.
    "POST /internal/apps/run": "app automation run (runs to completion, minutes)",
    # routes/send_approval.py: held until the person asked presses a button.
    "POST /internal/turn/send-approval": "send question (waits for a person's press)",
}
_TTS_STREAM = re.compile(r"^/api/tts/stream/[^/]+$")
_VM_PANE = re.compile(r"^/api/devices/[^/]+/vm/(frame|input)$")


def _long_hold_key(method: str, path: str) -> str | None:
    """The LONG_HOLD_ENDPOINTS key for this request, or None."""
    norm = _norm_path(path)
    if method == "GET" and _TTS_STREAM.match(norm):
        norm = "/api/tts/stream/{key}"
    m = _VM_PANE.match(norm)
    if m:
        norm = f"/api/devices/{{device_id}}/vm/{m.group(1)}"
    if norm.startswith("/api/vm/{n}/"):          # routes/vm.py names it {task}
        norm = "/api/vm/{task}/" + norm[len("/api/vm/{n}/"):]
    key = f"{method} {norm}"
    return key if key in LONG_HOLD_ENDPOINTS else None


class _SlowRequests:
    def __init__(self, threshold_ms: float = SLOW_REQUEST_MS, window: float = SLOW_WINDOW_SECS) -> None:
        import collections
        import threading
        self.threshold_ms = threshold_ms
        self.window = window
        self._lock = threading.Lock()
        self._rows: collections.deque = collections.deque()
        # Long-hold requests over the threshold: counted, never "slow".
        self._held: collections.deque = collections.deque()
        self._last_log: dict[str, float] = {}
        # Monotonic stamp of the newest slow request, kept past the window so
        # /healthz can say WHEN the last one was (a 20s burst otherwise reads
        # as five minutes of trouble in slow_requests_5m).
        self._last_slow: float | None = None

    def record(self, method: str, path: str, ms: float, now: float | None = None) -> bool:
        """Keep a slow one; returns True when it was logged (rate-limited).
        A request to a LONG_HOLD_ENDPOINTS route is tallied separately and
        never counts as slow (nor reaches the ops alert)."""
        if ms < self.threshold_ms:
            return False
        now = time.monotonic() if now is None else now
        held = _long_hold_key(method, path)
        if held is not None:
            with self._lock:
                self._held.append((now, held, ms))
                self._trim(now)
            return False
        key = f"{method} {_norm_path(path)}"
        with self._lock:
            self._rows.append((now, key, ms))
            self._last_slow = now
            self._trim(now)
            logged = now - self._last_log.get(key, -1e9) >= 60
            if logged:
                self._last_log[key] = now
        if logged:
            logging.getLogger("neo.web.slow").warning("slow request %s %.0fms", key, ms)
        return logged

    def _trim(self, now: float) -> None:
        while self._rows and now - self._rows[0][0] > self.window:
            self._rows.popleft()
        while self._held and now - self._held[0][0] > self.window:
            self._held.popleft()

    def _summary(self, rows: list, held: int) -> dict:
        by: dict[str, list[float]] = {}
        for _, key, ms in rows:
            by.setdefault(key, []).append(ms)
        top = sorted(by.items(), key=lambda kv: (-len(kv[1]), -max(kv[1])))[:6]
        return {
            "n": len(rows), "threshold_ms": self.threshold_ms,
            "long_poll_excluded": held,
            "top": [{"path": k, "n": len(v), "max_ms": round(max(v)),
                     "p50_ms": round(sorted(v)[len(v) // 2])} for k, v in top],
        }

    def snapshot(self, now: float | None = None) -> dict:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._trim(now)
            rows = list(self._rows)
            held_rows = list(self._held)
            last = self._last_slow
        recent = [r for r in rows if now - r[0] <= 60.0]
        recent_held = sum(1 for r in held_rows if now - r[0] <= 60.0)
        last_at = None
        if last is not None:
            # Wall-clock epoch seconds of the newest slow request.
            last_at = round(time.time() - (now - last), 1)
        return {
            "slow_requests_5m": self._summary(rows, len(held_rows)),
            "slow_requests_60s": self._summary(recent, recent_held),
            "last_slow_at": last_at,
        }


class RequestTimingMiddleware:
    """Pure ASGI: time every HTTP request and hand the slow ones to the
    recorder. No body buffering, nothing on the hot path but a clock."""

    def __init__(self, app, recorder: _SlowRequests) -> None:
        self.app = app
        self.recorder = recorder

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        t0 = time.monotonic()
        try:
            await self.app(scope, receive, send)
        finally:
            ms = (time.monotonic() - t0) * 1000.0
            try:
                self.recorder.record(scope.get("method", "GET"), scope.get("path", "/"), ms)
            except Exception:  # noqa: BLE001 — never fail a request for a metric
                pass


# --- ops alert: tell a super admin while it is happening ----------------------
# A busy loop or a pile of slow requests used to be discovered by Avery typing
# "really slow right now". The sentry already measures both once a minute;
# it now tells the people who can act, at most once per half hour per cause.
OPS_ALERT_BUSY_PCT = float(os.environ.get("VULCAN_OPS_ALERT_BUSY_PCT", "60"))
OPS_ALERT_SLOW_N = int(os.environ.get("VULCAN_OPS_ALERT_SLOW_N", "30"))
OPS_ALERT_COOLDOWN_SECS = 1800.0
_ops_alert_last: dict[str, float] = {}


def _ops_alert(app, cause: str, text: str, *, now: float | None = None,
               notify=None, admins=None, cooldown: float | None = None) -> bool:
    """Send `text` to every super admin for `cause`, unless one went out for
    that cause within the cooldown. Returns True when sent."""
    now = time.monotonic() if now is None else now
    cooldown = OPS_ALERT_COOLDOWN_SECS if cooldown is None else cooldown
    if now - _ops_alert_last.get(cause, -1e9) < cooldown:
        return False
    _ops_alert_last[cause] = now
    try:
        store = getattr(app.state, "store", None)
        if admins is None:
            from neo.core import self_improve  # noqa: WPS433
            admins = self_improve.super_admin_emails(store)
        if notify is None:
            from neo.core import notify_user  # noqa: WPS433
            notify = notify_user.notify_ops_alert
        base_url = os.environ.get("VULCAN_PUBLIC_URL") or setting("BASE_URL") or ""
        for email in admins or []:
            notify(store, to_email=email, cause=cause, text=text, base_url=base_url)
        return True
    except Exception:  # noqa: BLE001 — an alert must never take the app down
        logging.getLogger("neo.web.watchdog").warning("ops alert for %s failed", cause, exc_info=True)
        return True


# --- OS security patch watch ----------
# Every instance patches its OS through Ubuntu's unattended-upgrades, but
# nothing said when that stopped working. Once an hour, in a daemon THREAD
# (the probe shells out to apt; never on the loop, never on a turn), read
# neo/core/os_patch and tell the super admins about anything they must act
# on. At most one message a day while the problem persists.
OS_PATCH_ALERT_COOLDOWN_SECS = 86400.0
OS_PATCH_WATCH_EVERY_SECS = 3600.0


def _os_patch_check(app, *, status_fn=None, alert=None) -> list[dict]:
    """One pass: probe, alert on problems. Returns the problems found."""
    if status_fn is None:
        from neo.core import os_patch  # noqa: WPS433
        status_fn = lambda: os_patch.status(fresh=True)  # noqa: E731
    st = status_fn() or {}
    probs = st.get("problems") or []
    if probs:
        text = (" ".join(p.get("text", "") for p in probs)
                + " Details: Settings > Updates.")
        (alert or _ops_alert)(app, "os_patch", text, cooldown=OS_PATCH_ALERT_COOLDOWN_SECS)
    return probs


def is_web_standby(environ=None) -> bool:
    """True in the cutover STANDBY copy of the web app (NEO_WEB_STANDBY=1,
    set only by the standby unit — neo/core/units.py web_standby_unit_text).

    The standby serves requests for the few seconds the primary restarts
    during a promotion. It must NOT run the process-wide
    singletons — the reconcile/reaper loop (its boot pass re-dispatches the
    turns a restart killed), the automations spawner, the OS patch watch and
    the OS maintenance scheduler: the primary runs those, and two copies
    would double-fire reminders, scheduled sends and auto-ships."""
    env = os.environ if environ is None else environ
    return str(env.get("NEO_WEB_STANDBY", "")).strip().lower() in ("1", "true", "yes", "on")


def _start_os_patch_watch(app) -> None:
    if str(setting("OS_PATCH_WATCH", "1")).strip().lower() in ("0", "false", "no", "off"):
        return
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    import threading as _th
    stop = _th.Event()
    app.state._os_patch_stop = stop

    def _watch():
        wl = logging.getLogger("neo.web.os_patch")
        if stop.wait(900):  # let boot settle first
            return
        while True:
            try:
                probs = _os_patch_check(app)
                if probs:
                    wl.warning("os patch problems: %s", [p["code"] for p in probs])
            except Exception:  # noqa: BLE001 — a watch must never take the app down
                wl.warning("os patch check failed", exc_info=True)
            if stop.wait(OS_PATCH_WATCH_EVERY_SECS):
                return

    _th.Thread(target=_watch, daemon=True, name="os-patch-watch").start()


OS_MAINT_TICK_SECS = 60.0


def _start_os_maint_scheduler(app) -> None:
    """Settings > Updates schedules (neo/core/os_maint.py): once a minute,
    queue a due one-time or daily security run through the root lane."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    import threading as _th
    stop = _th.Event()
    app.state._os_maint_stop = stop

    def _tick():
        wl = logging.getLogger("neo.web.os_maint")
        from neo.web.routes.neo_updates import scheduler_tick  # noqa: WPS433
        while not stop.wait(OS_MAINT_TICK_SECS):
            try:
                act = scheduler_tick()
                if act:
                    wl.warning("os maintenance queued: %s", act)
            except Exception:  # noqa: BLE001 — never take the app down
                wl.warning("os maintenance tick failed", exc_info=True)
            try:
                from neo.web.routes.selfmod import offer_combined  # noqa: WPS433
                offer_combined(app)
            except Exception:  # noqa: BLE001
                wl.warning("combined version not started", exc_info=True)

    _th.Thread(target=_tick, daemon=True, name="os-maint-scheduler").start()


HERE = Path(__file__).resolve().parent
TEMPLATES_DIR = HERE / "templates"
from neo.core.paths import static_dir as _static_dir  # noqa: E402
STATIC_DIR = _static_dir()  # tracked assets; /static also serves the runtime dir first


def _resolve_store():
    """Import neo.core.storage.Store lazily so test conftest can monkeypatch
    NEO_STATE_DB before the connection is opened.

    The repo root goes on sys.path on demand so ``neo.*`` resolves when the
    app is started from outside the checkout.
    """
    repo_root = HERE.parents[1]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from neo.core.storage import Store

    from neo.core import paths as _paths

    db_path = Path(os.environ.get("NEO_STATE_DB") or _paths.state_db_path())
    return Store.system(db_path, reason="web base store; request paths scope via for_owner")


def _template_brand() -> str:
    try:
        from neo.core.branding import assistant_name
        return assistant_name()
    except Exception:  # noqa: BLE001 - a page title must never 500 a page
        return "Neo"


def _tsdate(value):
    """Jinja filter: epoch (seconds, or ms if >1e12) or ISO string -> short
    human date (e.g. "Jun 23, 2026"). Returns "" on anything unparseable so a
    bad/missing timestamp can never 500 a page."""
    if not value:
        return ""
    try:
        import datetime
        if isinstance(value, bool):
            return ""
        if isinstance(value, (int, float)):
            secs = value / 1000 if value > 1e12 else value
            return datetime.datetime.fromtimestamp(secs).strftime("%b %d, %Y")
        return str(value).split("T")[0]
    except Exception:
        return ""


_BOOT_REFUSAL_LIMIT = int(setting("BOOT_REFUSAL_LIMIT", "3"))
_BOOT_REFUSAL_WINDOW_SECS = int(
    setting("BOOT_REFUSAL_WINDOW_SECS", "600"))


def _boot_refusal_file() -> "Path":
    from pathlib import Path as _P
    from neo.core import paths as _paths
    return _P(setting(
        "BOOT_REFUSAL_FILE",
        str(_paths.web_data_dir() / "boot_refusals.json"),
    ))


def _boot_refusals_exceeded(branch: str) -> bool:
    """Count consecutive refusals for THIS branch; True once we've refused
    enough times to conclude that refusing again just prolongs an outage.

    Window-scoped so an old, unrelated refusal from weeks ago can't silently
    pre-authorise today's. Any failure to read or write the counter returns
    False — an unreadable counter must not become a way to bypass the guard.
    """
    import json as _json
    import time as _time
    path = _boot_refusal_file()
    now = _time.time()
    try:
        prev = _json.loads(path.read_text())
    except Exception:  # noqa: BLE001 — first refusal, or unreadable
        prev = {}
    same = prev.get("branch") == branch
    first = float(prev.get("first_at") or now) if same else now
    if now - first > _BOOT_REFUSAL_WINDOW_SECS:
        first, same = now, False          # stale streak: start over
    count = (int(prev.get("count") or 0) + 1) if same else 1
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_json.dumps(
            {"branch": branch, "count": count, "first_at": first,
             "last_at": now}))
    except OSError as e:
        logging.getLogger("neo.web.boot").warning(
            "cannot record boot refusal (%s) — staying strict", e)
        return False
    return count >= _BOOT_REFUSAL_LIMIT


def _clear_boot_refusals() -> None:
    """A clean boot on a deploy branch ends the streak, so a later, unrelated
    refusal starts from zero rather than inheriting an old count."""
    try:
        _boot_refusal_file().unlink()
    except OSError:
        pass


def _assert_promoted_code() -> None:
    """In PROD, refuse to start on code nobody promoted.

    WHAT THIS PREVENTS: prod's working tree checked out on an unmerged
    branch, so it runs unreviewed lines and is ALSO missing commits from the
    deploy branch. The capability gate (workspace_guard) cannot catch that: it
    governs whether Neo MAY edit, not whether an edit SHIPS. This is the gate
    on shipping.

    Three deliberate softenings, because a boot refusal that fires wrongly is
    worse than the problem it solves:

    * PROD ONLY. Staging and dev sit on feature branches all day by design.
    * FAILS OPEN when the branch can't be determined — no git, a detached
      HEAD, a container built from a tarball. A packaging change must never
      brick prod.
    * ESCAPE HATCH: ECHO_ALLOW_ANY_BRANCH=1. There will be a 3am where running
      an unpromoted branch is the right call; this makes that a deliberate,
      visible act rather than a silent default.
    """
    if os.environ.get("VULCAN_ENV") != "prod":
        return
    if setting("ALLOW_ANY_BRANCH") == "1":
        logging.getLogger("neo.web.boot").warning(
            "branch guard DISABLED by NEO_ALLOW_ANY_BRANCH — this box may be "
            "running unpromoted code",
        )
        return
    from neo.core.config import deploy_branches
    allowed = deploy_branches(str(_REPO_DIR))
    try:
        import subprocess
        branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(_REPO_DIR), capture_output=True, text=True, timeout=10,
        ).stdout.strip()
    except Exception as e:  # noqa: BLE001 — fail OPEN, never brick prod
        logging.getLogger("neo.web.boot").warning(
            "branch guard skipped (cannot read git: %s)", e)
        return
    if not branch or branch == "HEAD":
        logging.getLogger("neo.web.boot").warning(
            "branch guard skipped (detached HEAD or unknown branch)")
        return
    if branch not in allowed:
        # FAIL SAFE ON A LOOP. Refusing is right; refusing FOREVER is not.
        #
        # Prod was left on a selfmod branch, something restarted
        # neo-web, and this guard + Restart=always produced a crash loop —
        # 24 restarts, the web UI 502ing the whole time, recoverable only by a
        # human with an SSH session. The policy (don't serve unpromoted code)
        # is worth keeping; converting it into an outage nobody can clear
        # remotely is not. A violation you can SEE beats a box you cannot
        # reach: after a few consecutive refusals we start anyway and say so
        # at CRITICAL, which is loud, visible in /healthz's log, and leaves
        # the box reachable so the real fix can be applied.
        if _boot_refusals_exceeded(branch):
            logging.getLogger("neo.web.boot").critical(
                "BRANCH GUARD OVERRIDDEN AFTER REPEATED REFUSALS — serving "
                "UNPROMOTED code from '%s'. This box is up so it can be "
                "fixed, not because this is OK. Land the work and run: "
                "git checkout %s && git merge --ff-only origin/%s",
                branch, allowed[0], allowed[0],
            )
            return
        raise SystemExit(
            f"\nREFUSING TO START: prod is on branch '{branch}', which is not "
            f"a deploy branch ({', '.join(allowed)}).\n\n"
            "This box would be serving code nobody promoted, and is probably "
            "also missing commits from the deploy branch.\n\n"
            f"  cd {_REPO_DIR} && git checkout {allowed[0]} && "
            f"git merge --ff-only origin/{allowed[0]}\n\n"
            "If running this branch is genuinely intended, set "
            "NEO_ALLOW_ANY_BRANCH=1.\n\n"
            "Self-modifications must NOT switch this tree's branch — use "
            "tools/selfmod_worktree.sh, which edits in a separate worktree "
            "and leaves the deployed checkout on its deploy branch.\n"
        )
    _clear_boot_refusals()
    logging.getLogger("neo.web.boot").info(
        "branch guard: on deploy branch '%s'", branch)


# Which automation passes drop privilege, and which must not.
#
# The brain-running passes (meeting poll, meeting PREP/POST) need the service
# user's home and its PATH, and must not run as root — so they are spawned as
# the service user. The `apps` pass is the opposite: it does not run a brain at all, it
# asks app_runner to start a systemd TRANSIENT UNIT which then runs the app's
# own script as the locked-down apps user. Starting that unit needs root,
# and the app-run directory is root-owned.
#
# Dropping to the service user first therefore bought no safety (app_runner's own drop
# is strictly stronger) and broke the pass outright: every tick from
# then on failed with "Permission denied" on the app-run
# directory and, past that, "Failed to start transient
# service unit: Interactive authentication required." The scheduled card sat
# at a 3.5-hour-old figure while the log said it was due every 15 minutes.
PRIVILEGED_AUTOMATION_MODES = frozenset({"apps"})

# The passes the 15-minute tick spawns, in order. A module-level tuple for the
# same reason automation_spawn_env is a pure function: the cadence is policy,
# and policy that lives inside a 60-line closure is pinned by nothing.
AUTOMATION_TICK_MODES = ("poll", "apps", "meetings", "spend")


def automation_spawn_env(mode: str, base_env: dict) -> tuple[dict, bool]:
    """(env, drop_privilege) for one automation pass.

    Pure so the policy is pinned by tests rather than by reading a 60-line
    closure. A privileged pass keeps root's own HOME/PATH, because the
    `echo` HOME would point systemd-run and friends at a home it cannot use.
    """
    env = dict(base_env)
    env["PYTHONUNBUFFERED"] = "1"
    if mode in PRIVILEGED_AUTOMATION_MODES:
        return env, False
    env["HOME"] = _neo_paths.service_home()
    env["PATH"] = _neo_paths.service_bin_dir() + ":" + env.get("PATH", "")
    return env, True


def _thread_pool_size() -> int:
    """Threads in the loop's default executor (``VULCAN_THREAD_POOL``,
    default 64; never below Python's own 12-on-8-cores default)."""
    try:
        return max(12, int(os.environ.get("VULCAN_THREAD_POOL", "64")))
    except ValueError:
        return 64


def _main_thread_stack() -> str:
    """The main thread's current Python stack, formatted: what the stall
    watchdog logs before it exits. Previously, a stall left only "event
    loop stalled for 124s" in the journal, so after three in one night nobody
    could say WHAT the loop had been doing. The sentry runs on its own thread
    precisely so it can still read the blocked one."""
    import threading
    import traceback
    frame = sys._current_frames().get(threading.main_thread().ident)
    if frame is None:
        return "<main thread frame unavailable>"
    return "".join(traceback.format_stack(frame))


# How often the stall sentry samples the main thread (seconds); 0 disables
# the sampler but keeps the sentry. One ``sys._current_frames()`` lookup per
# tick, so 1 Hz costs nothing measurable.
_LOOP_SAMPLE_SECS = float(os.environ.get("VULCAN_LOOP_SAMPLE_SECS", "1"))


# Every stall sentry this process armed: (stand_down Event, thread). A sentry
# that is alive and not stood down will os._exit the whole process once its
# beat goes stale, so a test harness must be able to ask "is one still armed?"
# (neo/web/tests/conftest.py does, after every test).
_STALL_SENTRIES: list = globals().get("_STALL_SENTRIES", [])  # survives importlib.reload


def armed_stall_sentries() -> list:
    """Sentries still able to kill this process: thread alive, not stood down."""
    return [(ev, th) for ev, th in list(_STALL_SENTRIES)
            if th.is_alive() and not ev.is_set()]
_LOOP_HOT_WINDOW_SECS = 300.0
_REPO_ROOT = str(Path(__file__).resolve().parents[2])


def _owned_frame(frame) -> str | None:
    """'neo/web/routes/api.py:969 api_tasks' for the innermost frame of this
    repo's own code on ``frame``'s stack; None when the main thread is parked
    in the selector (the loop is idle); '<outside repo>' when it is busy in
    code we do not own (serialising a response, say).

    This is what turns "the main thread is at 90%" into a name. The 16:35
    watchdog exit named the task-list handler only because it
    blocked for 120s; a loop that is merely BUSY — two seconds here, a
    hundred milliseconds there, all day — never trips the watchdog and never
    gets named. py-spy cannot attach (ptrace is off and the app is root), so
    the sentry thread, which already reads the main thread for the stall
    dump, samples it instead."""
    if frame is None:
        return None
    code = frame.f_code
    if code.co_filename.endswith("selectors.py") and code.co_name in ("select", "poll"):
        return None
    f = frame
    while f is not None:
        fn = f.f_code.co_filename
        if fn.startswith(_REPO_ROOT + "/") and "/.venv/" not in fn and "site-packages" not in fn:
            return f"{fn[len(_REPO_ROOT) + 1:]}:{f.f_lineno} {f.f_code.co_name}"
        f = f.f_back
    return "<outside repo>"


class _LoopSampler:
    """Where the main thread spends its time, over a rolling window.

    ``record`` is called from the sentry thread with the main thread's current
    frame; ``snapshot`` is what /healthz reports: the share of samples that
    found the loop busy, and the frames that held it most often."""

    def __init__(self, window_secs: float = _LOOP_HOT_WINDOW_SECS) -> None:
        import collections
        import threading
        self._lock = threading.Lock()
        self._counter = collections.Counter
        self.window = window_secs
        self._reset(time.monotonic())

    def _reset(self, now: float) -> None:
        self.since = now
        self.total = 0
        self.busy = 0
        self.hot = self._counter()

    def record(self, frame, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        where = _owned_frame(frame)
        with self._lock:
            if now - self.since > self.window:
                self._reset(now)
            self.total += 1
            if where is None:
                return
            self.busy += 1
            self.hot[where] += 1

    def snapshot(self, *, hot: bool = True) -> dict:
        with self._lock:
            pct = round(100.0 * self.busy / self.total, 1) if self.total else None
            out: dict = {"loop_busy_pct": pct, "loop_samples": self.total}
            if hot:
                out["loop_hot"] = [{"where": w, "n": n} for w, n in self.hot.most_common(8)]
            return out


def create_app() -> FastAPI:
    _assert_promoted_code()
    # Playwright captures inspect.stack(0) on EVERY API call (~14 ms of loop
    # CPU each); an open pane's card scan + screencast acks pinned the loop at
    # 60-100% busy. Swap in a source-lookup-free stack. Fails
    # open, idempotent.
    from neo.web import playwright_fast_stack
    playwright_fast_stack.install()
    from neo.web import plain_json
    plain_json.install()
    app = FastAPI(title="Neo", docs_url=None, redoc_url=None)

    # SessionMiddleware needs a stable secret across restarts in prod; in
    # dev we accept an ephemeral one so `python3 -m neo.web` works without
    # any env vars set. Logging out users on restart is acceptable for V1.
    secret = os.environ.get("VULCAN_SESSION_SECRET")
    if not secret:
        env_mode = os.environ.get("VULCAN_ENV", "dev").lower()
        if env_mode == "prod":
            raise RuntimeError(
                "VULCAN_SESSION_SECRET must be set in production. "
                "Generate with: python3 -c 'import secrets; print(secrets.token_urlsafe(48))'"
            )
        secret = secrets.token_urlsafe(48)
    # session_cookie name is namespaced so it can't collide with anything
    # else served from the same hostname (matters on the prod domain).
    # SameSite=Lax (not Strict) is REQUIRED for OAuth flows. Strict means
    # the cookie isn't sent on cross-site navigation including the return
    # from a provider's consent → CSRF state mismatch on
    # callback. Lax allows top-level GET cross-site navigation (which is
    # exactly what an OAuth redirect is) while still blocking the harmful
    # cross-site requests Strict was meant to stop. Strict
    # was set in security hardening but broke every OAuth provider login.
    # Turn-token auth (tenant boundary 3b): a loopback request from an
    # isolated turn carrying X-Neo-Turn-Token is signed in as the token's
    # requester for that one request. Added BEFORE SessionMiddleware so it
    # runs INSIDE it (Starlette: earlier = inner) — see neo/web/turn_auth.py.
    # Guest-link guard: deny-by-default for a guest-link session
    # (no signed-in user). Innermost of the session-aware middlewares, so it
    # sees the session AFTER turn-token auth; a no-op for every other session.
    # Innermost: nothing is taken from a service, or stored, before the person
    # has seen whose Neo it goes to and pressed Connect.
    from .connect_confirm import ConnectConfirmMiddleware
    app.add_middleware(ConnectConfirmMiddleware)
    # A connection sign-in started in the phone app comes back to that app.
    from .native_return import NativeReturnMiddleware
    app.add_middleware(NativeReturnMiddleware)
    from .guest_guard import GuestLinkGuardMiddleware
    app.add_middleware(GuestLinkGuardMiddleware)
    from .turn_auth import TurnTokenAuthMiddleware
    app.add_middleware(TurnTokenAuthMiddleware)
    # "Sign out" ends the session here, not only in that browser: a session
    # that ended is emptied before anything above looks at it.
    from .session_guard import SessionGuardMiddleware
    app.add_middleware(SessionGuardMiddleware, get_store=lambda: app.state.store)
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret,
        session_cookie="vulcan_session",
        same_site="lax",
        https_only=True,
        max_age=14 * 24 * 60 * 60,
    )
    # OUTSIDE SessionMiddleware: sees the raw cookie the browser sent, and
    # logs why a 401 happened (absent / bad_signature / expired / no_user).
    from .session_diag import SessionDiagMiddleware
    app.add_middleware(SessionDiagMiddleware, secret=secret,
                       max_age=14 * 24 * 60 * 60)
    app.add_middleware(CSPMiddleware)
    # A same-SITE app subdomain rides the lax cookie; refuse a
    # cookie-carrying write whose Origin is not Neo's own host.
    from .origin_guard import OriginGuardMiddleware
    app.add_middleware(OriginGuardMiddleware)
    app.state.slow_requests = _SlowRequests()
    app.add_middleware(RequestTimingMiddleware, recorder=app.state.slow_requests)
    # A page of Neo is never handed out early (prefetch, prerender): it would
    # come up on a script's tab without a request the broker can hold back.
    from .early_load_guard import EarlyLoadGuardMiddleware
    app.add_middleware(EarlyLoadGuardMiddleware)

    app.state.oauth = build_oauth()
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    # `tsdate`: render an epoch timestamp (seconds, or ms if >1e12) or an
    # ISO string as a short human date. integrations.html uses it for token
    # expiries; it was referenced but never registered, 500-ing the page.
    app.state.templates.env.filters["tsdate"] = _tsdate
    # `brand()`: the org's assistant_name (else the product name), resolved
    # per render so a Settings change shows without a restart.
    app.state.templates.env.globals["brand"] = _template_brand
    app.state.store = _resolve_store()
    try:
        from neo.core import web_sessions as _web_sessions
        _web_sessions.prepare(app.state.store)
        from neo.core import deleted_accounts as _deleted_accounts
        _deleted_accounts.prepare(app.state.store)
    except Exception:  # noqa: BLE001 - created on the first sign-out instead
        logging.getLogger("neo.web").warning("session tables not prepared", exc_info=True)
    try:
        from neo.core import removed_members as _removed
        from neo.domain import org_people as _people
        from .auth import allowed_emails as _allowed_emails
        from .flags import multi_user_enabled as _multi_user
        _removed.prepare(
            app.state.store, find_earlier=_multi_user(),
            keep=[*_allowed_emails(), _people.primary_email(db=app.state.store)])
    except Exception:  # noqa: BLE001 - tried again at the next start
        logging.getLogger("neo.web").warning("removed members not prepared", exc_info=True)
    # Org settings (neo/core/org_config.py) read THIS store's DB, and the
    # one-time install classification runs here — at boot, never as a side
    # effect of a read elsewhere. Never fatal: a settings table that cannot
    # be created leaves every key at its default.
    try:
        from neo.core import org_config as _org_config
        _org_config.configure(app.state.store)
        _org_config.ensure_table(app.state.store)
    except Exception:  # noqa: BLE001
        logging.getLogger("neo.web").warning("org_config init failed", exc_info=True)

    # /static serves the runtime dir (published desktop builds, staged site
    # previews) FIRST, then the tracked assets, so a fresh install with no
    # runtime dir still serves everything the tree ships.
    # html=True: a bare directory URL serves its index.html (the owner hit a
    # 404 sharing /static/site-preview/launch-page-mock/ without a file).
    from .static_files import MultiStaticFiles, static_roots
    app.mount(
        "/static", MultiStaticFiles(directories=static_roots(), html=True), name="static",
    )

    from .routes.api import register_router as register_api_router
    from .routes.auth import router as auth_router
    from .routes.clickup import router as clickup_router
    from .routes.files import register_router as register_files_router
    from .routes.approvals import register_router as register_approvals_router
    from .routes.github import register_router as register_github_router
    from .routes.home import register_router as register_home_router
    from .routes.legal import register_router as register_legal_router
    from .routes.blog import register_router as register_blog_router
    from .routes.app_installs import register_router as register_app_installs_router
    from .routes.app_store import register_router as register_app_store_router
    from .routes.integrations import register_router as register_integrations_router
    from .routes.notion import register_router as register_notion_router
    from .routes.org import register_router as register_org_router
    from .routes.grants import register_router as register_grants_router
    from .routes.pwa import register_router as register_pwa_router
    from .routes.push import register_router as register_push_router
    from .routes.skills import register_router as register_skills_router
    from .routes.tasks import register_router as register_tasks_router
    from .routes.teams import register_router as register_teams_router

    # An app's own sign-in routes (and notion) MUST register before auth_router.
    # The Google/Microsoft provider routes use `/auth/{provider}/callback` with
    # a path parameter that would otherwise catch `/auth/<app>/callback`
    # and `/auth/notion/callback` first and fail with "Unknown provider".
    # FastAPI matches routes in registration order; specific paths must
    # come before parameterized ones.
    from neo.core import app_capabilities
    for app_router in app_capabilities.web_routers():
        app.include_router(app_router)
    register_notion_router(app)
    # github MUST also register before auth_router for the same
    # `/auth/{provider}/callback` shadowing reason as notion.
    register_github_router(app)
    app.include_router(auth_router)
    # Generic record-driven OAuth (/auth/<slug>/start; auth_router hands it
    # every non-login /auth/<slug>/callback). AFTER the hand-written provider
    # routers above so their fixed /auth/<name>/start paths keep winning.
    # Slack's connect flow is a kind="oauth" record served here.
    from .routes.app_auth import register_router as register_app_auth_router
    register_app_auth_router(app)
    # Tasks routes (list + per-task chat detail view) — ticket
    # web-task-chat-detail-view promotes the web app to the canonical
    # surface for non-voice interaction, so the detail route and its
    # composer / polling / draft-send / action-confirm endpoints all
    # land under the tasks router.
    register_tasks_router(app)
    # JSON /api layer for the Neo chat surface (React production UI data
    # layer). Purely additive — mirrors the tasks router's chat endpoints
    # one-for-one under /api, sharing the same composer / draft / action
    # helpers. Mounted under its own /api prefix so it can't shadow (or be
    # shadowed by) the HTML routes above.
    register_api_router(app)
    # Phoenix button: POST /api/tasks/{n}/phoenix + GET /api/tasks/{n}/health.
    from .routes.phoenix import register_router as register_phoenix_router
    register_phoenix_router(app)
    # Home VMs as a connection target: /api/vm/<task>/... behind
    # `neo vm` — per-thread tabs, the exclusive lease, pilot and handoff.
    from .routes.vm import register_router as register_vm_router
    register_vm_router(app)
    # Connect wizard (/api/connect/*): the method ladder + the connect-session
    # state machine the UI renders instead of an <a href> that could only ever
    # succeed or dead-end. Mounted after the api router — same /api prefix,
    # no overlapping paths.
    from .routes.connect import register_router as register_connect_router
    register_connect_router(app)
    # Local-only draft broker: agent runs (unprivileged) draft inbox replies
    # in the TASK OWNER's own mailbox through the web app (root), so a teammate's
    # reply never lands in the primary user's Drafts. Loopback-guarded.
    from .routes.broker import register_router as register_broker_router
    register_broker_router(app)
    # Loopback store for turns that run as their own OS user (phase 3):
    # the store CLI posts here with the principal token instead of opening
    # state.db, which it can no longer read.
    from .routes.turn_store import register_router as register_turn_store_router
    register_turn_store_router(app)
    # Their background jobs get a Claude credential, and settle it, through here.
    from .routes.turn_claude import register_router as register_turn_claude_router
    register_turn_claude_router(app)
    # The send guards of those same turns ask the person through here.
    from .routes.send_approval import register_router as register_send_approval_router
    register_send_approval_router(app)
    # Turns hold no key that sends: they ask here, the person answers here.
    from .routes.service_send import register_router as register_service_send_router
    register_service_send_router(app)
    # ... and the person answers here: a press in Slack, or the page in Neo.
    from .routes.send_answer import register_router as register_send_answer_router
    register_send_answer_router(app)
    # Unified contacts engine (/api/contacts): per-source lazy person lookup
    # (O365, Google, HubSpot, Salesforce, Slack, ClickUp, LinkedIn) behind the
    # contact card in the React UI.
    from .routes.contacts import register_router as register_contacts_router
    register_contacts_router(app)
    # Admin-only Organization management (/api/org): members, roles, domains,
    # open-registration toggle — DB source of truth augmenting the env allowlist.
    register_org_router(app)
    # Super-admin new-org setup wizard (/api/setup): registry-driven recipes,
    # rendered Slack app manifest, validated credential paste.
    from .routes.setup import register_router as register_setup_router
    register_setup_router(app)
    # Org settings KV (/api/org/config) + the first-run wizard (/setup,
    # /api/first-run) — Neo distribution, workstream D.
    from .routes.org_config import register_router as register_org_config_router
    register_org_config_router(app)
    # Guest links (/api/guest/*): 404 unless guest_links_enabled is on.
    from .routes.guest_links import register_router as register_guest_links_router
    register_guest_links_router(app)
    from .routes.password_auth import register_router as register_password_router
    register_password_router(app)
    # Free personal accounts: /signup, /auth/code/*, /api/me/*.
    from .routes.personal import register_router as register_personal_router
    register_personal_router(app)
    # Settings > Delete my account: /api/me/account/*.
    from .routes.account_deletion import register_router as register_account_router
    register_account_router(app)
    # Which outside AI companies this person agreed to (neo/core/ai_consent.py).
    from .routes.ai_consent import register_router as register_ai_consent_router
    register_ai_consent_router(app)
    from .routes.first_run import register_router as register_first_run_router
    register_first_run_router(app)
    # Self-modification promotion (/api/selfmod): super-admin approval of
    # Neo's own selfmod/* branches. Every gate and the rollback live in
    # tools/neo_promote.py, so they still work from a terminal when the web
    # app is the thing that broke.
    from .routes.selfmod import register_router as register_selfmod_router
    register_selfmod_router(app)
    # Neo publisher role (/api/neo/releases): super admin + publisher_enabled
    # + signing key in the vault; builds run detached via tools/neo_release.py.
    from .routes.neo_releases import register_router as register_neo_releases_router
    register_neo_releases_router(app)
    from .routes.scheduled_jobs import register_router as register_scheduled_jobs_router
    register_scheduled_jobs_router(app)
    from .routes.model_routes import register_router as register_model_routes_router
    register_model_routes_router(app)
    from .routes.bots import register_router as register_bots_router  # Bots P1: /api/labs, /api/bots (404 unless labs_bots)
    register_bots_router(app)
    from .routes.engines import register_router as register_engines_router
    register_engines_router(app)
    # Neo distribution P3: the invite-gated update feed (404 unless the org
    # setting publisher_enabled is on) and Settings > Updates on every instance.
    from .routes.neo_feed import register_router as register_neo_feed_router
    register_neo_feed_router(app)
    # Publisher relay for a fresh box's first-run setup code (same 404 gate,
    # same instance signatures; fixed template, rate-limited).
    from .routes.neo_setup_relay import register_router as register_neo_setup_relay_router
    register_neo_setup_relay_router(app)
    from .routes.neo_updates import register_router as register_neo_updates_router
    register_neo_updates_router(app)
    from .routes.apps_run import register_router as register_apps_run_router
    register_apps_run_router(app)
    # An app's OWN UI, served from the app's own hostname (never Neo's) with
    # a capability token instead of Neo's cookie. Registered LAST of the app
    # routers because it installs AppHostMiddleware, which has to sit outside
    # SessionMiddleware to take the Cookie header away on the apps host.
    from .routes.app_ui import register_router as register_app_ui_router
    register_app_ui_router(app)
    # Phase G device identity: owner-bound desktop devices, per-person shares.
    from .routes.devices import register_router as register_devices_router
    register_devices_router(app)
    # /api/access-requests — a blocked turn asks the resource OWNER, whose
    # tap grants (run-only or standing) and wakes the task.
    from .routes.access_requests import register_router as register_access_requests_router
    register_access_requests_router(app)
    from .routes.sms import register_router as register_sms_router
    register_sms_router(app)
    # /api/calls — the web-app-originated CALL: the first transport on the one
    # thread model. A call drives an ordinary web task (mint, turns, hangup)
    # using the browser's existing ears and voice, so a spoken conversation is
    # a normal thread rather than a Slack artifact. See routes/calls.py.
    from .routes.calls import register_router as register_calls_router
    register_calls_router(app)
    # /api/phone — self-serve phone numbers + SMS possession proof (PSTN auth
    # slice 2): a verified number signs in as its owner when it calls in.
    from .routes.phone import register_router as register_phone_router
    register_phone_router(app)
    # /api/pstn — the phone as a thin transport (phase 2): loopback-only,
    # Twilio-signed inbound → verified caller → the same call/task path.
    from .routes.pstn import register_router as register_pstn_router
    register_pstn_router(app)
    # Desktop-bridge + streamed-browser routes: /api/desktop/*, plus
    # /browser-session/{platform} and its WebSocket — a streamed headless
    # browser a human logs into from any device (incl. iPad) to authorize a
    # session; Neo reads the cookies out of the browser it drives. Device
    # selection is requester-scoped (owner/shares) at the choke point.
    # Registered ONCE: Phase G added a second call to this same router while
    # the original was still below, so every route was declared twice.
    from .routes.browser_session import register_router as register_browser_session_router
    register_browser_session_router(app)
    # /api/job-credentials — a detached job's own pane-only, vault-fill
    # credential, minted by detach.py with the turn token.
    from .routes.job_credentials import router as job_credentials_router
    app.include_router(job_credentials_router)
    app.include_router(clickup_router)
    register_integrations_router(app)
    # /vault — encrypted credential store (logins + cards) Neo uses inside
    # browser automations. Human-entry channel so secrets never touch chat.
    from .routes.vault import register_router as register_vault_router
    register_vault_router(app)
    # Neo Object IA (ticket web-echo-object-architecture):
    # Home / Files / Skills are first-class top-level surfaces, NOT
    # per-source tabs. Integrations stays as the credential dashboard.
    register_files_router(app)
    register_skills_router(app)
    register_home_router(app)
    # PWA: /sw.js, /offline, /push/subscribe (ticket
    # web-cross-platform-pwa-then-native). Must be mounted at the
    # FastAPI root so the service worker's default scope covers the
    # whole origin; /static can't host it for that reason.
    register_pwa_router(app)
    # Web Push /api façade (/api/push/pubkey, /api/push/subscribe) + the
    # notify_user helper the turn-completion path calls. Best-effort: no-ops
    # when pywebpush / VAPID keys are absent, so it can never break the API.
    register_push_router(app)
    # Hands-free SESSION RECORDER upload (/api/voice-sessions/*) — opt-in per
    # user (voice_debug_recording, super-admin set); storage outside the repo.
    from .routes.voice_sessions import register_router as register_voice_sessions_router
    register_voice_sessions_router(app)
    from .routes.handsfree_lease import register_router as register_handsfree_lease_router
    register_handsfree_lease_router(app)
    # Voice-loop events -> the person's subscribed apps (duck music while Neo
    # speaks). Opt-in per user (voice_media_hooks); neo/domain/voice_hooks.
    from .routes.voice_events import register_router as register_voice_events_router
    register_voice_events_router(app)
    # Hands-free FAST LANE: "jump to the voice mode task" resolved in ~1s,
    # in front of the main brain (routes/handsfree_intent).
    from .routes.handsfree_intent import register_router as register_handsfree_intent_router
    register_handsfree_intent_router(app)
    # Connection borrow-with-approval lifecycle (/api/connections/…/request-borrow,
    # /api/connections/borrow-requests[/{id}/approve|deny]).
    register_grants_router(app)
    # Sensitivity-gate approve/deny magic-link endpoints (/approve, /deny).
    register_approvals_router(app)
    # Static legal pages (/privacy, /terms) — referenced by the Teams app
    # manifest; no auth so the Teams validation fetch + crawlers can reach them.
    register_legal_router(app)
    # Public engineering blog (/blog, /blog/<slug>, feeds): no session, posts are
    # markdown files in neo/blog/posts, drafts never render.
    register_blog_router(app)
    # Public install pages for an app offered to other organisations
    # (/install/<slug>/...). No Neo session: the installer is an outside
    # admin; the flow carries its own signed state (routes/app_installs.py).
    register_app_installs_router(app)
    # App Store releases / install pin / update (session-authed, /api/app-store).
    register_app_store_router(app)
    # Public website endpoints (/api/site/form/<slug>, the world-tour tile
    # proxy). Unauthenticated by design; abuse is contained (recipients come
    # from the admin-only ``site_forms`` org key, honeypot, per-IP rate limit).
    # An install with no ``site_forms`` has no forms at all. The try/except
    # keeps a release that leaves the module out booting.
    try:
        from .routes.site import register_router as register_site_router
    except ModuleNotFoundError as e:
        if e.name != "neo.web.routes.site":
            raise
    else:
        register_site_router(app)
    # Old /static/<dir>/ URLs of org sites that moved to runtime apps: a 301
    # driven by the ``legacy_static_redirects`` org key (unset = plain 404).
    from .routes.legacy_static import register_router as register_legacy_static_router
    register_legacy_static_router(app)
    # Microsoft Teams Bot Framework webhook (/api/teams/messages). Inbound
    # tokens are RS256-verified against the Bot Framework JWKS (see teams.py);
    # creds (TEAMS_BOT_APP_ID/PASSWORD) live in the env file.
    register_teams_router(app)
    # Desktop installers, filled with THIS server's origin (W4 domain work).
    from .routes.desktop_install import register_router as register_desktop_install_router
    register_desktop_install_router(app)
    # iMessage bridge (/api/desktop/imessage/*) — the desktop app on the owner's
    # Mac relays Messages.app traffic here; auth is the paired-device token.
    from .routes.imessage import register_router as register_imessage_router
    register_imessage_router(app)

    # Friendly 404: a stray/old URL (e.g. /skills.json) otherwise returns
    # raw `{"detail":"Not Found"}`, which reads as a crashed site on mobile
    # (and Safari even offers to "download" the JSON body). Serve a themed
    # HTML page to browsers; keep the JSON body for API/fetch clients so
    # nothing programmatic changes.
    from neo.core.deleted_accounts import AccountDeleted
    from neo.core.removed_members import MemberRemoved

    @app.exception_handler(AccountDeleted)
    async def _account_deleted_handler(request: Request, exc: AccountDeleted):
        """A sign-in by somebody who deleted their own account, whichever way
        it came: refused in words, never a crash page."""
        if "text/html" in request.headers.get("accept", ""):
            return app.state.templates.TemplateResponse(
                request, "forbidden.html", {"email": "", "provider": ""},
                status_code=403)
        return JSONResponse({"error": "account_deleted", "detail": str(exc)},
                            status_code=403)

    @app.exception_handler(MemberRemoved)
    async def _member_removed_handler(request: Request, exc: MemberRemoved):
        """A sign-in by somebody an admin removed, whichever way it came."""
        if "text/html" in request.headers.get("accept", ""):
            return app.state.templates.TemplateResponse(
                request, "forbidden.html", {"email": "", "provider": ""},
                status_code=403)
        return JSONResponse({"error": "member_removed", "detail": str(exc)},
                            status_code=403)

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
        if exc.status_code == 404 and "text/html" in request.headers.get("accept", ""):
            return app.state.templates.TemplateResponse(
                request,
                "not_found.html",
                {"path": request.url.path},
                status_code=404,
            )
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    # Background reconciliation: instant dual-write (Slack<->web) is fragile —
    # a restart can kill an in-flight run, a Slack post can transiently fail —
    # so a periodic pass pulls each recently-active Slack thread and backfills
    # any turns the web thread is missing. Belt-and-suspenders to the live
    # mirror; best-effort, never blocks request handling.
    @app.on_event("startup")
    async def _start_reconciler():
        import asyncio
        import logging

        rlog = logging.getLogger("neo.web.reconcile")
        if is_web_standby():
            rlog.info("cutover standby: reconcile/reaper loop left to the primary")
            return

        async def _loop():
            import time as _t

            from . import account_deletion as _account_deletion
            from . import owner_handover as _owner_handover
            from neo.core import voice_sessions as _voice_sessions
            from . import task_lifecycle
            from .reconcile import reconcile_active
            from .routes.tasks import (
                RESTART_RECOVERY_LIMIT,
                RESTART_RECOVERY_MAX_ATTEMPTS,
                RESTART_RECOVERY_WINDOW_SECS,
                reap_unanswered_web_runs,
                poll_email_reply_watches,
                poll_teams_approvals,
                poll_slack_group_approvals,
                poll_teams_trash_reactions,
                poll_scheduled_sends,
                tell_interrupted_posts,
                poll_reminders,
                poll_continuations,
                poll_self_driving,
                poll_self_driving_commits,
                poll_auto_ship_promotions,
                heartbeat_progress,
            )

            # Small initial delay so startup/boot isn't competing with it.
            # On boot, recover EVERY web run the restart we just came back
            # from killed mid-flight.
            #
            # This used to call the steady-state reaper with its steady-state
            # defaults, and all three of them were wrong for a restart
            # ("every time a card gets promoted, all the
            # workers in running tasks die"):
            #   * limit=2 — a promotion that killed six turns brought two
            #     back and left four for later ticks;
            #   * min_age_secs=60 — a turn killed moments before the deploy
            #     was "too young" to be dead, though we had just watched the
            #     process table get wiped;
            #   * the 300s recent-pending guard excluded precisely the
            #     freshest victims, so the person whose turn died closest to
            #     the restart waited longest for it.
            # Liveness is still ground truth below (procfs + the session
            # heartbeat, both fail-closed), so none of this can stack a
            # second worker onto a turn that really is still running.
            await asyncio.sleep(20)
            try:
                n = await asyncio.to_thread(
                    reap_unanswered_web_runs, app,
                    min_age_secs=0,
                    max_age_secs=RESTART_RECOVERY_WINDOW_SECS,
                    limit=RESTART_RECOVERY_LIMIT,
                    skip_recent_pending_secs=0,
                    max_redispatch=RESTART_RECOVERY_MAX_ATTEMPTS,
                    reason="restart recovery",
                )
                if n:
                    rlog.info("startup reaper: restarted %d turn(s) the last "
                              "restart killed", n)
            except Exception as e:
                rlog.warning("startup reaper failed: %s", e)
            # A social post or a video the restart cut off: the thread says so.
            try:
                await asyncio.to_thread(tell_interrupted_posts, app)
            except Exception as e:
                rlog.warning("startup interrupted posts failed: %s", e)
            # Catch 🗑️ trash reactions missed while restarting (Teams pushes
            # reaction events only live, so a react during a deploy is dropped).
            try:
                d = await asyncio.to_thread(poll_teams_trash_reactions, app)
                if d:
                    rlog.info("startup teams-trash: reconciled %d thread delete(s)", d)
            except Exception as e:
                rlog.warning("startup teams-trash failed: %s", e)

            await asyncio.sleep(25)
            while True:
                from .looptiming import PassTimer
                _pt = PassTimer()
                # Two that must not wait for the rest of the pass to go well:
                # an expired recording goes when it is due (once an hour), and
                # a main owner hand-over a restart cut short is settled.
                try:
                    gone = await _pt.run(_voice_sessions.maybe_purge)
                    if gone:
                        rlog.info("voice recordings: removed %d expired", gone)
                    if await _pt.run(_owner_handover.resume, app.state.store):
                        rlog.info("main owner hand-over: finished or undone")
                except Exception as e:  # noqa: BLE001
                    rlog.warning("recordings/hand-over sweep failed: %s", e)
                try:
                    summary = await _pt.run(
                        reconcile_active, app.state.store,
                        since_secs=3600, max_tasks=60,
                    )
                    _pt.note("reconcile_active", tasks=summary.get("tasks", 0),
                             rows=summary.get("rows_read", 0))
                    if summary.get("appended"):
                        rlog.info("reconcile pass: %s", summary)
                    # Also catch web runs that died between deploys.
                    n = await _pt.run(reap_unanswered_web_runs, app)
                    if n:
                        rlog.info("reaper: re-dispatched %d unanswered web run(s)", n)
                    # Email-reply watches: a reply to a sent thread triggers an
                    # Neo follow-up (summarize + draft) on the originating task.
                    f = await _pt.run(poll_email_reply_watches, app)
                    if f:
                        rlog.info("reply-watch: dispatched %d follow-up(s)", f)
                    # Post Teams send/act replies the owner has approved.
                    tp = await _pt.run(poll_teams_approvals, app)
                    if tp:
                        rlog.info("teams-approvals: posted %d approved reply(ies)", tp)
                    # …and the same for a held post to a Slack CHANNEL (D2/S3).
                    sp = await _pt.run(poll_slack_group_approvals, app)
                    if sp:
                        rlog.info("slack-approvals: posted %d approved reply(ies)", sp)
                    # Catch trash reactions missed during a restart.
                    td = await _pt.run(poll_teams_trash_reactions, app)
                    if td:
                        rlog.info("teams-trash: reconciled %d thread delete(s)", td)
                    # Fire any scheduled draft sends whose time has arrived.
                    ss = await _pt.run(poll_scheduled_sends, app)
                    if ss:
                        rlog.info("scheduled-sends: fired %d", ss)
                    # Reminders whose wall clock has arrived (one-off + repeat).
                    rm = await _pt.run(poll_reminders, app)
                    if rm:
                        rlog.info("reminders: fired %d", rm)
                    # Task continuations: wake answered threads whose detached
                    # background work finished (or whose deadline passed).
                    ct = await _pt.run(poll_continuations, app)
                    if ct:
                        rlog.info("continuations: fired %d", ct)
                    # Access requests: wake tasks whose owner decided, post
                    # refusals, and revoke expired run-only grants.
                    try:
                        from .routes.access_requests import poll_access_requests
                        ar = await _pt.run(poll_access_requests, app)
                        if any(ar.values()):
                            rlog.info("access requests: %s", ar)
                    except Exception as e:  # noqa: BLE001
                        rlog.warning("access requests sweep failed: %s", e)
                    # Text Neo: advance the SMS setup (approved quote ->
                    # Twilio registration -> carrier review -> live). One
                    # SELECT when idle; never spends without the pinned tap.
                    try:
                        from .routes.sms import poll_sms_setup
                        smst = await _pt.run(poll_sms_setup, app)
                        if smst and smst not in ("idle", "needs_registration"):
                            rlog.debug("sms setup: %s", smst)
                    except Exception as e:  # noqa: BLE001
                        rlog.warning("sms setup tick failed: %s", e)
                    # Self-driving threads: park the next suggested reply as
                    # an approval card on every armed thread whose interval
                    # has come round. Drafts only — never a send.
                    sd = await _pt.run(poll_self_driving, app)
                    if sd:
                        rlog.info("self-driving: parked %d draft(s)", sd)
                    # Full Autopilot's auto-approve-commits: ship this
                    # thread's own pending selfmod card without a tap, on
                    # threads that opted in. Separate pass so a slow or
                    # refused approval never blocks the suggestion sweep
                    # above.
                    sc = await _pt.run(poll_self_driving_commits, app)
                    if sc:
                        rlog.info("self-driving: auto-approved %d commit(s)", sc)
                    # Settings → "Auto-ship my promotions" (super admin only):
                    # the same approval, keyed on the PERSON instead of a
                    # thread's wheel — every open card in threads they own.
                    asp = await _pt.run(poll_auto_ship_promotions, app)
                    if asp:
                        rlog.info("auto-ship: approved %d promotion(s)", asp)
                    # Settings > Releases > Schedule: the release train
                    # (cut a beta on the cadence, stable after the soak).
                    # Self-throttled to one pass every 5 minutes.
                    from neo.release import auto_release as _ar
                    arr = await _pt.run(_ar.tick, app.state.store)
                    if arr:
                        rlog.info("auto-release: %s", arr)
                    # Long-running turns narrate progress every ~5 min.
                    hp = await _pt.run(heartbeat_progress, app)
                    if hp:
                        rlog.info("progress-heartbeat: appended %d note(s)", hp)
                    # A deleted account whose clean-up was cut short by a
                    # restart carries on; finished ones get a second pass.
                    ad = await _pt.run(_account_deletion.resume, app.state.store)
                    if ad:
                        rlog.info("account-deletion: continued %d", ad)
                    # The Deleted bin empties itself: anything soft-deleted
                    # more than 30 days ago is hard-deleted here, workspace
                    # and all. Self-throttled to one pass an hour — a sweep
                    # over a bin that is almost always empty has no business
                    # running every 90 seconds.
                    now = _t.time()
                    if now - getattr(app.state, "_last_purge_sweep", 0.0) > 3600:
                        app.state._last_purge_sweep = now
                        # The same promise for a sign-in somebody disconnected.
                        # First, so a bin that fails cannot hold it up.
                        from neo.core import integrations_registry as _reg
                        old = await _pt.run(_reg.purge_disconnected)
                        if old:
                            rlog.info("auto-purge: deleted %d kept sign-in "
                                      "file(s)", old)
                        gone = await _pt.run(
                            task_lifecycle.purge_expired, app.state.store)
                        if gone:
                            rlog.info("auto-purge: hard-deleted %d expired "
                                      "task(s): %s", len(gone), gone)
                except Exception as e:  # never let the loop die
                    rlog.warning("reconcile pass failed: %s", e)
                finally:
                    _pt.report(rlog)
                await asyncio.sleep(90)

        app.state._reconcile_task = asyncio.create_task(_loop())

    # Automations: poll the meeting cache every 15 min and turn net-new meetings into
    # Neo tasks (recap + follow-ups + suggested actions), dated to the meeting
    # time. Idempotent — meetings already processed are skipped. Runs the brain
    # AS THE SERVICE USER in a subprocess (same reason as the web/Teams
    # workers: the SDK/CLI brain needs that user's home + PATH and won't run
    # as root).
    @app.on_event("startup")
    async def _start_automations():
        import asyncio
        import logging
        import os
        import subprocess
        import sys

        alog = logging.getLogger("neo.web.automations")
        if is_web_standby():
            alog.info("cutover standby: automations loop left to the primary")
            return

        def _poll_once() -> None:
            drop_kwargs: dict = {}
            try:
                import pwd

                pw = pwd.getpwnam(_neo_paths.service_user())
                drop_kwargs = {"user": pw.pw_uid, "group": pw.pw_gid}
            except (KeyError, ImportError):
                pass
            # These spawns write stdout/stderr to data/automations.log, i.e. a
            # FILE, so CPython block-buffers them and nothing appears until the
            # process exits. Once, that made a perfectly healthy
            # meetings pass look like a hang for 20 minutes: the log showed
            # only older, already-exited runs, so a live pass doing prep work
            # was indistinguishable from a wedged one. Unbuffered costs
            # nothing here and makes the log a live view.
            try:
                logf = open(_neo_paths.runtime_log("automations.log"), "a")
            except OSError:
                logf = subprocess.DEVNULL
            # A separate Popen per pass on purpose — a stuck walker for one
            # app must not stop the meeting poll, and none spends a model
            # token. `apps` runs each record's OWN script in the sandbox on
            # the cadence its record declares. `spend` republishes the part
            # of the spend monitor that no API can answer (seat spend and
            # per-thread attribution) — it is here, rather than in a unit of
            # its own, because this loop already survives a reboot and is
            # watched by the stall watchdog.
            for mode in AUTOMATION_TICK_MODES:
                env, drop = automation_spawn_env(mode, os.environ)
                subprocess.Popen(
                    [sys.executable, "-m", "neo.web.automations", mode],
                    cwd=_REPO_DIR,
                    env=env,
                    start_new_session=True,
                    stdout=logf,
                    stderr=logf,
                    **(drop_kwargs if drop else {}),
                )

        async def _loop():
            await asyncio.sleep(120)  # let boot settle
            while True:
                try:
                    await asyncio.to_thread(_poll_once)
                except Exception as e:  # never let the loop die
                    alog.warning("automations poll spawn failed: %s", e)
                await asyncio.sleep(900)  # every 15 min

        app.state._automations_task = asyncio.create_task(_loop())

    # ------------------------------------------------------------------
    # Event-loop stall watchdog -- the ONLY thing that recovers a hang.
    # ------------------------------------------------------------------
    # Neo's prod outages are hangs, not crashes. `Restart=always` fires only
    # when a process EXITS, and WatchdogSec is unset, so a wedged-but-alive
    # server is invisible to systemd: once, it sat locked out for 3.5h
    # with NRestarts=0, and once, the app stopped answering even on
    # loopback (25s timeouts) while systemd still reported it active. Both
    # needed a human to notice and restart by hand.
    #
    # So the server watches ITSELF, the same way neo/channels/slack/bot.py already
    # watches its websocket: an async beat stamps a monotonic timestamp on the
    # event loop, and a plain daemon THREAD -- deliberately not on the loop,
    # because a stalled loop cannot check itself -- exits the process if the
    # beat goes stale. systemd's Restart=always then does what it is for.
    #
    # os._exit is correct here, not sys.exit or a graceful shutdown: the loop
    # is wedged, so anything that needs it (lifespan shutdown, atexit) would
    # wedge too. Losing in-flight requests is the point -- they are already
    # lost, and the workers own the durable state.
    _WATCHDOG_STALL_SECS = int(os.environ.get("VULCAN_WATCHDOG_STALL_SECS", "120"))

    @app.on_event("startup")
    async def _size_the_thread_pool() -> None:  # noqa: D401
        # Every ``await asyncio.to_thread(...)`` in this process — the send
        # path's router and approval checks, the Home tiles, the inbox
        # fetch — shares ONE default executor, and on this 8-core box that
        # was 12 threads. Once, a handful of hung Graph fetches (dead
        # tokens, 60s each) filled it and every send sat in its queue until
        # the composer gave up at 30s, with the CPU idle. Idle threads cost
        # nothing; a pool a few stuck fetches cannot fill is the point.
        from concurrent.futures import ThreadPoolExecutor
        n = _thread_pool_size()
        asyncio.get_running_loop().set_default_executor(
            ThreadPoolExecutor(max_workers=n, thread_name_prefix="web-pool"))
        # Sync ``def`` routes and Starlette's run_in_threadpool do NOT use that
        # executor: they take a token from anyio's per-loop limiter, fixed at
        # 40. At one point ~40 icon requests held all 40 and
        # /api/tasks, /messages and /notifications queued behind them for
        # seconds. Same width as the executor; per-loop, so set it here.
        import anyio.to_thread
        anyio.to_thread.current_default_thread_limiter().total_tokens = n
        app.state.thread_pool_size = n
        logging.getLogger("neo.web.pool").info(
            "default thread pool and anyio limiter sized to %d", n)

    @app.on_event("startup")
    async def _seed_shipped_app_records() -> None:  # noqa: D401
        # Shipped app records (neo/domain/app_records/*.json, e.g. Slack's
        # OAuth connection) become org_apps rows: idempotent, never raises,
        # off the loop (SQLite). get_integration also seeds lazily on a miss.
        import asyncio as _aio

        from neo.domain import app_seed as _seed
        res = await _aio.to_thread(_seed.ensure)
        logging.getLogger("neo.web.app_seed").info("app records seeded: %s", res)

    @app.on_event("startup")
    async def _start_stream_canary() -> None:  # noqa: D401
        # Device stream canary: every 10 min, count real
        # screencast frames from each online bridge device on a scratch tab
        # and bell the super admins when one is online but streams 0 frames.
        # In-process because the CDP relay to each desktop lives here.
        if is_web_standby():
            return
        from neo.web import pane_stream_canary as _canary
        app.state._stream_canary_task = asyncio.create_task(
            _canary.loop(app.state.store))

    @app.on_event("startup")
    async def _start_os_patch_watch_hook() -> None:  # noqa: D401
        if is_web_standby():
            return
        _start_os_patch_watch(app)
        _start_os_maint_scheduler(app)

    @app.on_event("startup")
    async def _start_app_run_cleanup() -> None:  # noqa: D401
        # Close, and in time delete, what app runs left on disk. Its own
        # thread: startup neither waits for it nor fails with it.
        if is_web_standby() or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        try:
            from neo.domain import app_run_cleanup, app_runner
            app.state._app_run_cleanup_stop = app_run_cleanup.start(app_runner.RUNS_ROOT)
        except Exception:  # noqa: BLE001
            logging.getLogger("neo.web.app").warning(
                "app run cleanup did not start", exc_info=True)

    @app.on_event("startup")
    async def _list_past_use() -> None:  # noqa: D401
        # The first start that asks owners first lists who used a shared
        # sign-in without a yes. One look at the database after that.
        if is_web_standby() or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        from neo.core import past_use
        app.state._past_use_task = asyncio.create_task(
            asyncio.to_thread(past_use.at_startup, app.state.store))

    @app.on_event("startup")
    async def _repair_git_ownership() -> None:  # noqa: D401
        # Self-heal the checkout's .git ownership: this process
        # runs as root, and a root git leaves root-owned .git/objects/<xx>
        # dirs that make every later echo-run git write fail. Hands them back
        # to the checkout owner; a no-op unprivileged; never raises.
        from neo.web.routes import selfmod as _selfmod
        await asyncio.to_thread(_selfmod.repair_git_ownership_at_startup)

    @app.on_event("startup")
    async def _repair_vault_acls() -> None:  # noqa: D401
        # Self-heal the per-user credential vault ACLs: this
        # process runs as root; turns run as the service account and need
        # rX down users/<email>/ to read the requester's own tokens. A
        # no-op when already correct or when running unprivileged.
        from neo.core import vault_acl
        await asyncio.to_thread(vault_acl.repair_at_startup)

    @app.on_event("startup")
    async def _start_stall_watchdog() -> None:  # noqa: D401
        if _WATCHDOG_STALL_SECS <= 0:
            wlog = logging.getLogger("neo.web.watchdog")
            wlog.warning("stall watchdog DISABLED (VULCAN_WATCHDOG_STALL_SECS<=0)")
            return
        import threading as _th

        wlog = logging.getLogger("neo.web.watchdog")
        beat = {"t": time.monotonic()}
        app.state._loop_beat = beat
        # Set by a CLEAN lifespan shutdown. A loop that runs its shutdown
        # handlers is not wedged, so the sentry stands down instead of
        # os._exit-ing whatever process outlives the app (a test run that
        # opened a TestClient was killed ~120s after the client closed).
        stand_down = _th.Event()
        # ONE SENTRY PER APP. A second lifespan on the same app (two nested
        # TestClients, test_tts_stream.py) used to overwrite this handle, so
        # shutdown set only the newest Event and the first sentry was orphaned:
        # its loop was gone, its beat went stale, and ~120s later it os._exit-ed
        # the whole pytest run at 98% with no summary.
        # The newer startup owns the app now; stand the older sentry down.
        prev = getattr(app.state, "_watchdog_stand_down", None)
        if prev is not None:
            prev.set()
        app.state._watchdog_stand_down = stand_down

        async def _beater() -> None:
            while True:
                beat["t"] = time.monotonic()
                await asyncio.sleep(5)

        sampler = _LoopSampler()
        app.state.loop_sampler = sampler
        main_ident = _th.main_thread().ident
        tick = _LOOP_SAMPLE_SECS if _LOOP_SAMPLE_SECS > 0 else 10.0

        def _sentry() -> None:
            # Generous grace on boot: first-connection schema migration and
            # SDK warmup legitimately block the loop for a while.
            if stand_down.wait(_WATCHDOG_STALL_SECS):
                return
            ticks = 0
            while True:
                if stand_down.is_set():
                    return
                if _LOOP_SAMPLE_SECS > 0:
                    try:
                        sampler.record(sys._current_frames().get(main_ident))
                    except Exception:  # noqa: BLE001 — a sample is never worth a crash
                        pass
                    ticks += 1
                    if ticks % 60 == 0:
                        snap = sampler.snapshot()
                        hottest = "; ".join(f"{h['where']} x{h['n']}" for h in snap["loop_hot"][:3])
                        if (snap["loop_busy_pct"] or 0) >= 50:
                            wlog.warning(
                                "event loop busy %s%% of the last %d samples; hottest: %s",
                                snap["loop_busy_pct"], snap["loop_samples"], hottest,
                            )
                        if (snap["loop_busy_pct"] or 0) >= OPS_ALERT_BUSY_PCT:
                            _ops_alert(app, "loop_busy",
                                       f"The web app's event loop has been busy {snap['loop_busy_pct']}% "
                                       f"of the last {snap['loop_samples']} seconds. Hottest: {hottest or 'n/a'}.")
                        slow = getattr(app.state, "slow_requests", None)
                        if slow is not None:
                            sr = slow.snapshot()["slow_requests_5m"]
                            if sr["n"] >= OPS_ALERT_SLOW_N:
                                worst = ", ".join(f"{t['path']} x{t['n']} (max {t['max_ms']}ms)" for t in sr["top"][:3])
                                _ops_alert(app, "slow_requests",
                                           f"{sr['n']} requests over {int(sr['threshold_ms'])}ms in the last five minutes: {worst}.")
                stalled = time.monotonic() - beat["t"]
                if stalled > _WATCHDOG_STALL_SECS:
                    wlog.error(
                        "event loop stalled for %.0fs (>%ss) — exiting for "
                        "systemd restart", stalled, _WATCHDOG_STALL_SECS,
                    )
                    try:  # name the blocker — the loop cannot report itself
                        wlog.error("main thread was here:\n%s", _main_thread_stack())
                    except Exception:  # noqa: BLE001 — never delay the exit
                        pass
                    try:  # give journald a chance to flush before _exit
                        for h in logging.getLogger().handlers:
                            h.flush()
                    except Exception:  # noqa: BLE001
                        pass
                    os._exit(1)
                if stand_down.wait(tick):
                    return

        app.state._loop_beat_task = asyncio.create_task(_beater())
        _sentry_th = _th.Thread(target=_sentry, daemon=True, name="stall-watchdog")
        _STALL_SENTRIES[:] = [x for x in _STALL_SENTRIES if x[1].is_alive()]
        _STALL_SENTRIES.append((stand_down, _sentry_th))
        _sentry_th.start()
        wlog.info("stall watchdog armed (threshold %ss)", _WATCHDOG_STALL_SECS)

    @app.on_event("shutdown")
    async def _stand_down_stall_watchdog() -> None:  # noqa: D401
        ev = getattr(app.state, "_watchdog_stand_down", None)
        if ev is not None:
            ev.set()

    def _healthz_detailed(request: Request) -> bool:
        """Full /healthz detail: a direct loopback call, or a signed-in
        admin. Anything through the proxy without a session gets liveness."""
        try:
            from neo.web.turn_auth import is_loopback
            if is_loopback(request.scope):
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            user = request.session.get("user") if "session" in request.scope else None
            email = (user.get("email") or "").strip().lower() if isinstance(user, dict) else ""
            if not email:
                return False
            row = app.state.store.get_user(email)
            role = str((row or {}).get("role") or "").lower()
            return role in ("super_admin", "owner", "admin")
        except Exception:  # noqa: BLE001
            return False

    @app.get("/healthz")
    def healthz(request: Request):
        """Unauthenticated liveness probe: is the loop beating, and can we
        actually round-trip the database? Deliberately cheap enough to poll.
        The public answer is ``{ok, loop_stalled_secs, db_ok, db_ms}`` only;
        the rest is for loopback or a signed-in admin (_healthz_detailed).

        ``loop_busy_pct`` is the sentry's sample of the main thread over the
        last five minutes; the frames behind it (``loop_hot``) are listed only
        for a direct loopback call — nginx stamps X-Forwarded-For on every
        request it proxies, so the public probe stays numbers only."""
        beat = getattr(app.state, "_loop_beat", None)
        stalled = None if beat is None else round(time.monotonic() - beat["t"], 1)
        db_ok, db_ms = False, None
        try:
            t0 = time.monotonic()
            store = app.state.store
            base = store._base if hasattr(store, "_base") else store
            with base._conn() as c:
                c.execute("SELECT 1").fetchone()
            db_ms = round((time.monotonic() - t0) * 1000, 1)
            db_ok = True
        except Exception as e:  # noqa: BLE001
            logging.getLogger("neo.web.watchdog").warning("healthz db probe: %r", e)
        ok = db_ok and (stalled is None or stalled < _WATCHDOG_STALL_SECS)
        # The public probe is liveness ONLY. Model
        # spend, slow request PATHS, disk, fds and scope counts are for the
        # box itself (every ops tool probes 127.0.0.1 with no forwarded
        # header: neo_diag.sh, neo_promote.py, neo_update) or a signed-in
        # admin. Status code and the four core fields are identical for all.
        if not _healthz_detailed(request):
            return JSONResponse(
                {"ok": ok, "loop_stalled_secs": stalled, "db_ok": db_ok,
                 "db_ms": db_ms},
                status_code=200 if ok else 503,
            )
        # Open file descriptors and live threads, REPORTED not gated. The
        # outage was "unable to open database file" under a
        # thread fan-out, and nothing on the box could say how many fds the
        # web process held (it runs as root; echo cannot read its /proc).
        try:
            import os as _os, threading as _th
            fds_open = len(_os.listdir("/proc/self/fd"))
            thread_count = _th.active_count()
        except Exception:  # noqa: BLE001
            fds_open, thread_count = None, None
        # Disk is REPORTED, not gated: a full disk kills Neo's shell long
        # before it kills the web app (88 MB free, ENOSPC on every
        # turn, nothing said so), but a 503 here would make the promotion
        # engine roll back healthy code. Low disk is the monitor's alert.
        disk: dict = {}
        try:
            import shutil as _sh
            _u = _sh.disk_usage("/")
            _free_gb = round(_u.free / 1e9, 2)
            _pct = round(100.0 * _u.free / _u.total, 1) if _u.total else 0.0
            disk = {"disk_free_gb": _free_gb, "disk_pct_free": _pct,
                    "disk_low": bool(_pct < 10 or _free_gb < 3)}
            if disk["disk_low"]:
                logging.getLogger("neo.web.watchdog").warning(
                    "LOW DISK: %s GB free (%s%%)", _free_gb, _pct)
        except Exception:  # noqa: BLE001
            disk = {}
        # Tenant-scope violations in the last 24h, REPORTED not gated — same
        # reasoning as disk. Under ECHO_SCOPE_ENFORCE=raise the only healthy
        # value is 0, but a 503 here would make the promotion engine roll back
        # code that is merely reporting a pre-existing call site. This number
        # exists because the violation used to live only in the journal, which
        # the service user cannot read: the soak has to be checkable from the
        # product.
        scope: dict = {}
        try:
            _st = app.state.store
            _base = _st._base if hasattr(_st, "_base") else _st
            scope = {"scope_violations_24h": _base.count_scope_violations(
                since=int(time.time()) - 86400)}
        except Exception:  # noqa: BLE001
            scope = {}
        latency: dict = {}
        try:
            _st = app.state.store
            _base = _st._base if hasattr(_st, "_base") else _st
            latency = {"turn_latency": _base.turn_latency_summary()}
        except Exception:  # noqa: BLE001
            latency = {}
        # Model spend in the last 24h (E4.1), REPORTED not gated: a dashboard
        # number, so the probe stays the one place to see "what is Neo
        # spending right now" without signing in.
        spend: dict = {}
        try:
            _st = app.state.store
            _base = _st._base if hasattr(_st, "_base") else _st
            _s = _base.model_spend_summary(since=int(time.time()) - 86400)
            spend = {"model_spend_24h": {
                "usd": _s["usd"], "calls": _s["calls"],
                "unpriced_calls": _s["unpriced_calls"],
                "by_engine": {r["key"]: r["usd"] for r in _s["by_engine"]},
            }}
        except Exception:  # noqa: BLE001
            spend = {}
        loop: dict = {}
        sampler = getattr(app.state, "loop_sampler", None)
        if sampler is not None:
            direct = not request.headers.get("x-forwarded-for")
            loop = sampler.snapshot(hot=direct)
        slow_rec = getattr(app.state, "slow_requests", None)
        if slow_rec is not None:
            loop.update(slow_rec.snapshot())
        return JSONResponse(
            {"ok": ok, "loop_stalled_secs": stalled, "db_ok": db_ok,
            "fds_open": fds_open, "threads": thread_count,
             "db_ms": db_ms, **loop, **disk, **scope, **latency, **spend},
            status_code=200 if ok else 503,
        )

    # OUTERMOST (added last): sees the final header set every other
    # middleware produced, and keeps it inside nginx's default 4 KB proxy
    # buffer so an oversize cookie can never 502 a response.
    from .header_budget import HeaderBudgetMiddleware
    app.add_middleware(HeaderBudgetMiddleware, session_cookie="vulcan_session")

    return app
