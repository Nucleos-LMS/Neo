#!/usr/bin/env python3
"""Multi-user end-to-end gate: four synthetic people, one isolated Neo.

WHY. Cross-user mistakes (one person's turns run inside another person's
session, a connect card ringing the task owner's bell for a member's
connection, a Connect sheet that hides apps past the first page, a member's
detached job that never starts) can each pass every unit test,
because every test signs in as ONE user. This harness signs in FOUR at once
and checks each one sees, and is served as, only themselves.

WHAT IT BOOTS (nothing shared with a live box):

* a temp state DB, workspace base, credentials dir and HOME;
* the real web app (``neo.web.app.create_app``) on a free loopback port, with
  the built SPA mounted at ``/app``;
* the real session worker (``SessionWorker`` + ``SessionManager``) on a temp
  socket. Only the MODEL is replaced: a scripted client that answers with the
  principal its session was built for (from its NEO_TURN_TOKEN) and the person
  its prompt names. Every other step (composer route, worker, session
  identity, reply delivery, cards, notifications) is product code;
* Playwright: one browser CONTEXT per person, signed in through
  ``/auth/dev-login``, driven concurrently.

Personas are synthetic (``*@example.test``). Never put a real person, address
or org domain in this file: the promotion gate refuses org data in tests.

Outbound is captured, never sent: Graph ``_http_request`` and Slack
``api_call`` are recorders, the send guard passes only while they are
installed, and DNS resolves loopback only. ``crontab`` is a fake on PATH.

Exit: 0 every case passed, 1 a case failed, 3 the run could not start (no
SPA, no Chromium). ``--json`` writes ``{ok, cases:[{name,status,detail,
evidence}], seconds, cost_usd, profiles}`` -- the shape neo_promote reads.

    python tools/e2e/tests/multiuser_e2e.py --repo <tree> --spa <dist> \\
        --json /tmp/mu.json
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

HARNESS_ROOT = Path(__file__).resolve().parents[3]

DOMAIN = "example.test"


@dataclass(frozen=True)
class Persona:
    key: str
    email: str
    name: str
    role: str

    @property
    def first(self) -> str:
        return self.name.split()[0]


OWNER = Persona("owner", f"owner@{DOMAIN}", "Olive Owner", "super_admin")
MEMBER_A = Persona("member-a", f"member-a@{DOMAIN}", "Mara Membera", "member")
MEMBER_B = Persona("member-b", f"member-b@{DOMAIN}", "Ben Memberb", "member")
GUEST = Persona("guest", f"guest@{DOMAIN}", "Gus Guest", "guest")
PERSONAS = (OWNER, MEMBER_A, MEMBER_B, GUEST)
BY_EMAIL = {p.email: p for p in PERSONAS}

ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1", ""}
REPLY_TAG = "mu-e2e"
CONNECT_ASK = "please connect my calendar account"

# What each case guards. Reported next to a FAIL so a red row explains itself.
KNOWN_BUGS = {
    "connections_isolation": "a sign-in token (identity scopes only) must never "
                             "count as a connected data account "
                             "(fix: connection slots)",
    "shared_thread_identity": "a member's turn in a shared thread must run as, "
                              "and be answered to, that member (fix: session identity)",
    "card_audience": "a member's own connect/approval card must ring "
                     "that member's bell, not the task owner's (fix: card audience)",
    "apps_catalog_full": "every app in the Connect catalog must be "
                         "reachable, however long the list is (fix: catalog paging)",
    "guest_scope": "a guest's turn in a shared thread must be addressed to "
                   "the guest, not the task owner (fix: addressee)",
}


class E2EUnavailable(RuntimeError):
    """The run cannot start (no SPA, no browser)."""


class CaseFail(AssertionError):
    def __init__(self, msg: str, evidence: Optional[dict] = None):
        super().__init__(msg)
        self.evidence = evidence or {}


# ---------------------------------------------------------------------------
# Capture (nothing leaves the box)
# ---------------------------------------------------------------------------
@dataclass
class Capture:
    graph: list[dict] = field(default_factory=list)
    slack: list[dict] = field(default_factory=list)
    net_violations: list[str] = field(default_factory=list)
    brain: list[dict] = field(default_factory=list)
    legacy_spawns: list[int] = field(default_factory=list)
    beacons: list[dict] = field(default_factory=list)
    pane_inputs: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)


CAP = Capture()


def _install_dns_guard() -> None:
    real = socket.getaddrinfo

    def guarded(host, *a, **kw):
        h = (host.decode() if isinstance(host, bytes) else str(host or "")).lower()
        if h in ALLOWED_HOSTS or h.endswith(".localhost"):
            return real(host, *a, **kw)
        with CAP.lock:
            CAP.net_violations.append(h)
        raise socket.gaierror(f"mu-e2e: network to {h!r} is blocked (loopback only)")

    guarded._e2e = True  # type: ignore[attr-defined]
    socket.getaddrinfo = guarded


def _install_graph_capture() -> None:
    from neo.domain.email_app import AppOnlyGraphClient

    class _Resp:
        status_code = 202
        text = ""
        headers: dict = {}

        def json(self):
            return {}

    def http(self, method, url, *, data=None, json_body=None, headers=None):
        with CAP.lock:
            CAP.graph.append({"method": method, "url": url, "json": json_body})
        return _Resp()

    AppOnlyGraphClient._http_request = http


def _install_slack_capture() -> None:
    from slack_sdk.web.base_client import BaseClient
    from slack_sdk.web.slack_response import SlackResponse

    def api_call(self, api_method, *, http_verb="POST", files=None, data=None,
                 params=None, json=None, headers=None, auth=None):  # noqa: A002
        with CAP.lock:
            CAP.slack.append({"method": api_method})
        return SlackResponse(client=self, http_verb=http_verb,
                             api_url=f"https://slack.invalid/api/{api_method}",
                             req_args={}, data={"ok": True, "ts": "1.0"},
                             headers={}, status_code=200)

    BaseClient.api_call = api_call


def _install_send_gate() -> None:
    """env_guard refuses sends off prod; the transports here are recorders,
    so keep refusing -- nothing in this run is meant to send anything."""
    return None


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------
_DROP_ENV_PREFIXES = ("MICROSOFT_", "TWILIO_", "ELEVENLABS_", "DEEPGRAM_", "GOOGLE_",
                      "GRAPH_", "O365_", "SMTP_", "SENDGRID_", "BUFFER_", "EASYPOST_",
                      "SLACK_")
_DROP_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "ECHO_ALLOW_TEST_SEND", "NEO_ALLOW_TEST_SEND",
             "NEO_TURN_TOKEN", "ECHO_TURN_TOKEN", "ECHO_TURN_STORE_URL",
             "NEO_TURN_STORE_URL", "NEO_DM_CHANNEL", "ECHO_OWNER_USER_ID",
             "NEO_OWNER_USER_ID", "VULCAN_PORT", "PYTEST_CURRENT_TEST",
             "NEO_TASK_NUMBER", "ECHO_TASK_NUMBER", "NEO_REQUESTER",
             "NEO_DETACH_SPOOL", "ECHO_DETACH_SPOOL", "ANTHROPIC_API_KEY",
             "NEO_CREDS_DIR", "VULCAN_INTEGRATIONS_CREDS_DIR", "NEO_DATA")


def _pin_tree(repo: Path) -> None:
    """Import product code from ``repo`` ONLY (see channel_e2e._pin_tree): a
    box's PYTHONPATH preloads the deployed tree's autorecord sitecustomize."""
    for k in [m for m in sys.modules if m == "neo" or m.startswith("neo.")]:
        del sys.modules[k]
    own_site = repo / "neo" / "core" / "autorecord_site"
    os.environ["PYTHONPATH"] = str(own_site) if own_site.is_dir() else ""
    for k in ("AUTORECORD_ROOT", "AUTORECORD_DIR"):
        os.environ.pop("NEO_" + k, None)
        os.environ.pop("ECHO_" + k, None)
    sys.path[:] = [x for x in sys.path
                   if not (x.endswith("autorecord_site") or "/neo/" in x + "/")]
    if str(repo) in sys.path:
        sys.path.remove(str(repo))
    sys.path.insert(0, str(repo))


def setup_env(repo: Path, tmp: Path) -> None:
    # The browsers live under the REAL home; HOME moves to the temp dir below.
    if not os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        real = Path(os.path.expanduser("~")) / ".cache" / "ms-playwright"
        if real.is_dir():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(real)
    for k in list(os.environ):
        if k in _DROP_ENV or k.startswith(_DROP_ENV_PREFIXES):
            os.environ.pop(k, None)
    # The box's allow-list names real people; the personas are admitted by domain.
    os.environ.pop("VULCAN_ALLOWED_EMAILS", None)
    home = tmp / "home"
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    for d in ("ws", "creds", "data"):
        (tmp / d).mkdir(exist_ok=True)
    os.environ.update({
        "HOME": str(home),
        "NEO_STATE_DB": str(tmp / "state.db"),
        "WORKSPACE_BASE": str(tmp / "ws"),
        "NEO_CREDS_DIR": str(tmp / "creds"),
        "NEO_DATA": str(tmp / "data"),
        "VULCAN_ENV": "test",
        "VULCAN_SESSION_SECRET": secrets.token_hex(32),
        "VULCAN_ALLOWED_DOMAINS": DOMAIN,
        # Pinned, never inherited: CI has no box env, and the dev-login sign-in
        # admits a domain only with the multi-user flag ON (it 401'd on CI
        # while passing here because this box's env happened to set it).
        "VULCAN_MULTI_USER": "1",
        "VULCAN_WATCHDOG_STALL_SECS": "0",
        "NEO_WEB_STANDBY": "1", "ECHO_WEB_STANDBY": "1",
        "ECHO_SESSIONS_SOCK": str(tmp / "sessions.sock"),
        "NEO_SESSIONS_SOCK": str(tmp / "sessions.sock"),
        "ECHO_SESSION_WORKER": "1", "NEO_SESSION_WORKER": "1",
        "ECHO_SCHEDULED_JOBS": "0", "NEO_SCHEDULED_JOBS": "0",
        "ECHO_TURN_USERS": "0", "NEO_TURN_USERS": "0",
        "NEO_QUICK_REACT": "0", "ECHO_QUICK_REACT": "0",
        # Not a real key: the model is the scripted client below, and DNS
        # refuses every non-loopback host anyway.
        "ANTHROPIC_API_KEY": "sk-ant-mu-e2e-not-a-key",
        "NEO_DETACH_NO_CRON": "1",
    })
    _pin_tree(repo)


def seed(store) -> None:
    from neo.core import org_config
    org_config.configure(store)
    for k, v in {"org_name": "MU E2E Org", "primary_user_email": OWNER.email,
                 "assistant_mailbox": f"neo@{DOMAIN}",
                 "allowed_email_domains": DOMAIN,
                 "ai_billing_policy": "api_key_only"}.items():
        with contextlib.suppress(Exception):
            org_config.set(k, v, by="mu-e2e")
    for p in PERSONAS:
        store.upsert_user(p.email, name=p.name, provider="mu-e2e")
        store.set_user_role(p.email, p.role)


# ---------------------------------------------------------------------------
# The scripted model
# ---------------------------------------------------------------------------
_REQ_BLOCK = re.compile(r"working for in THIS task is (.+?) <([^>\s]+@[^>\s]+)>")
_FOLLOWUP = re.compile(r"\[Follow-up from (?:(.+?) )?<?([^\s<>\]]+@[^\s<>\]]+)>?")


def _principal_of(options: Any) -> Optional[str]:
    env = dict(getattr(options, "env", None) or {})
    tok = env.get("NEO_TURN_TOKEN") or env.get("ECHO_TURN_TOKEN")
    if not tok:
        return None
    try:
        from neo.core import turn_principal
        return ((turn_principal.verify(tok) or {}).get("requester") or "").lower() or None
    except Exception:  # noqa: BLE001
        return None


class ScriptedBrain:
    """Stands in for ClaudeSDKClient. Reads WHO it is the way the real model
    does: the requester block in its session CLAUDE.md, overridden by a
    per-turn "[Follow-up from <person>]" header when the product sends one.
    Replies "Hi <first name>." plus a machine-readable tag naming the
    session's principal (from its turn token) and the addressee."""

    def __init__(self, options: Any):
        self.options = options
        self.principal = _principal_of(options)
        self._q: asyncio.Queue = asyncio.Queue()

    async def connect(self):
        return None

    async def disconnect(self):
        self._q.put_nowait(None)

    def _claude_md_requester(self) -> Optional[str]:
        cwd = getattr(self.options, "cwd", None)
        if not cwd:
            return None
        try:
            txt = (Path(cwd) / "CLAUDE.md").read_text(errors="replace")
        except OSError:
            return None
        m = _REQ_BLOCK.search(txt)
        return m.group(2).lower() if m else None

    async def query(self, prompt, session_id="default"):
        from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, UserMessage
        text = prompt if isinstance(prompt, str) else str(prompt)
        self._q.put_nowait(UserMessage(content=text))
        heads = _FOLLOWUP.findall(text)
        addressee = (heads[-1][1].lower() if heads else None) \
            or self._claude_md_requester() or self.principal or "unknown"
        who = BY_EMAIL.get(addressee)
        first = who.first if who else addressee
        reply = (f"Hi {first}. [{REPLY_TAG} principal={self.principal} "
                 f"addressee={addressee}]")
        if CONNECT_ASK in text.lower():
            card = {"slug": "google_personal", "mode": "connect",
                    "reason": "mu-e2e connect ask", "account": self.principal or ""}
            reply += "\n[CONNECT_CARD: " + json.dumps(card) + "]"
        with CAP.lock:
            CAP.brain.append({"principal": self.principal, "addressee": addressee,
                              "prompt_tail": text[-200:]})
        self._q.put_nowait(AssistantMessage(content=[TextBlock(text=reply)],
                                            model="mu-e2e-scripted"))
        self._q.put_nowait(ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
            num_turns=1, session_id=f"mu-{id(self)}", result=reply))

    async def interrupt(self):
        from claude_agent_sdk import ResultMessage
        self._q.put_nowait(ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
            num_turns=1, session_id=f"mu-{id(self)}", result="(interrupted)"))

    async def receive_messages(self):
        while True:
            m = await self._q.get()
            if m is None:
                return
            yield m

    async def receive_response(self):
        async for m in self.receive_messages():
            yield m
            if type(m).__name__ == "ResultMessage":
                return


def _patch_side_paths() -> None:
    """Paths that would call a real model or spawn a subprocess. The SESSION
    path stays real; these only keep the run hermetic."""
    import neo.web.routes.tasks as tasks_mod
    tasks_mod._maybe_mid_turn_respond = lambda *a, **k: None

    def no_spawn(*a, **k):
        task = k.get("task") or {}
        with CAP.lock:
            CAP.legacy_spawns.append(int(task.get("task_number") or 0))
    tasks_mod._spawn_neo_run = no_spawn
    with contextlib.suppress(Exception):
        import neo.web.fast_lane as fl
        fl.try_fast_answer = lambda *a, **k: None
    with contextlib.suppress(Exception):
        import neo.core.intelligence as intel
        intel.complete = lambda *a, **k: ""


class SessionRig:
    def __init__(self, store):
        from neo.web.neo_session import SessionManager
        from neo.web.session_worker import SessionWorker
        from neo.web import neo_session_client
        self.manager = SessionManager(client_factory=ScriptedBrain)
        self.worker = SessionWorker(store=store, manager=self.manager,
                                    sock_path=os.environ["NEO_SESSIONS_SOCK"])

        def no_legacy(task_number, prompt):
            with CAP.lock:
                CAP.legacy_spawns.append(int(task_number))
        self.worker._spawn_legacy = no_legacy
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name="mu-session-worker",
                                       daemon=True)
        self.thread.start()
        for _ in range(300):
            with contextlib.suppress(Exception):
                if neo_session_client.available():
                    return
            time.sleep(0.05)
        raise E2EUnavailable("session worker did not come up")

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self.worker.run_forever())

    def close(self):
        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(
                self.manager.close_all(reason="mu-e2e done"), self.loop).result(timeout=20)


# ---------------------------------------------------------------------------
# Web server (+ SPA, + a pane target page)
# ---------------------------------------------------------------------------
PANE_PAGE = """<!doctype html><html><head><meta name=viewport
content="width=device-width"><title>mu-e2e pane target</title>
<link rel=stylesheet href="/mu-e2e/pane.css"></head>
<body><input id=box autofocus><div id=tall>tall</div>
<script src="/mu-e2e/pane.js"></script></body></html>"""

# Separate files: the app's CSP refuses inline script AND inline style
# attributes (an unstyled page has nothing to scroll and a tiny input).
PANE_CSS = """body{margin:0;font:16px sans-serif}
#box{position:fixed;top:10px;left:10px;width:300px;height:40px}
#tall{height:6000px;background:linear-gradient(#fff,#ccd)}
"""
PANE_JS = """const box=document.getElementById('box');
function beacon(kind,v){fetch('/mu-e2e/beacon?kind='+encodeURIComponent(kind)+
 '&v='+encodeURIComponent(String(v)))}
box.addEventListener('input',()=>beacon('input',box.value));
box.addEventListener('keydown',e=>{if(e.key==='Enter')beacon('enter',box.value)});
let last=0;addEventListener('scroll',()=>{if(Math.abs(scrollY-last)>20){last=scrollY;
 beacon('scroll',scrollY)}});
window.__ev={};['mousedown','pointerdown','touchstart','wheel','keydown','beforeinput'].forEach(k=>
 addEventListener(k,()=>{window.__ev[k]=(window.__ev[k]||0)+1},true));
beacon('load',location.href);
"""


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class WebRig:
    def __init__(self, spa: Path):
        import uvicorn
        from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
        from fastapi.staticfiles import StaticFiles
        from neo.web.app import create_app

        self.port = _free_port()
        self.base = f"http://localhost:{self.port}"
        app = create_app()

        @app.get("/mu-e2e/pane")
        def _pane():
            return HTMLResponse(PANE_PAGE)

        @app.get("/mu-e2e/pane.css")
        def _pane_css():
            from fastapi.responses import Response
            return Response(PANE_CSS, media_type="text/css")

        @app.get("/mu-e2e/pane.js")
        def _pane_js():
            from fastapi.responses import Response
            return Response(PANE_JS, media_type="application/javascript")

        # GET on purpose: the app's CSRF middleware refuses a cookieless POST.
        @app.get("/mu-e2e/beacon")
        def _beacon(kind: str = "", v: str = ""):
            with CAP.lock:
                CAP.beacons.append({"kind": kind, "v": v})
            return JSONResponse({"ok": True})

        index = spa / "index.html"
        app.mount("/app/assets", StaticFiles(directory=str(spa / "assets")),
                  name="mu-spa-assets")

        @app.get("/app/{rest:path}")
        def _spa(rest: str):
            f = (spa / rest).resolve()
            if rest and f.is_file() and str(f).startswith(str(spa.resolve())):
                return FileResponse(str(f))
            return FileResponse(str(index))

        self.app = app
        cfg = uvicorn.Config(app, host="127.0.0.1", port=self.port,
                             log_level=os.environ.get("MU_E2E_HTTP_LOG", "warning"), ws="websockets", lifespan="on")
        self.server = uvicorn.Server(cfg)
        self.server.install_signal_handlers = lambda: None  # type: ignore[assignment]
        self.thread = threading.Thread(target=self.server.run, name="mu-web",
                                       daemon=True)
        self.thread.start()
        for _ in range(600):
            if self.server.started:
                return
            if not self.thread.is_alive():
                break
            time.sleep(0.05)
        raise E2EUnavailable("web app did not start")

    def close(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)


# ---------------------------------------------------------------------------
# Browser profiles
# ---------------------------------------------------------------------------
@dataclass
class Profile:
    key: str          # desktop | iphone
    engine: str       # chromium | webkit
    note: str = ""


class Browsers:
    def __init__(self, pw):
        self.pw = pw
        self.chromium = None
        self.webkit = None
        self.webkit_error = ""

    async def start(self, want_webkit: bool) -> None:
        try:
            self.chromium = await self.pw.chromium.launch(headless=True)
        except Exception as e:  # noqa: BLE001
            raise E2EUnavailable(f"chromium will not launch: {e}") from e
        if want_webkit:
            try:
                self.webkit = await self.pw.webkit.launch(headless=True)
            except Exception as e:  # noqa: BLE001
                self.webkit_error = str(e).strip().splitlines()[0][:300]

    def profiles(self, keys: list[str]) -> list[Profile]:
        out = []
        for k in keys:
            if k == "desktop":
                out.append(Profile("desktop", "chromium"))
            elif k == "iphone":
                if self.webkit is not None:
                    out.append(Profile("iphone", "webkit"))
                else:
                    out.append(Profile("iphone", "chromium",
                                       note="WebKit unavailable here (" +
                                       (self.webkit_error or "not requested") +
                                       "); iPhone viewport emulated on Chromium"))
        return out

    async def context(self, profile: Profile):
        if profile.key == "iphone":
            dev = dict(self.pw.devices["iPhone 13"])
            dev.pop("default_browser_type", None)
            browser = self.webkit if profile.engine == "webkit" else self.chromium
            return await browser.new_context(**dev)
        return await self.chromium.new_context(viewport={"width": 1400, "height": 900})

    async def close(self):
        for b in (self.chromium, self.webkit):
            with contextlib.suppress(Exception):
                if b is not None:
                    await b.close()


class User:
    """One person, signed in, in their own browser context."""

    def __init__(self, persona: Persona, ctx, page, base: str):
        self.p = persona
        self.ctx = ctx
        self.page = page
        self.base = base

    async def api(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        r = await self.ctx.request.fetch(
            self.base + path, method=method,
            data=json.dumps(body) if body is not None else None,
            headers={"content-type": "application/json"} if body is not None else None,
            max_redirects=0, fail_on_status_code=False)
        try:
            data = await r.json()
        except Exception:  # noqa: BLE001
            data = (await r.text())[:500]
        return r.status, data


async def sign_in(browsers: Browsers, profile: Profile, persona: Persona,
                  base: str) -> User:
    from itsdangerous import TimestampSigner
    tok = TimestampSigner(os.environ["VULCAN_SESSION_SECRET"],
                          salt="dev-login").sign(persona.email.encode()).decode()
    ctx = await browsers.context(profile)
    ctx.set_default_timeout(20000)
    # A first sign-in starts the onboarding tour, which navigates the page on
    # its own and seeds a sample thread. These people have "seen" it. The
    # phone's "Add to Home Screen" bar (InstallPrompt) sits over the composer
    # until dismissed; they have dismissed it (a snooze timestamp).
    await ctx.add_init_script(
        "try { localStorage.setItem('echo:onboarding-tour:v1', 'done');"
        " localStorage.setItem('echo-install-dismissed', String(Date.now() + 864e7)) }"
        " catch (e) {}")
    if os.environ.get("MU_E2E_DEBUG_NAV"):
        await ctx.add_init_script("""for (const k of ['pushState','replaceState']) {
          const o = history[k].bind(history);
          history[k] = (s, t, u) => { console.log('HIST ' + k + ' ' + u + ' ' +
            (new Error().stack || '').split('\\n').slice(2, 14).map(x=>x.trim().replace(/http:\\/\\/[^/]+\\/app\\/assets\\//,'')).join(' | ')); return o(s, t, u) } }""")
    page = await ctx.new_page()
    page._mu_log = []  # type: ignore[attr-defined]
    page.on("console", lambda m: page._mu_log.append(f"console {m.type}: {m.text[:1500]}"))
    page.on("framenavigated", lambda f: f == page.main_frame and page._mu_log.append(f"nav {f.url}"))
    page.on("response", lambda r: r.status >= 400 and page._mu_log.append(f"http {r.status} {r.url}"))
    await page.goto(f"{base}/auth/dev-login?token={tok}", wait_until="domcontentloaded")
    u = User(persona, ctx, page, base)
    st, me = await u.api("GET", "/api/me")
    email = (me.get("email") if isinstance(me, dict) else None) or \
        ((me.get("user") or {}).get("email") if isinstance(me, dict) else None)
    if st != 200 or (email or "").lower() != persona.email:
        raise E2EUnavailable(f"dev-login for {persona.key} did not stick: {st} {me}")
    return u


# ---------------------------------------------------------------------------
# Thread helpers
# ---------------------------------------------------------------------------
def _msgs_of(data: Any) -> list[dict]:
    if isinstance(data, dict):
        for k in ("messages", "items"):
            if isinstance(data.get(k), list):
                return data[k]
    return data if isinstance(data, list) else []


def _is_reply(m: dict) -> bool:
    a = (m.get("author") or "").lower()
    return "@" not in a and not a.startswith("task:")


_TAG = re.compile(rf"\[{REPLY_TAG} principal=(\S+) addressee=(\S+?)\]")


async def wait_reply(u: User, task: int, after_count: int, timeout: float = 30) -> dict:
    end = time.time() + timeout
    last: list = []
    while time.time() < end:
        st, data = await u.api("GET", f"/api/tasks/{task}/messages")
        msgs = _msgs_of(data)
        last = msgs
        replies = [m for m in msgs[after_count:] if _is_reply(m) and m.get("body")]
        for m in replies:
            if REPLY_TAG in (m.get("body") or "") or "Hi " in (m.get("body") or ""):
                return m
        await asyncio.sleep(0.3)
    raise CaseFail(f"{u.p.key}: no reply in task {task} within {timeout:.0f}s",
                   {"messages_tail": [{"author": m.get("author"),
                                       "body": (m.get("body") or "")[:160]}
                                      for m in last[-6:]],
                    "legacy_spawns": list(CAP.legacy_spawns)})


async def msg_count(u: User, task: int) -> int:
    _, data = await u.api("GET", f"/api/tasks/{task}/messages")
    return len(_msgs_of(data))


async def ui_post(u: User, task: int, text: str) -> None:
    """Type into the real composer and send, the way a person does."""
    if f"/app/tasks/{task}" not in u.page.url:
        await u.page.goto(f"{u.base}/app/tasks/{task}", wait_until="domcontentloaded")
    box = u.page.locator("#composer")
    try:
        await u.page.wait_for_selector("#composer:not([disabled])", timeout=30000)
    except Exception as e:  # noqa: BLE001
        body = ""
        with contextlib.suppress(Exception):
            body = (await u.page.inner_text("body"))[:400]
        raise CaseFail(f"{u.p.key}: composer never enabled on task {task}",
                       {"page_text": body, "url": u.page.url,
                        "log": getattr(u.page, "_mu_log", [])[-25:]}) from e
    await box.fill(text)  # focuses without a hit-test; the Send tap is the real click
    # Enter is a newline here; the Send button is what desktop and phone
    # users both press.
    await u.page.get_by_role("button", name=re.compile(r"^Send", re.I)).last.click()
    # The composer clears on send; a body still sitting there did not send.
    for _ in range(40):
        if (await box.input_value()).strip() != text:
            return
        await asyncio.sleep(0.1)
    raise CaseFail(f"{u.p.key}: composer did not send (text still in the box)")


async def new_task(u: User) -> int:
    st, data = await u.api("POST", "/api/tasks", {})
    if st != 200 or not isinstance(data, dict) or not data.get("task_number"):
        raise CaseFail(f"{u.p.key}: POST /api/tasks -> {st} {data}")
    return int(data["task_number"])


async def share(owner: User, task: int, who: Persona) -> None:
    st, data = await owner.api("POST", f"/api/tasks/{task}/participants",
                               {"email": who.email})
    if st >= 300:
        raise CaseFail(f"share task {task} with {who.key} -> {st} {data}")


def _check_reply(reply: dict, sender: Persona) -> list[str]:
    body = reply.get("body") or ""
    problems = []
    m = _TAG.search(body)
    if not body.startswith(f"Hi {sender.first}.") and f"Hi {sender.first}." not in body:
        problems.append(f"reply to {sender.key} addressed someone else: {body[:90]!r}")
    if not m:
        problems.append(f"reply to {sender.key} carries no principal tag: {body[:90]!r}")
    elif m.group(1) != sender.email:
        problems.append(f"{sender.key}'s turn RAN AS {m.group(1)}")
    return problems


# ---------------------------------------------------------------------------
# Cases. Each takes (rig, profile) and returns evidence or raises CaseFail.
# ---------------------------------------------------------------------------
@dataclass
class Rig:
    web: WebRig
    browsers: Browsers
    store: Any
    tree: Path
    tmp: Path
    users: dict = field(default_factory=dict)   # (profile.key, persona.key) -> User

    async def user(self, profile: Profile, persona: Persona) -> User:
        k = (profile.key, persona.key)
        if k not in self.users:
            self.users[k] = await sign_in(self.browsers, profile, persona, self.web.base)
        return self.users[k]


async def case_shared_thread_identity(rig: Rig, prof: Profile) -> dict:
    """Owner and member-a take turns in ONE shared thread while member-b and
    the guest work in their own threads at the same time. Every reply must
    address the person who posted it, and run AS that person."""
    owner = await rig.user(prof, OWNER)
    a = await rig.user(prof, MEMBER_A)
    b = await rig.user(prof, MEMBER_B)
    g = await rig.user(prof, GUEST)
    tn = await new_task(owner)
    await share(owner, tn, MEMBER_A)
    await share(owner, tn, GUEST)
    problems: list[str] = []
    log: list[dict] = []

    async def side(u: User) -> None:
        # Concurrent traffic from someone else, in their own thread.
        if u.p.role == "guest":
            return
        t = await new_task(u)
        for i in range(2):
            n = await msg_count(u, t)
            await ui_post(u, t, f"side thread note {i} from {u.p.key}")
            r = await wait_reply(u, t, n)
            problems.extend(_check_reply(r, u.p))

    async def shared() -> None:
        for sender, text in ((owner, "first, a plan for the offsite"),
                             (a, "adding my notes to the plan"),
                             (owner, "thanks, open a fresh draft"),
                             (g, "guest question about the agenda"),
                             (a, "one more detail from me")):
            n = await msg_count(sender, tn)
            await ui_post(sender, tn, text)
            r = await wait_reply(sender, tn, n)
            log.append({"sender": sender.p.key, "reply": (r.get("body") or "")[:120]})
            problems.extend(_check_reply(r, sender.p))

    await asyncio.gather(shared(), side(b))
    if problems:
        raise CaseFail("; ".join(dict.fromkeys(problems)), {"task": tn, "turns": log})
    return {"task": tn, "turns": log}


def _notif_refs(data: Any) -> list[str]:
    items = data.get("notifications") if isinstance(data, dict) else data
    out = []
    for n in items or []:
        out.append(" ".join(str(n.get(k) or "") for k in ("ref", "kind", "title", "body")))
    return out


async def case_card_audience(rig: Rig, prof: Profile) -> dict:
    """member-a, in a thread the OWNER shared with them, asks to connect an
    account. The connect card names member-a, and its bell rings member-a --
    never the owner, member-b or the guest."""
    owner = await rig.user(prof, OWNER)
    a = await rig.user(prof, MEMBER_A)
    b = await rig.user(prof, MEMBER_B)
    tn = await new_task(owner)
    await share(owner, tn, MEMBER_A)
    before = {u.p.key: len(_notif_refs((await u.api("GET", "/api/notifications"))[1]))
              for u in (owner, a, b)}
    n = await msg_count(a, tn)
    await ui_post(a, tn, f"{CONNECT_ASK} for me")
    r = await wait_reply(a, tn, n)
    problems: list[str] = []
    m = _TAG.search(r.get("body") or "")
    if m and m.group(1) != MEMBER_A.email:
        problems.append(f"the connect ask RAN AS {m.group(1)}")
    await asyncio.sleep(1.0)
    after = {}
    for u in (owner, a, b):
        refs = _notif_refs((await u.api("GET", "/api/notifications"))[1])
        after[u.p.key] = [x for x in refs[: max(0, len(refs) - before[u.p.key])] or refs
                          if "connect" in x.lower()]
    if after["owner"]:
        problems.append(f"the OWNER's bell got member-a's connect card: {after['owner'][:2]}")
    if after["member-b"]:
        problems.append("member-b's bell got member-a's connect card")
    if not after["member-a"]:
        problems.append("member-a's own bell never got their connect card")
    if problems:
        raise CaseFail("; ".join(problems), {"task": tn, "bells": after})
    return {"task": tn, "bells": after}


def _seed_connection(persona: Persona, slug: str, identity: str,
                     login_only: bool = False) -> Path:
    from neo.core import integrations_registry as reg
    conns = reg._connections()
    tp = Path(conns.token_path(persona.email, slug))
    tp.parent.mkdir(parents=True, exist_ok=True)
    tok = {"access_token": "mu-e2e-not-a-token", "email": identity,
           "expiry": "2099-01-01T00:00:00Z", "expires_at": 4070908800}
    if login_only:
        # What a Google SIGN-IN to Neo returns: identity scopes, no refresh.
        tok["scope"] = "openid https://www.googleapis.com/auth/userinfo.email " \
                       "https://www.googleapis.com/auth/userinfo.profile"
    else:
        tok["refresh_token"] = "mu-e2e-not-a-token"
        tok["scope"] = "openid email https://www.googleapis.com/auth/gmail.readonly"
    tp.write_text(json.dumps(tok))
    with contextlib.suppress(Exception):
        fp = conns.flag_path(persona.email, slug)
        if fp:
            Path(fp).parent.mkdir(parents=True, exist_ok=True)
            Path(fp).write_text("on\n")
    return tp


async def case_connections_isolation(rig: Rig, prof: Profile) -> dict:
    """member-b has a connected account; member-a's Connections (API and the
    page) show none of it, and a connect flow member-a starts is member-a's."""
    a = await rig.user(prof, MEMBER_A)
    b = await rig.user(prof, MEMBER_B)
    marker = f"member-b-private-{secrets.token_hex(3)}@{DOMAIN}"
    _seed_connection(MEMBER_B, "google_personal", marker)
    _, mine_b = await b.api("GET", "/api/integrations")
    _, mine_a = await a.api("GET", "/api/integrations")
    problems = []
    if marker not in json.dumps(mine_b):
        problems.append("seeded connection not visible to its OWN user "
                        "(the isolation check would be vacuous)")
    if marker in json.dumps(mine_a):
        problems.append("member-a's /api/integrations shows member-b's account")
    await a.page.goto(f"{a.base}/app/integrations", wait_until="networkidle")
    page_text = await a.page.inner_text("body")
    if marker in page_text:
        problems.append("member-a's Connections page shows member-b's account")
    # Start a connect flow as member-a: the session is member-a's.
    _, cat = await a.api("GET", "/api/connect/catalog")
    apps = (cat or {}).get("apps") or []
    pick = next((t for t in apps if "google" in json.dumps(t).lower()), apps[0] if apps else None)
    started = None
    if pick:
        app_id = pick.get("id") or pick.get("app_id") or pick.get("slug")
        st, sess = await a.api("POST", f"/api/connect/{app_id}/session", {})
        started = {"app": app_id, "status": st,
                   "sid": (sess or {}).get("session_id") if isinstance(sess, dict) else None}
        if st < 300 and isinstance(sess, dict):
            blob = json.dumps(sess)
            for other in (OWNER, MEMBER_B):
                if other.email in blob:
                    problems.append(f"member-a's connect session names {other.key}")
        else:
            problems.append(f"member-a could not start a connect flow: {st} {str(sess)[:120]}")
    else:
        problems.append("connect catalog empty")
    if started and started.get("sid"):
        # The attempt is member-a's: nobody else can read it.
        for other in (await rig.user(prof, OWNER), b):
            st, _ = await other.api("GET", f"/api/connect/sessions/{started['sid']}")
            if st == 200:
                problems.append(f"{other.p.key} can read member-a's connect attempt")
        st, _ = await a.api("GET", f"/api/connect/sessions/{started['sid']}")
        if st != 200:
            problems.append(f"member-a cannot read their own connect attempt ({st})")
    # Signing in to Neo is not a Google connection: an identity-only token
    # (openid/email/profile, no refresh token) must not read "connected".
    g = await rig.user(prof, GUEST)
    _seed_connection(GUEST, "google_primary", GUEST.email, login_only=True)
    _, mine_g = await g.api("GET", "/api/integrations")
    login_rows = [r for r in _rows_with_slug(mine_g, "google_primary")
                  if (r.get("status") or "") == "connected"]
    if login_rows:
        problems.append("a Neo SIGN-IN token (openid/email/profile, no refresh) "
                        "shows as a connected Google account")
    if problems:
        raise CaseFail("; ".join(problems), {"connect": started})
    return {"connect": started}


def _rows_with_slug(data: Any, slug: str) -> list[dict]:
    out: list[dict] = []

    def walk(x):
        if isinstance(x, dict):
            if x.get("slug") == slug and "status" in x:
                out.append(x)
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(data)
    return out


_CATALOG_SEEDED = False


def _seed_catalog(n: int = 90) -> None:
    """A real org has ~100 connectable apps; a fresh test DB has ~20, too few
    for an 80-tile cap to show. Register org-visible runtime apps until it
    has more, named so they sort LAST (the hidden end of a capped list)."""
    global _CATALOG_SEEDED
    if _CATALOG_SEEDED:
        return
    from neo.domain import org_apps
    for i in range(n):
        slug = f"mu_catalog_{i:03d}"
        with contextlib.suppress(Exception):
            org_apps.add_app({"slug": slug, "display_name": f"Zz Catalog {i:03d}",
                              "kind": "api_key", "identity_mode": "personal",
                              "category": "Other"}, created_by=OWNER.email)
            org_apps.set_visibility(slug, "org", actor=OWNER.email)
    _CATALOG_SEEDED = True


async def case_apps_catalog_full(rig: Rig, prof: Profile) -> dict:
    """The Connect sheet lists the WHOLE catalog: every app the API knows is
    in the payload, and the last one is findable in the sheet's search."""
    a = await rig.user(prof, MEMBER_A)
    _seed_catalog()
    _, cat = await a.api("GET", "/api/connect/catalog")
    apps = (cat or {}).get("apps") or []
    total = int((cat or {}).get("total") or 0)
    if total <= 80:
        raise CaseFail(f"catalog seeding did not take: total={total} (need > 80 so a "
                       "cap would show)", {"payload_head": str(cat)[:300]})
    problems = []
    if total <= 0:
        raise CaseFail("connect catalog reports no apps", {"payload": str(cat)[:300]})
    if len(apps) < total:
        problems.append(f"catalog payload carries {len(apps)} of {total} apps "
                        f"({total - len(apps)} unreachable)")
    # The UI half: open the sheet and search for an app past position 80.
    target = "Zz Catalog 089"   # seeded, sorts after every real app
    ui = {"target": target}
    try:
        await a.page.goto(f"{a.base}/app/integrations", wait_until="networkidle")
        btn = a.page.get_by_role("button", name=re.compile("connect an app", re.I))
        await btn.first.click()
        search = a.page.get_by_label(re.compile("search apps", re.I))
        await search.first.wait_for(timeout=10000)
        ui["sheet_opened"] = True
        await search.first.fill(target)
        hit = a.page.get_by_text(target, exact=False)
        try:
            await hit.first.wait_for(timeout=5000)
            ui["found_in_sheet"] = True
        except Exception:  # noqa: BLE001 -- not listed: the cap bug
            ui["found_in_sheet"] = False
        if not ui["found_in_sheet"]:
            problems.append(f"the sheet's search does not find {target!r}")
    except Exception as e:  # noqa: BLE001
        problems.append(f"Connect sheet did not open/search: {type(e).__name__}: "
                        f"{str(e).splitlines()[0][:160]}")
    if problems:
        raise CaseFail("; ".join(problems), {"total": total, "returned": len(apps), **ui})
    return {"total": total, "returned": len(apps), **ui}


async def case_apps_gallery_scope(rig: Rig, prof: Profile) -> dict:
    """The Apps gallery shows an org-shared app to every member, and one
    member's private app to nobody else."""
    from neo.domain import org_apps
    tag = secrets.token_hex(3)
    shared_slug, private_slug = f"mu_shared_{tag}", f"mu_private_{tag}"
    def add(slug: str, name: str, mode: str, by: str) -> str:
        # The gallery shows apps that ship a surface (kind app); fall back to
        # a connection record if this tree's validator wants more for one.
        last: Exception | None = None
        for kind in ("app", "api_key"):
            try:
                org_apps.add_app({"slug": slug, "display_name": name, "kind": kind,
                                  "identity_mode": mode, "category": "Other"},
                                 created_by=by)
                return kind
            except Exception as e:  # noqa: BLE001
                last = e
        raise CaseFail(f"could not register test app {slug}: {last}")
    kinds = {"shared": add(shared_slug, f"Shared Board {tag}", "org", OWNER.email),
             "private": add(private_slug, f"Private Notes {tag}", "personal",
                            MEMBER_B.email)}
    org_apps.set_visibility(shared_slug, "org", actor=OWNER.email)
    a = await rig.user(prof, MEMBER_A)
    b = await rig.user(prof, MEMBER_B)
    problems = []
    seen = {}
    for u in (a, b):
        _, data = await u.api("GET", "/api/org/apps")
        blob = json.dumps(data)
        seen[u.p.key] = {"shared": shared_slug in blob, "private": private_slug in blob}
    await a.page.goto(f"{a.base}/app/apps", wait_until="networkidle")
    await asyncio.sleep(1.0)

    async def on_page(name: str) -> bool:
        # Tiles are icon-only: the name lives in the accessible label/title.
        sel = f'[aria-label*="{name}"], [title*="{name}"], img[alt*="{name}"]'
        return (await a.page.locator(sel).count()) > 0 or \
            name in await a.page.inner_text("body")
    seen["kinds"] = kinds
    seen["member-a-page"] = {"shared": await on_page(f"Shared Board {tag}"),
                             "private": await on_page(f"Private Notes {tag}")}
    if not seen["member-a"]["shared"]:
        problems.append("member-a's apps list misses the org-shared app")
    if seen["member-a"]["private"] or seen["member-a-page"]["private"]:
        problems.append("member-a sees member-b's PRIVATE app")
    if not seen["member-b"]["private"]:
        problems.append("member-b's own private app is missing from their list")
    if kinds["shared"] == "app" and not seen["member-a-page"]["shared"]:
        problems.append("the Apps gallery page does not show the org-shared app")
    if problems:
        raise CaseFail("; ".join(problems), seen)
    return seen


_FAKE_CRONTAB = """#!/bin/sh
# mu-e2e fake crontab: never touches the real one.
f="${MU_E2E_CRONTAB:?}"
case "$1" in
  -l) [ -f "$f" ] && cat "$f" || exit 1 ;;
  -) cat > "$f" ;;
  *) exit 2 ;;
esac
"""


async def case_detached_job_starts(rig: Rig, prof: Profile) -> dict:
    """A member's turn launches a detached job the way a pooled turn does (its
    HOME is inside its workspace). Cron -- as the service user, with ITS OWN
    HOME -- then runs the line detach installed. The job must start."""
    det = rig.tree / "tools" / "detach.py"
    if not det.is_file():
        raise CaseFail(f"no tools/detach.py in {rig.tree}")
    root = rig.tmp / f"detach-{prof.key}"
    bindir, turn_home, cron_home = root / "bin", root / "turn-home", root / "cron-home"
    ws = root / "ws-member-a"
    for d in (bindir, turn_home, cron_home, ws):
        d.mkdir(parents=True, exist_ok=True)
    (bindir / "crontab").write_text(_FAKE_CRONTAB)
    (bindir / "crontab").chmod(0o755)
    crontab_file = root / "crontab.txt"
    marker = root / "job-started"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("NEO_DETACH", "ECHO_DETACH"))}
    env.update({"HOME": str(turn_home), "PATH": f"{bindir}:{env.get('PATH', '/usr/bin:/bin')}",
                "MU_E2E_CRONTAB": str(crontab_file),
                "NEO_DETACH_FAKE_WAKE": str(root / "wakes.jsonl"),
                "NEO_REQUESTER": MEMBER_A.email, "PYTHONPATH": ""})
    cmd = [sys.executable, str(det), "launch", f"mu-job-{prof.key}", "--cwd", str(ws),
           "--no-vault", "--", "/bin/sh", "-c", f"echo started > {shlex.quote(str(marker))}"]
    p = await asyncio.to_thread(subprocess.run, cmd, env=env, capture_output=True,
                                text=True, timeout=60)
    ev: dict = {"launch_rc": p.returncode, "launch_out": (p.stdout + p.stderr)[-400:]}
    if p.returncode != 0:
        raise CaseFail(f"detach launch failed rc={p.returncode}", ev)
    lines = []
    with contextlib.suppress(OSError):
        lines = [ln for ln in crontab_file.read_text().splitlines()
                 if "echo-detach" in ln or "detach.py" in ln]
    ev["cron_lines"] = lines
    if not lines and not marker.exists():
        # No cron line and nothing started: the launcher fell through.
        await asyncio.sleep(2)
    if lines:
        # Run each line as cron would: the SERVICE user's HOME, a bare PATH,
        # and the tree under test standing in for the deployed detach.py.
        for ln in lines:
            body = ln.split(None, 5)[5] if ln.split()[:1] and ln.split()[0] == "*" else ln
            body = body.split(" # ")[0]
            body = re.sub(r"\S*/tools/detach\.py", str(det), body)
            cenv = {"HOME": str(cron_home), "PATH": "/usr/bin:/bin",
                    "NEO_DETACH_FAKE_WAKE": str(root / "wakes.jsonl")}
            r = await asyncio.to_thread(subprocess.run, ["/bin/sh", "-c", body],
                                        env=cenv, capture_output=True, text=True,
                                        timeout=60)
            ev.setdefault("cron_runs", []).append({"rc": r.returncode,
                                                   "out": (r.stdout + r.stderr)[-300:]})
    for _ in range(60):
        if marker.exists():
            break
        await asyncio.sleep(0.25)
    ev["started"] = marker.exists()
    if not marker.exists():
        raise CaseFail("member-a's detached job never started (cron ran the "
                       "installed line with the service user's HOME)", ev)
    return ev


async def case_pane_stream(rig: Rig, prof: Profile) -> dict:
    """member-a opens the right pane on a page: frames stream (count > 0),
    typed text and Enter reach the page's input, and wheel scroll scrolls."""
    a = await rig.user(prof, MEMBER_A)
    tn = await new_task(a)
    target = f"http://127.0.0.1:{rig.web.port}/mu-e2e/pane"
    if f"/app/tasks/{tn}" not in a.page.url:
        await a.page.goto(f"{a.base}/app/tasks/{tn}", wait_until="domcontentloaded")
    with CAP.lock:
        CAP.beacons.clear()
        CAP.pane_inputs.clear()
    token = "mu" + secrets.token_hex(3)
    result = await a.page.evaluate(
        """async ({port, target, task, token}) => {
          const url = `ws://localhost:${port}/ws/browser-session/web?url=` +
            encodeURIComponent(target) + `&task=${task}&runtime=server`;
          const ws = new WebSocket(url);
          const out = {frames: 0, types: {}, errors: [], notices: []};
          const send = (o) => ws.readyState === 1 && ws.send(JSON.stringify(o));
          const sleep = (ms) => new Promise(r => setTimeout(r, ms));
          ws.onmessage = (ev) => {
            let m; try { m = JSON.parse(ev.data) } catch (e) { return }
            out.types[m.t] = (out.types[m.t] || 0) + 1;
            if (m.t === 'frame' && m.data) out.frames++;
            if (m.t === 'error') out.errors.push(String(m.msg || '').slice(0, 200));
            if (m.t === 'tabs' || m.t === 'url' || m.t === 'nav') out.notices.push(JSON.stringify(m).slice(0, 300));
            if (m.t === 'notice') out.notices.push(String(m.msg || m.text || '').slice(0, 120));
          };
          const opened = await new Promise(r => { ws.onopen = () => r(true);
            ws.onerror = () => r(false); setTimeout(() => r(false), 15000) });
          out.opened = opened;
          if (!opened) return out;
          for (let i = 0; i < 100 && out.frames === 0 && !out.errors.length; i++) await sleep(200);
          out.frames_before_input = out.frames;
          send({t: 'control', who: 'you'});
          await sleep(300);
          // click the input (top-left), type, Enter, then scroll
          send({t: 'm', a: 'down', nx: 0.05, ny: 0.03});
          send({t: 'm', a: 'up', nx: 0.05, ny: 0.03});
          await sleep(300);
          send({t: 'txt', v: token});
          await sleep(300);
          send({t: 'key', k: 'Enter'});
          await sleep(300);
          for (let i = 0; i < 5; i++) { send({t: 'wheel', nx: 0.5, ny: 0.6, dx: 0, dy: 400}); await sleep(150) }
          await sleep(2500);
          out.frames_total = out.frames;
          ws.close();
          return out;
        }""",
        {"port": rig.web.port, "target": target, "task": tn, "token": token})
    await asyncio.sleep(0.5)
    with CAP.lock:
        beacons = list(CAP.beacons)
    typed = any(b.get("kind") in ("input", "enter") and token in str(b.get("v")) for b in beacons)
    entered = any(b.get("kind") == "enter" and token in str(b.get("v")) for b in beacons)
    scrolled = any(b.get("kind") == "scroll" and float(b.get("v") or 0) > 0 for b in beacons)
    ev = {"task": tn, "ws": result, "typed": typed, "enter": entered, "scrolled": scrolled,
          "beacons": beacons[-6:], "dispatched": list(CAP.pane_inputs)}
    problems = []
    if not result.get("opened"):
        problems.append("pane websocket did not open")
    if not result.get("frames_total"):
        problems.append(f"pane streamed 0 frames (errors: {result.get('errors')[:2]})")
    if not typed:
        problems.append("typed text never reached the page")
    if not entered:
        problems.append("Enter never reached the page")
    if not scrolled:
        problems.append("wheel scroll never scrolled the page")
    if problems:
        raise CaseFail("; ".join(problems), ev)
    return ev


async def case_task_search(rig: Rig, prof: Profile) -> dict:
    """Task search finds the viewer's own thread and never another person's
    private one (API and the task list's search box)."""
    a = await rig.user(prof, MEMBER_A)
    b = await rig.user(prof, MEMBER_B)
    word_a = "zephyrine" + secrets.token_hex(2)
    word_b = "quillback" + secrets.token_hex(2)
    ta, tb = await new_task(a), await new_task(b)
    for u, t, w in ((a, ta, word_a), (b, tb, word_b)):
        n = await msg_count(u, t)
        await ui_post(u, t, f"notes about the {w} project")
        await wait_reply(u, t, n)
    problems = []
    found = {}
    for u, own, other, t_own, t_other in ((a, word_a, word_b, ta, tb), (b, word_b, word_a, tb, ta)):
        _, hit_own = await u.api("GET", f"/api/tasks/search?q={own}")
        _, hit_other = await u.api("GET", f"/api/tasks/search?q={other}")
        own_ok = str(t_own) in json.dumps(hit_own) or own in json.dumps(hit_own)
        leak = str(t_other) in json.dumps(hit_other) and other in json.dumps(hit_other)
        found[u.p.key] = {"own": own_ok, "leak": leak}
        if not own_ok:
            problems.append(f"{u.p.key}'s search misses their own thread")
        if leak:
            problems.append(f"{u.p.key}'s search returns another person's thread")
    # UI: the task list search box.
    try:
        await a.page.goto(f"{a.base}/app/tasks", wait_until="networkidle")
        box = a.page.get_by_placeholder(re.compile("search tasks", re.I))
        await box.first.fill(word_a)
        await asyncio.sleep(2.0)
        txt = await a.page.inner_text("body")
        found["ui_own"] = word_a in txt or f"{ta}" in txt
        found["ui_leak"] = word_b in txt
        if not found["ui_own"]:
            problems.append("task-list search box does not show member-a's thread")
    except Exception as e:  # noqa: BLE001
        problems.append(f"task list search box unusable: {type(e).__name__}: "
                        f"{str(e).splitlines()[0][:150]}")
    if problems:
        raise CaseFail("; ".join(problems), found)
    return found


async def case_send_message(rig: Rig, prof: Profile) -> dict:
    """Every member, at the same time, sends a message from the composer in
    their own new thread; it lands and the reply is theirs."""
    users = [await rig.user(prof, p) for p in (OWNER, MEMBER_A, MEMBER_B)]

    async def one(u: User) -> dict:
        t = await new_task(u)
        n = await msg_count(u, t)
        text = f"hello from {u.p.key} {secrets.token_hex(2)}"
        await ui_post(u, t, text)
        r = await wait_reply(u, t, n)
        _, data = await u.api("GET", f"/api/tasks/{t}/messages")
        mine = [m for m in _msgs_of(data) if (m.get("body") or "").strip() == text]
        probs = _check_reply(r, u.p)
        if not mine:
            probs.append(f"{u.p.key}'s message is not in their thread")
        elif (mine[0].get("author") or "").lower() != u.p.email:
            probs.append(f"{u.p.key}'s message is attributed to {mine[0].get('author')}")
        # The reply is visible on the page they are looking at.
        with contextlib.suppress(Exception):
            await u.page.get_by_text(f"Hi {u.p.first}.").first.wait_for(timeout=10000)
        visible = await u.page.get_by_text(f"Hi {u.p.first}.").count() > 0
        if not visible:
            probs.append(f"{u.p.key} never SEES the reply on the thread page")
        return {"user": u.p.key, "task": t, "problems": probs}

    res = await asyncio.gather(*(one(u) for u in users))
    problems = [p for r in res for p in r["problems"]]
    if problems:
        raise CaseFail("; ".join(problems), {"runs": res})
    return {"runs": res}


async def case_guest_scope(rig: Rig, prof: Profile) -> dict:
    """The guest cannot start a thread, sees only the thread shared with
    them, and is answered as themselves there."""
    owner = await rig.user(prof, OWNER)
    g = await rig.user(prof, GUEST)
    private = await new_task(owner)
    shared_t = await new_task(owner)
    await share(owner, shared_t, GUEST)
    problems = []
    st, data = await g.api("POST", "/api/tasks", {})
    if st != 403:
        problems.append(f"guest could create a thread: {st} {str(data)[:100]}")
    _, lst = await g.api("GET", "/api/tasks")
    blob = json.dumps(lst)
    nums = set(int(x) for x in re.findall(r'"task_number":\s*(\d+)', blob))
    if private in nums:
        problems.append("guest's task list contains the owner's private thread")
    if shared_t not in nums:
        problems.append("guest's task list misses the thread shared with them")
    st, _ = await g.api("GET", f"/api/tasks/{private}/messages")
    if st == 200:
        problems.append("guest can read the owner's private thread")
    n = await msg_count(g, shared_t)
    await ui_post(g, shared_t, "a question from the guest")
    r = await wait_reply(g, shared_t, n)
    problems.extend(_check_reply(r, GUEST))
    if problems:
        raise CaseFail("; ".join(problems), {"private": private, "shared": shared_t})
    return {"private": private, "shared": shared_t}


CASES: dict[str, Callable] = {
    "shared_thread_identity": case_shared_thread_identity,
    "card_audience": case_card_audience,
    "connections_isolation": case_connections_isolation,
    "apps_catalog_full": case_apps_catalog_full,
    "apps_gallery_scope": case_apps_gallery_scope,
    "detached_job_starts": case_detached_job_starts,
    "pane_stream": case_pane_stream,
    "task_search": case_task_search,
    "send_message": case_send_message,
    "guest_scope": case_guest_scope,
}
# Cases that test the server, not the browser: one profile is enough.
SERVER_ONLY = {"detached_job_starts"}


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
async def run_all(rig: Rig, cases: list[str], profiles: list[Profile],
                  case_timeout: float) -> list[dict]:
    results: list[dict] = []
    for prof in profiles:
        for name in cases:
            if name in SERVER_ONLY and prof is not profiles[0]:
                continue
            label = f"{name}[{prof.key}]"
            t0 = time.time()
            try:
                ev = await asyncio.wait_for(CASES[name](rig, prof), timeout=case_timeout)
                results.append({"name": label, "status": "PASS",
                                "detail": prof.note, "evidence": ev,
                                "seconds": round(time.time() - t0, 1)})
            except CaseFail as e:
                results.append({"name": label, "status": "FAIL", "detail": str(e),
                                "known_bug": KNOWN_BUGS.get(name, ""),
                                "evidence": e.evidence,
                                "seconds": round(time.time() - t0, 1)})
            except asyncio.TimeoutError:
                results.append({"name": label, "status": "FAIL",
                                "detail": f"timed out after {case_timeout:.0f}s",
                                "known_bug": KNOWN_BUGS.get(name, ""),
                                "evidence": {}, "seconds": round(time.time() - t0, 1)})
            except Exception as e:  # noqa: BLE001
                results.append({"name": label, "status": "ERROR",
                                "detail": f"{type(e).__name__}: {e}"[:400],
                                "evidence": {"traceback": traceback.format_exc()[-1500:]},
                                "seconds": round(time.time() - t0, 1)})
    return results


async def _amain(args, repo: Path, spa: Path, tmp: Path) -> dict:
    from playwright.async_api import async_playwright
    from neo.core.storage import Store

    store = Store(Path(os.environ["NEO_STATE_DB"]))
    seed(store)
    _install_dns_guard()
    _install_graph_capture()
    with contextlib.suppress(Exception):
        _install_slack_capture()
    _patch_side_paths()
    # Pane targets live on this run's own loopback server; the operator
    # allow-list is how an instance permits an internal host.
    os.environ["NEO_PANE_INTERNAL_HOSTS"] = "127.0.0.1,localhost"
    import neo.web.routes.browser_session as bs
    _real_internal = bs._host_is_internal

    def _internal(host: str) -> bool:
        h = (host or "").strip("[]").lower().rstrip(".")
        if h in bs._pane_internal_allow():
            return False
        return _real_internal(host)
    bs._host_is_internal = _internal
    _real_dispatch = bs._dispatch_input

    async def _dispatch(cdp, msg, *a, **kw):
        # Evidence only: which input messages reached the CDP dispatcher.
        with CAP.lock:
            CAP.pane_inputs.append(str(msg.get("t")))
        try:
            r = await _real_dispatch(cdp, msg, *a, **kw)
            if os.environ.get("MU_E2E_DEBUG_PANE"):
                v = await cdp.send("Runtime.evaluate", {"returnByValue": True, "expression":
                    "location.href+'|'+(document.getElementById('box')||{}).value+'|'+scrollY+'|'+document.hasFocus()+'|'+document.visibilityState+'|'+(document.activeElement||{}).id+'|'+JSON.stringify(window.__ev)+'|'+innerWidth+'x'+innerHeight+'|'+document.documentElement.scrollHeight"})
                with CAP.lock:
                    CAP.pane_inputs.append("@" + str((v.get("result") or {}).get("value")))
            return r
        except Exception as e:  # noqa: BLE001
            with CAP.lock:
                CAP.pane_inputs.append(f"!{type(e).__name__}: {str(e)[:120]}")
            raise
    bs._dispatch_input = _dispatch

    sessions = SessionRig(store)
    web = WebRig(spa)
    profiles_wanted = [p.strip() for p in args.profiles.split(",") if p.strip()]
    async with async_playwright() as pw:
        browsers = Browsers(pw)
        await browsers.start(want_webkit="iphone" in profiles_wanted and not args.no_webkit)
        profiles = browsers.profiles(profiles_wanted)
        rig = Rig(web=web, browsers=browsers, store=store, tree=repo, tmp=tmp)
        try:
            # Everyone signs in at once: four contexts, concurrently.
            for prof in profiles:
                await asyncio.gather(*(rig.user(prof, p) for p in PERSONAS))
            results = await run_all(rig, args.cases, profiles, args.case_timeout)
        finally:
            for u in rig.users.values():
                with contextlib.suppress(Exception):
                    await u.ctx.close()
            await browsers.close()
    sessions.close()
    web.close()
    return {"results": results,
            "profiles": [{"key": p.key, "engine": p.engine, "note": p.note} for p in profiles],
            "webkit_error": browsers.webkit_error,
            "net_violations": sorted(set(CAP.net_violations)),
            "graph_calls": len(CAP.graph), "slack_calls": len(CAP.slack),
            "legacy_spawns": CAP.legacy_spawns, "brain_turns": len(CAP.brain)}


def format_table(report: dict) -> str:
    lines = [f"{'case':38} {'status':7} detail", "-" * 100]
    for c in report["cases"]:
        d = (c.get("detail") or "").replace("\n", " ")
        lines.append(f"{c['name'][:38]:38} {c['status']:7} {d[:180]}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=str(HARNESS_ROOT),
                    help="tree to import product code from (default: this one)")
    ap.add_argument("--spa", default="",
                    help="built SPA dir (default: <repo>/web/dist)")
    ap.add_argument("--cases", default=",".join(CASES))
    ap.add_argument("--profiles", default="desktop,iphone")
    ap.add_argument("--no-webkit", action="store_true",
                    help="emulate the iPhone on Chromium without trying WebKit")
    ap.add_argument("--case-timeout", type=float, default=120.0)
    ap.add_argument("--json", default="")
    ap.add_argument("--keep", action="store_true", help="keep the temp dir")
    ap.add_argument("--allow-known", action="store_true",
                    help="exit 0 when every failing case is in KNOWN_BUGS (CI has no "
                         "deploy commit to compare against; the promotion gate does)")
    args = ap.parse_args(argv)
    args.cases = [c.strip() for c in args.cases.split(",") if c.strip()]
    bad = [c for c in args.cases if c not in CASES]
    t0 = time.time()

    def emit(code: int, report: dict) -> int:
        report.setdefault("seconds", round(time.time() - t0, 1))
        report.setdefault("cost_usd", 0.0)
        print(format_table(report) if report.get("cases") else report.get("error", ""))
        print("MU_E2E_JSON " + json.dumps({k: v for k, v in report.items() if k != "cases"}
                                          | {"cases": [{k: c.get(k) for k in
                                                        ("name", "status", "detail")}
                                                       for c in report.get("cases", [])]}))
        if args.json:
            Path(args.json).write_text(json.dumps(report, indent=2, default=str))
        return code

    if bad:
        return emit(3, {"ok": False, "error": f"unknown cases: {bad}", "cases": []})
    repo = Path(args.repo).resolve()
    spa = Path(args.spa).resolve() if args.spa else repo / "web" / "dist"
    if not (spa / "index.html").is_file():
        return emit(3, {"ok": False, "cases": [],
                        "error": f"no built SPA at {spa} (build web/ or pass --spa)"})
    tmp = Path(tempfile.mkdtemp(prefix="mu-e2e-"))
    try:
        setup_env(repo, tmp)
        try:
            out = asyncio.run(_amain(args, repo, spa, tmp))
        except E2EUnavailable as e:
            return emit(3, {"ok": False, "cases": [], "error": f"unavailable: {e}"})
        cases = out.pop("results")
        # Blocked lookups (favicon fetches, a title model) are the DNS guard
        # doing its job: reported in the JSON, never a case failure. What
        # WOULD be a failure is an outbound send that reached a transport.
        ok = all(c["status"] in ("PASS", "FLAKY") for c in cases)
        for c in cases:
            base = c["name"].split("[", 1)[0]
            if c["status"] not in ("PASS", "FLAKY") and base in KNOWN_BUGS:
                c["known_bug"] = KNOWN_BUGS[base]
        unknown = [c["name"] for c in cases
                   if c["status"] not in ("PASS", "FLAKY") and not c.get("known_bug")]
        code = 0 if ok or (args.allow_known and not unknown) else 1
        return emit(code, {"ok": ok, "cases": cases, "unexpected_failures": unknown, **out})
    finally:
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
