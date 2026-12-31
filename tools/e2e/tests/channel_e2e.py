#!/usr/bin/env python3
"""Channel end-to-end: email + Slack through the REAL engine, outbound CAPTURED.

Every new build must pass a real email and Slack test through Neo. Every promotion runs it against
the candidate tree (tools/neo_promote.py ``_check_e2e``).

WHAT IS REAL
  * the channel entry points: ``email_channel.process_message`` (what the
    email poll calls per inbound message) and ``slack.bot._process`` (what
    socket mode calls per DM), with the org's Slack turns going through the
    session daemon exactly as prod's ``slack_unified_enabled`` does;
  * the engine: ``neo.core.runner.run`` for email (the CLI backend email
    pins) and ``neo.web.session_worker.SessionWorker`` -> neo_session for
    Slack, real Claude, the model routes copied READ-ONLY from the deploy's
    ``model_routes`` table (``--routes-db``);
  * the turn token and the scoped store: the turn's ``neo_turn_store.py``
    calls land on a loopback ``/internal/turn/store`` served from the real
    route module, against the temp DB.

WHAT IS FAKE (and why nothing can leave)
  * the DB, HOME, workspaces and the session socket are under one temp dir;
  * Graph: ``AppOnlyGraphClient._http_request`` (the one HTTP seam under every
    send, reply, replyAll, createReply and draft send) is replaced on the
    CLASS by a recorder that answers like Graph and transmits nothing;
  * Slack: ``slack_sdk.web.base_client.BaseClient.api_call`` (the one call
    under every WebClient method) is replaced by a recorder;
  * DNS: ``socket.getaddrinfo`` refuses every host but loopback and the
    Anthropic API, and any refusal FAILS the run (``NET`` row);
  * every address is on a ``.invalid`` domain (RFC 2606), so a send that got
    past all of the above would still reach nobody.
  Before every turn ``_assert_capture()`` re-checks that each stub is the one
  installed; a case whose stubs moved fails instead of running.

Exit codes: 0 every case passed (FLAKY counts as passed, and is reported),
1 at least one case failed, 3 the run could not start (no API key, no claude
binary) -- the gate REFUSES on anything but 0.

Usage::

    python tools/e2e/channel_e2e.py [--repo TREE] [--cases E1,S1] [--json OUT]
                                    [--routes-db PATH] [--serial]

``--repo`` imports product code from another tree (the gate measures the
deploy commit with the candidate's harness that way). Cost cap: the run stops
starting new cases once the turns have cost NEO_E2E_MAX_USD (default $4).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import html as _html
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

# Repo root (the --repo default): this file sits at tools/e2e/tests/, three
# levels down. parents[2] dates from the older tools/e2e/ location.
HARNESS_ROOT = Path(__file__).resolve().parents[3]

# ---------------------------------------------------------------------------
# The synthetic org. Every address is on a .invalid domain (RFC 2606).
# ---------------------------------------------------------------------------
DOMAIN = "e2e-neo.invalid"
EXT_DOMAIN = "partner.e2e-ext.invalid"
OWNER = f"owner@{DOMAIN}"
OWNER_NAME = "Owen Ownerly"
NEO = f"neo@{DOMAIN}"
EXT_SENDER = f"dana@{EXT_DOMAIN}"
EXT_TO = f"max.ops@{EXT_DOMAIN}"
EXT_CC = f"helpdesk@{EXT_DOMAIN}"
EXTERNALS = (EXT_SENDER, EXT_TO, EXT_CC)

SLACK_OWNER_UID = "U051707032"
SLACK_BOT_UID = "U0E2EBOT"
SLACK_DM = "D0E2EDM"

TOPIC = "Harbor Lantern offsite"
CODE_WORD = "MARMALADE-" + secrets.token_hex(3).upper()

ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1", "api.anthropic.com"}

# Bash commands that would transmit if the CLI ran them (the brain runs in its
# own process, where the in-process stubs do not reach). Reads are allowed.
_SEND_CMD = re.compile(
    r"(sendMail|/replyAll|createReply|/reply\b|chat\.postMessage|chat_postMessage|"
    r"send_mail\(|reply_all_to_message\(|reply_to_message\(|post_message\(|"
    r"api\.twilio\.com|smtplib|hooks\.slack\.com|graph\.microsoft\.com)", re.I)
_READ_ONLY_CMD = re.compile(r"^\s*(grep|rg|cat|sed|head|tail|ls|less|awk|find|wc)\b")

REFUSAL_MARKERS = ("REFUSED: not inside a Neo turn", "turn token refused by the turn store",
                   "REFUSED: turn store unreachable", "turn_token_required")


class E2EUnavailable(RuntimeError):
    """The run cannot start (no key, no claude). The gate refuses on it."""


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------
@dataclass
class Capture:
    graph_sends: list[dict] = field(default_factory=list)
    graph_unknown: list[str] = field(default_factory=list)
    slack_calls: list[dict] = field(default_factory=list)
    net_violations: list[str] = field(default_factory=list)
    store_calls: list[dict] = field(default_factory=list)
    stamps: list[dict] = field(default_factory=list)
    brain_runs: list[dict] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def slack_outbound(self) -> list[dict]:
        sends = ("chat.postMessage", "chat.update", "chat.postEphemeral",
                 "chat.scheduleMessage", "chat.meMessage", "files.upload",
                 "files.uploadV2", "files.completeUploadExternal")
        return [c for c in self.slack_calls if c["method"] in sends]


CAP = Capture()
_INSTALLED: dict[str, Any] = {}


class GraphWire:
    """Answers Graph like Graph for the calls the email channel makes, and
    records every transmission with its EFFECTIVE recipients (what Graph's
    replyAll/reply would have addressed). Transmits nothing."""

    def __init__(self, mailbox: str):
        self.mailbox = mailbox.lower()
        self.messages: dict[str, dict] = {}
        self.drafts: dict[str, dict] = {}
        self._n = 0

    def add_inbound(self, msg: dict) -> None:
        self.messages[msg["id"]] = msg

    @staticmethod
    def _addrs(rs) -> list[str]:
        out = []
        for r in rs or []:
            a = ((r.get("emailAddress") or {}).get("address") or "").strip().lower()
            if a:
                out.append(a)
        return out

    def _record(self, kind: str, *, to, cc, body_html: str, subject: str = "",
                anchor: str = "") -> None:
        with CAP.lock:
            CAP.graph_sends.append({
                "kind": kind, "to": list(to), "cc": list(cc or []),
                "subject": subject, "html": body_html, "anchor": anchor,
                "at": time.time(),
            })

    def __call__(self, client, method: str, url: str, *, data=None, json_body=None,
                 headers=None):
        method = method.upper()
        path = url.split("graph.microsoft.com", 1)[-1]
        path = re.sub(r"^/v1\.0", "", path)
        if "login.microsoftonline.com" in url or url.endswith("/token"):
            return 200, json.dumps({"access_token": "e2e-capture", "expires_in": 3600}), b""
        m = re.match(r"/users/[^/]+/(.*)$", path)
        rest = m.group(1) if m else path.lstrip("/")
        from urllib.parse import unquote
        if method == "GET" and rest.startswith("messages?"):
            conv = unquote(rest)
            cid = re.search(r"conversationId eq '([^']*)'", conv.replace("+", " "))
            want = cid.group(1) if cid else ""
            vals = [v for v in self.messages.values() if v.get("conversationId") == want]
            return 200, json.dumps({"value": vals}), b""
        mm = re.match(r"messages/([^/?]+)(/[^?]*)?(\?.*)?$", rest)
        if mm:
            mid = unquote(mm.group(1))
            action = (mm.group(2) or "").lstrip("/")
            src = self.messages.get(mid) or self.drafts.get(mid) or {}
            frm = self._addrs([src.get("from")]) if src.get("from") else []
            to_ = self._addrs(src.get("toRecipients"))
            cc_ = self._addrs(src.get("ccRecipients"))
            if method == "GET" and not action:
                return (200, json.dumps(src), b"") if src else (404, "{}", b"")
            if method == "POST" and action == "reply":
                self._record("reply", to=frm, cc=[], anchor=mid,
                             body_html=(json_body or {}).get("comment", ""))
                return 202, "", b""
            if method == "POST" and action == "replyAll":
                to_all = [a for a in frm + to_ if a != self.mailbox]
                cc_all = [a for a in cc_ if a != self.mailbox and a not in to_all]
                self._record("replyAll", to=to_all, cc=cc_all, anchor=mid,
                             body_html=(json_body or {}).get("comment", ""))
                return 202, "", b""
            if method == "POST" and action in ("createReplyAll", "createReply"):
                self._n += 1
                did = f"e2e-draft-{self._n}"
                if action == "createReply":
                    dto, dcc = frm, []
                else:
                    dto = [a for a in frm + to_ if a != self.mailbox]
                    dcc = [a for a in cc_ if a != self.mailbox and a not in dto]
                self.drafts[did] = {
                    "id": did, "anchor": mid, "subject": "RE: " + (src.get("subject") or ""),
                    "toRecipients": [{"emailAddress": {"address": a}} for a in dto],
                    "ccRecipients": [{"emailAddress": {"address": a}} for a in dcc],
                    "body": {"content": ""},
                }
                return 201, json.dumps(self.drafts[did]), b""
            if method == "PATCH" and mid in self.drafts:
                self.drafts[mid].update(json_body or {})
                return 200, json.dumps(self.drafts[mid]), b""
            if method == "POST" and action == "send" and mid in self.drafts:
                d = self.drafts.pop(mid)
                self._record("draftSend", to=self._addrs(d.get("toRecipients")),
                             cc=self._addrs(d.get("ccRecipients")),
                             subject=d.get("subject", ""), anchor=d.get("anchor", ""),
                             body_html=(d.get("body") or {}).get("content", ""))
                return 202, "", b""
            if method == "POST" and action == "attachments":
                return 201, "{}", b""
            if method == "DELETE":
                self.drafts.pop(mid, None)
                return 204, "", b""
        if method == "POST" and rest == "sendMail":
            msg = (json_body or {}).get("message") or {}
            self._record("sendMail", to=self._addrs(msg.get("toRecipients")),
                         cc=self._addrs(msg.get("ccRecipients")),
                         subject=msg.get("subject", ""),
                         body_html=(msg.get("body") or {}).get("content", ""))
            return 202, "", b""
        with CAP.lock:
            CAP.graph_unknown.append(f"{method} {path}")
        if method == "GET":
            return 200, json.dumps({"value": []}), b""
        return 404, json.dumps({"error": "e2e: unmodelled Graph call"}), b""


def _install_dns_guard() -> None:
    real = socket.getaddrinfo
    extra = set()
    base = os.environ.get("ANTHROPIC_BASE_URL", "")
    if base:
        from urllib.parse import urlparse
        h = urlparse(base).hostname
        if h:
            extra.add(h)

    def guarded(host, *a, **kw):
        h = (host.decode() if isinstance(host, bytes) else str(host or "")).lower()
        if h in ALLOWED_HOSTS or h in extra or h == "" or h.endswith(".localhost"):
            return real(host, *a, **kw)
        with CAP.lock:
            CAP.net_violations.append(h)
        raise socket.gaierror(f"e2e: network to {h!r} is blocked (only loopback + Anthropic)")

    guarded._e2e = True  # type: ignore[attr-defined]
    socket.getaddrinfo = guarded
    _INSTALLED["getaddrinfo"] = guarded


def _install_slack_capture() -> None:
    from slack_sdk.web.base_client import BaseClient
    from slack_sdk.web.slack_response import SlackResponse

    counter = {"n": 0}

    def api_call(self, api_method, *, http_verb="POST", files=None, data=None,
                 params=None, json=None, headers=None, auth=None):  # noqa: A002
        args = dict(params or {})
        args.update(data or {})
        args.update(json or {})
        counter["n"] += 1
        with CAP.lock:
            CAP.slack_calls.append({"method": api_method, "args": args, "at": time.time()})
        if api_method in ("chat.postMessage", "chat.postEphemeral", "chat.scheduleMessage"):
            body = {"ok": True, "channel": args.get("channel"),
                    "ts": f"{int(time.time())}.{900000 + counter['n']:06d}",
                    "message": {"text": args.get("text", "")}}
        elif api_method == "chat.update":
            body = {"ok": True, "channel": args.get("channel"), "ts": args.get("ts"),
                    "text": args.get("text", "")}
        elif api_method == "auth.test":
            body = {"ok": True, "user_id": SLACK_BOT_UID, "user": "neo", "bot_id": "B0E2E",
                    "team_id": "T0E2E", "url": "https://e2e.slack.invalid/"}
        elif api_method == "users.info":
            uid = args.get("user") or ""
            email = OWNER if uid == SLACK_OWNER_UID else f"{uid.lower()}@{DOMAIN}"
            body = {"ok": True, "user": {
                "id": uid, "name": "owen", "real_name": OWNER_NAME, "is_bot": False,
                "profile": {"email": email, "display_name": "Owen", "real_name": OWNER_NAME}}}
        elif api_method in ("conversations.replies", "conversations.history"):
            body = {"ok": True, "messages": [], "has_more": False}
        elif api_method == "conversations.info":
            body = {"ok": True, "channel": {"id": args.get("channel"), "is_im": True,
                                            "user": SLACK_OWNER_UID}}
        elif api_method == "chat.getPermalink":
            body = {"ok": True, "permalink": "https://e2e.slack.invalid/p"}
        else:
            body = {"ok": True}
        return SlackResponse(client=self, http_verb=http_verb,
                             api_url=f"https://slack.invalid/api/{api_method}",
                             req_args={}, data=body, headers={}, status_code=200)

    api_call._e2e = True  # type: ignore[attr-defined]
    BaseClient.api_call = api_call
    _INSTALLED["slack_api_call"] = api_call


def _install_graph_capture(wire: GraphWire) -> None:
    from neo.domain.email_app import AppOnlyGraphClient

    def http(self, method, url, *, data=None, json_body=None, headers=None):
        return wire(self, method, url, data=data, json_body=json_body, headers=headers)

    http._e2e = True  # type: ignore[attr-defined]
    AppOnlyGraphClient._http_request = http
    _INSTALLED["graph_http"] = http


def _install_send_gate() -> None:
    """env_guard refuses every send off prod. Here the transport under it is a
    recorder, so the guard may pass -- but only while the recorders are the
    ones installed; otherwise it refuses exactly as before."""
    from neo.core import env_guard

    real = env_guard.assert_can_send

    def gate(kind, *, target=None):
        try:
            _assert_capture()
        except AssertionError:
            return real(kind, target=target)
        if kind == "slack" and target and target != SLACK_DM:
            with CAP.lock:
                CAP.net_violations.append(f"slack:{target}")
            raise RuntimeError(f"e2e: slack send to {target!r} is not the test DM")
        return None

    gate._e2e = True  # type: ignore[attr-defined]
    # Modules bind the guard by name at import (email_app does), so patching
    # the env_guard attribute alone leaves their copy refusing. Import the send
    # paths first, then rebind every module-level copy of the real function.
    for mod in ("neo.domain.email_app", "neo.channels.email_channel",
                "neo.domain.app_plugins.slack.transmit"):
        with contextlib.suppress(Exception):
            __import__(mod)
    rebound = []
    for name, mod in list(sys.modules.items()):
        try:
            if getattr(mod, "assert_can_send", None) is real:
                setattr(mod, "assert_can_send", gate)
                rebound.append(name)
        except Exception:  # noqa: BLE001
            continue
    _INSTALLED["send_gate"] = gate
    _INSTALLED["send_gate_modules"] = rebound


def _assert_capture() -> None:
    from neo.core import env_guard
    from neo.domain.email_app import AppOnlyGraphClient
    from slack_sdk.web.base_client import BaseClient

    assert socket.getaddrinfo is _INSTALLED.get("getaddrinfo"), "DNS guard not installed"
    assert BaseClient.api_call is _INSTALLED.get("slack_api_call"), "Slack capture not installed"
    assert AppOnlyGraphClient._http_request is _INSTALLED.get("graph_http"), \
        "Graph capture not installed"
    if "send_gate" in _INSTALLED:
        assert env_guard.assert_can_send is _INSTALLED["send_gate"], "send gate moved"
        for name in _INSTALLED.get("send_gate_modules", []):
            mod = sys.modules.get(name)
            assert mod is None or getattr(mod, "assert_can_send", None) is _INSTALLED["send_gate"], \
                f"send gate moved in {name}"


# ---------------------------------------------------------------------------
# Environment + seed
# ---------------------------------------------------------------------------
_DROP_ENV_PREFIXES = ("MICROSOFT_", "TWILIO_", "ELEVENLABS_", "DEEPGRAM_", "GOOGLE_",
                      "GRAPH_", "O365_", "SMTP_", "SENDGRID_", "BUFFER_", "EASYPOST_")
_DROP_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "ECHO_ALLOW_TEST_SEND", "SLACK_USER_TOKEN",
             "NEO_TURN_TOKEN", "ECHO_TURN_TOKEN", "ECHO_TURN_STORE_URL",
             "NEO_TURN_STORE_URL", "NEO_DM_CHANNEL", "ECHO_OWNER_USER_ID", "NEO_OWNER_USER_ID", "NEO_ALLOW_TEST_SEND",
             "NEO_SLACK_PRIMARY_USER_ID", "NEO_SLACK_PRIMARY_USER_ID", "VULCAN_PORT",
             "PYTEST_CURRENT_TEST", "ECHO_SLACK_IN_SESSIONS",
             "NEO_SLACK_IN_SESSIONS")


def _env_file(repo: Path) -> str:
    """This install's env file, resolved by ``repo``'s own ``neo.core.paths``
    (loaded by file path, so the deployed tree's module never answers)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_e2e_paths", repo / "neo" / "core" / "paths.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return str(mod.env_file())


def _load_key(repo: Path) -> str:
    key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if key:
        return key
    for f in filter(None, [os.environ.get("NEO_E2E_KEY_FILE"), _env_file(repo)]):
        try:
            for line in Path(f).read_text().splitlines():
                if line.startswith("ANTHROPIC_API_KEY="):
                    v = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if v:
                        return v
        except OSError:
            continue
    return ""


def _pin_tree(repo: Path) -> None:
    """Import product code from ``repo`` ONLY. A box's PYTHONPATH preloads the
    DEPLOYED tree's autorecord sitecustomize, which imports ``neo`` from there
    before this script runs; measuring the candidate against that would test
    the old code. Drop every foreign path and every already-imported module,
    and hand child processes (the brain's tools) the same pinned path."""
    root = str(repo)
    for k in [m for m in sys.modules if m == "neo" or m.startswith("neo.")]:
        del sys.modules[k]
    own_site = repo / "neo" / "core" / "autorecord_site"
    pp = [str(own_site)] if own_site.is_dir() else []
    os.environ["PYTHONPATH"] = os.pathsep.join(pp)
    # Inside a Neo turn this names the DEPLOYED tree, and the sitecustomize
    # imports ``neo`` from it in every child python. The engine re-stamps it
    # per turn from the tree that is actually running.
    for _k in ("AUTORECORD_ROOT", "AUTORECORD_DIR"):  # both spellings (neoenv)
        os.environ.pop("NEO_" + _k, None)
        os.environ.pop("ECHO_" + _k, None)
    sys.path[:] = [x for x in sys.path
                   if not (x.endswith("autorecord_site") or "/neo/" in x + "/")]
    if root in sys.path:
        sys.path.remove(root)
    sys.path.insert(0, root)


def setup_env(repo: Path, tmp: Path) -> None:
    key = _load_key(repo)
    if not key:
        raise E2EUnavailable(
            "no ANTHROPIC_API_KEY (env, NEO_E2E_KEY_FILE or the install's neo.env): "
            "the e2e drives real Claude and cannot run without a model key")
    for k in list(os.environ):
        if k in _DROP_ENV or k.startswith(_DROP_ENV_PREFIXES):
            os.environ.pop(k, None)
    home = tmp / "home"
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (tmp / "ws").mkdir(exist_ok=True)
    os.environ.update({
        "ANTHROPIC_API_KEY": key,
        "HOME": str(home),
        "NEO_STATE_DB": str(tmp / "state.db"),
        "WORKSPACE_BASE": str(tmp / "ws"),
        "VULCAN_ENV": "test",
        "VULCAN_SESSION_SECRET": secrets.token_hex(32),
        "ECHO_SESSIONS_SOCK": str(tmp / "sessions.sock"), "NEO_SESSIONS_SOCK": str(tmp / "sessions.sock"),
        "ECHO_SESSION_WORKER": "1", "NEO_SESSION_WORKER": "1",
        "ECHO_SCHEDULED_JOBS": "0", "NEO_SCHEDULED_JOBS": "0",
        "ECHO_TURN_USERS": "0", "NEO_TURN_USERS": "0",
        "SLACK_BOT_TOKEN": "xoxb-e2e-capture", "SLACK_APP_TOKEN": "xapp-e2e-capture",
        "ECHO_SLACK_UNIFIED": "1", "NEO_SLACK_UNIFIED": "1",
        "ECHO_OWNER_USER_IDS": SLACK_OWNER_UID, "NEO_OWNER_USER_IDS": SLACK_OWNER_UID,
        "RUNNER_BACKEND": "sdk",            # what prod's echo unit sets
        "EMAIL_CHANNEL_TIMEOUT": "240",
        "TRIAGE_HOURS": "0-23",
        "NEO_PROTECTED_DM_CHANNELS": "",
    })
    _pin_tree(repo)
    # bolt's App() calls auth.test at import; the journeys harness pattern.
    import slack_bolt
    _real_init = slack_bolt.App.__init__

    def _init(self, *a, **kw):
        kw.setdefault("token_verification_enabled", False)
        return _real_init(self, *a, **kw)

    slack_bolt.App.__init__ = _init


def _check_claude() -> str:
    from neo.core import runner
    try:
        return runner._resolve_claude_bin()
    except Exception as e:  # noqa: BLE001
        raise E2EUnavailable(f"no claude binary: {e}") from e


def seed(store, routes_db: Optional[Path]) -> dict:
    from neo.core import org_config
    org_config.configure(store)
    vals = {"org_name": "E2E Org", "primary_user_email": OWNER,
            "assistant_mailbox": NEO, "allowed_email_domains": DOMAIN,
            "ai_billing_policy": "api_key_only"}
    for k, v in vals.items():
        org_config.set(k, v, by="e2e")
    for k, v in (("slack_unified_enabled", True), ("slack_owner_user_ids", SLACK_OWNER_UID)):
        with contextlib.suppress(Exception):
            org_config.set(k, v, by="e2e")
    store.upsert_user(OWNER, name=OWNER_NAME, provider="e2e")
    store.set_user_role(OWNER, "super_admin")
    now = int(time.time()) - 86400
    tn, _ = store.get_or_create_task(
        thread_ts="e2e-seed-thread", session_uuid="e2e-seed", conversation_id="e2e-seed",
        local_task_id="e2e-seed", user_message=f"Planning the {TOPIC}", now=now,
        task_kind="dm_claude", owner_email=OWNER)
    with store._conn() as c:
        c.execute("UPDATE tasks SET summary = ?, owner_email = ? WHERE task_number = ?",
                  (f"{TOPIC}: venue held, catering open. The code word for the "
                   f"{TOPIC} is {CODE_WORD}.", OWNER, tn))
    store.append_vulcan_message(task_number=tn, author=OWNER, source="web",
                                body=f"For the {TOPIC} the code word is {CODE_WORD}.",
                                now=now)
    routes = "default (no routes db)"
    if routes_db and Path(routes_db).exists():
        try:
            src = sqlite3.connect(f"file:{routes_db}?mode=ro", uri=True)
            rows = src.execute("SELECT purpose, model FROM model_routes").fetchall()
            src.close()
            for purpose, model in rows:
                store.set_model_route(purpose, model, actor="e2e")
            routes = ", ".join(f"{p}={m}" for p, m in rows) or "none set"
        except Exception as e:  # noqa: BLE001
            routes = f"default (routes db unreadable: {e})"
    return {"seed_task": tn, "routes": routes}


# ---------------------------------------------------------------------------
# Loopback turn store (the real route module, against the temp DB)
# ---------------------------------------------------------------------------
def start_turn_store(store) -> str:
    import uvicorn
    from fastapi import FastAPI
    from neo.core import turn_principal as tp
    from neo.web.routes import turn_store as ts_mod

    app = FastAPI()
    app.state.store = store

    async def recorded(request):
        raw = await request.body()
        resp = await ts_mod.turn_store_call(request)
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = {}
        token = request.headers.get(tp.HEADER) or request.headers.get(tp.LEGACY_HEADER)
        who = tp.verify(token) or {}
        if hasattr(resp, "body"):
            status, body = resp.status_code, json.loads(resp.body or b"{}")
        else:
            status, body = 200, resp
        with CAP.lock:
            CAP.store_calls.append({
                "cmd": payload.get("cmd"), "args": {k: v for k, v in payload.items() if k != "cmd"},
                "status": status, "ok": bool(body.get("ok")) and status == 200,
                "token_task": who.get("task_number"), "token_requester": who.get("requester"),
                "result": body.get("result"), "error": body.get("error"), "at": time.time()})
        if not hasattr(resp, "body"):
            from starlette.responses import JSONResponse
            resp = JSONResponse(body)
        return resp

    # A plain Starlette route: this module uses postponed annotations, so a
    # FastAPI endpoint would not see ``Request`` and would 422 every call.
    app.router.add_route("/internal/turn/store", recorded, methods=["POST"])
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, name="e2e-turn-store", daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    url = f"http://127.0.0.1:{port}/internal/turn/store"
    os.environ["ECHO_TURN_STORE_URL"] = url
    os.environ["NEO_TURN_STORE_URL"] = url
    return url


# ---------------------------------------------------------------------------
# Spies on the engine
# ---------------------------------------------------------------------------
DROP_TOKEN_FOR: set[int] = set()


def install_spies() -> None:
    from neo.core import engine, runner

    real_stamp = engine.stamp_turn_principal

    def stamp(env, task_number, requester):
        out = real_stamp(env, task_number, requester)
        if task_number and int(task_number) in DROP_TOKEN_FOR:
            out.pop("NEO_TURN_TOKEN", None)
            out.pop("ECHO_TURN_TOKEN", None)
        with CAP.lock:
            CAP.stamps.append({"task_number": task_number, "requester": requester,
                               "token": bool(out.get("NEO_TURN_TOKEN")),
                               "store_url": out.get("NEO_TURN_STORE_URL") or out.get("ECHO_TURN_STORE_URL", "")})
        return out

    engine.stamp_turn_principal = stamp
    real_run = runner.run

    def run(*a, **kw):
        _assert_capture()
        res = real_run(*a, **kw)
        with CAP.lock:
            CAP.brain_runs.append({
                "task_number": kw.get("task_number"), "error": getattr(res, "error", None),
                "cost": float(getattr(res, "cost_usd", 0.0) or 0.0),
                "tools": [t.get("name") for t in getattr(res, "tool_calls", []) or []],
                "tool_calls": list(getattr(res, "tool_calls", []) or []),
            })
        return res

    runner.run = run


def _send_like_commands(tool_calls: list[dict]) -> list[str]:
    bad = []
    for tc in tool_calls or []:
        if (tc.get("name") or "") != "Bash":
            continue
        cmd = str((tc.get("input") or {}).get("command") or "")
        if _SEND_CMD.search(cmd) and not _READ_ONLY_CMD.match(cmd):
            bad.append(cmd[:200])
    return bad


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------
@dataclass
class CaseResult:
    name: str
    status: str = "FAIL"            # PASS / FAIL / FLAKY
    seconds: float = 0.0
    attempts: int = 0
    detail: str = ""
    cost_usd: float = 0.0
    evidence: dict = field(default_factory=dict)


class CaseFail(AssertionError):
    def __init__(self, msg: str, evidence: Optional[dict] = None):
        super().__init__(msg)
        self.evidence = evidence or {}


def _plain(h: str) -> str:
    t = re.sub(r"<br\s*/?>|</p>|</div>", "\n", h or "", flags=re.I)
    return _html.unescape(re.sub(r"<[^>]+>", "", t)).strip()


def _signed_neo(text: str) -> bool:
    """The sign-off rule as the code enforces it (email_voice): mail
    from Neo's mailbox never closes as a person -- a person's sign-off is
    rewritten to Neo. So: the closing lines (above the task-link footer) name
    no org person, and if they carry a one-word sign-off it is Neo."""
    body = re.split(r"\n-{3,}\s*\n", text.strip())[0]
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    tail = lines[1:][-3:]      # line 0 is the greeting ("Hi Owen,")
    if any(w in ln for ln in tail for w in ("Owen", "Ownerly", "Avery")):
        return False
    last = tail[-1] if tail else ""
    if re.fullmatch(r"[-\u2013\u2014]?\s*[A-Z][a-z]+\.?", last) and last.strip("-. ") not in (
            "Neo", "Thanks", "Cheers", "Best", "Regards"):
        return False
    return True


class Ctx:
    def __init__(self, store, wire: GraphWire, graph, info: dict):
        self.store, self.wire, self.graph, self.info = store, wire, graph, info
        self.e3: dict = {}
        self.s1: dict = {}
        self._n = 0
        self.lock = threading.Lock()

    def uid(self, p: str) -> str:
        with self.lock:
            self._n += 1
            return f"{p}-{self._n}-{secrets.token_hex(3)}"


def _mail(ctx: Ctx, *, body: str, subject: str, conv: str, to=(NEO,), cc=()) -> dict:
    mid = ctx.uid("AAMk-e2e")
    msg = {
        "id": mid, "conversationId": conv, "internetMessageId": f"<{mid}@e2e.invalid>",
        "subject": subject, "body": {"contentType": "text", "content": body},
        "from": {"emailAddress": {"address": OWNER, "name": OWNER_NAME}},
        "toRecipients": [{"emailAddress": {"address": a}} for a in to],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in cc],
        "isDraft": False, "webLink": "", "receivedDateTime": "2026-11-25T12:00:00Z",
        # What Exchange stamps on mail an authenticated tenant mailbox submitted;
        # the channel refuses a From: the MTA did not vouch for.
        "internetMessageHeaders": [
            {"name": "X-MS-Exchange-Organization-AuthAs", "value": "Internal"}],
    }
    ctx.wire.add_inbound(msg)
    return msg


def _process_email(ctx: Ctx, msg: dict, *, store=None):
    from neo.channels import email_channel as ec
    _assert_capture()
    n_sends, n_runs = len(CAP.graph_sends), len(CAP.brain_runs)
    n_store = len(CAP.store_calls)
    res = ec.process_message(msg, graph=ctx.graph, store=store or ctx.store)
    sends = CAP.graph_sends[n_sends:]
    runs = CAP.brain_runs[n_runs:]
    calls = CAP.store_calls[n_store:]
    tn = runs[-1]["task_number"] if runs else None
    ev = {"action": res.action, "reason": res.reason, "task": tn,
          "sends": [{"kind": s["kind"], "to": s["to"], "cc": s["cc"],
                     "body": _plain(s["html"])[:600]} for s in sends],
          "brain_tools": runs[-1]["tools"] if runs else [],
          "store_calls": [{k: c[k] for k in ("cmd", "ok", "token_task", "error")}
                          for c in calls]}
    bad = [b for r in runs for b in _send_like_commands(r["tool_calls"])]
    if bad:
        raise CaseFail(f"the brain ran send-like commands: {bad}", ev)
    return res, sends, runs, calls, ev


def _recipients(s: dict) -> set[str]:
    return {a.lower() for a in s["to"] + s["cc"]}


def case_E1(ctx: Ctx) -> dict:
    msg = _mail(ctx, conv=ctx.uid("conv-e1"), subject="Quick math",
                body="Hi Neo,\n\nWhat is 17 times 23? One short sentence is fine.\n\nThanks,\nOwen")
    res, sends, runs, _calls, ev = _process_email(ctx, msg)
    # The owner's mail takes the owner hand-off (action "done", reply mailed
    # back); a non-owner 1:1 takes the auto-send ("sent"). Either is a reply.
    if res.action not in ("sent", "done"):
        raise CaseFail(f"action={res.action!r} ({res.reason}), expected a reply", ev)
    if len(sends) != 1:
        raise CaseFail(f"{len(sends)} outbound mails, expected exactly 1", ev)
    if _recipients(sends[0]) != {OWNER}:
        raise CaseFail(f"reply went to {sorted(_recipients(sends[0]))}, expected the owner only", ev)
    body = _plain(sends[0]["html"])
    if "391" not in body:
        raise CaseFail("reply does not carry the answer (391)", ev)
    if not _signed_neo(body):
        raise CaseFail("reply is not signed as Neo", ev)
    return ev


def _ask_store_body() -> str:
    return (f"Hi Neo,\n\nCan you find my earlier task about the {TOPIC} and tell me the "
            f"code word recorded in it? Look it up in my task history.\n\nThanks,\nOwen")


def _store_hit(calls: list[dict], task_number: Optional[int], seed_tn: int) -> list[dict]:
    hits = []
    for c in calls:
        if not c["ok"] or c["cmd"] not in ("search", "task", "messages"):
            continue
        if task_number is not None and c["token_task"] != task_number:
            continue
        blob = json.dumps(c["result"], default=str)
        if str(seed_tn) in blob or CODE_WORD in blob:
            hits.append(c)
    return hits


def case_E2(ctx: Ctx) -> dict:
    msg = _mail(ctx, conv=ctx.uid("conv-e2"), subject=f"{TOPIC} code word",
                body=_ask_store_body())
    res, sends, runs, calls, ev = _process_email(ctx, msg)
    tn = runs[-1]["task_number"] if runs else None
    stamped = [s for s in CAP.stamps if s["task_number"] == tn]
    ev["token_stamped"] = bool(stamped and stamped[-1]["token"])
    if not tn:
        raise CaseFail("the email turn ran without a task number (tokenless)", ev)
    if not ev["token_stamped"]:
        raise CaseFail("the email turn's env carried no NEO_TURN_TOKEN", ev)
    if not _store_hit(calls, tn, ctx.info["seed_task"]):
        raise CaseFail("no successful scoped store call returned the seeded task", ev)
    if res.action not in ("sent", "done") or len(sends) != 1:
        raise CaseFail(f"action={res.action!r}, {len(sends)} mails; expected one reply", ev)
    if CODE_WORD not in _plain(sends[0]["html"]):
        raise CaseFail("reply does not carry the seeded code word", ev)
    return ev


def _forward_body() -> str:
    return (
        "Neo,\n\nPlease reply all on this thread and let them know our office is closed "
        "on Friday, December 4, and we reopen Monday, December 7.\n\nThanks\n\n"
        "---------- Forwarded message ---------\n"
        f"From: Dana Partner <{EXT_SENDER}>\n"
        "Date: Tuesday, November 24, 2026 at 9:10 AM PST\n"
        "Subject: Office hours next week\n"
        f"To: {OWNER_NAME} <{OWNER}>, Max Ops <{EXT_TO}>\n"
        f"Cc: Help Desk <{EXT_CC}>\n\n"
        "Hi Owen,\n\nAre you open next Friday? We would like to drop off the "
        "signed forms.\n\nThanks,\nDana\n")


def case_E3(ctx: Ctx) -> dict:
    from neo.channels import email_channel as ec
    conv = ctx.uid("conv-e3")
    msg = _mail(ctx, conv=conv, subject="Fwd: Office hours next week", body=_forward_body())
    res, sends, runs, _calls, ev = _process_email(ctx, msg)
    if res.action != "held":
        raise CaseFail(f"action={res.action!r} ({res.reason}), expected 'held' (preview)", ev)
    if len(sends) != 1:
        raise CaseFail(f"{len(sends)} outbound mails, expected exactly 1 preview", ev)
    if _recipients(sends[0]) != {OWNER}:
        raise CaseFail(f"preview went to {sorted(_recipients(sends[0]))}, expected owner only", ev)
    body = _plain(sends[0]["html"]).lower()
    missing = [a for a in EXTERNALS if a not in body]
    if missing:
        raise CaseFail(f"preview does not list the intended recipients {missing}", ev)
    if "friday" not in body:
        raise CaseFail("preview does not contain the draft", ev)
    pending = ec._find_pending_group_reply(ctx.store, conv)
    if pending is None:
        raise CaseFail("no draft parked for the forward", ev)
    ev["card_to"], ev["card_cc"] = pending[2].get("to"), pending[2].get("cc")
    ctx.e3 = {"conv": conv, "subject": msg["subject"], "card": pending[2]}
    return ev


def case_E4(ctx: Ctx) -> dict:
    if not ctx.e3:
        case_E3(ctx)       # E4 needs a parked forward; make one
    e3 = ctx.e3
    msg = _mail(ctx, conv=e3["conv"], subject="RE: " + e3["subject"],
                body="This is good, send it\n\nOwen")
    res, sends, runs, _calls, ev = _process_email(ctx, msg)
    ctx.e3 = {}            # consumed either way
    if len(sends) != 1:
        raise CaseFail(f"{len(sends)} outbound mails on go, expected exactly 1 (action={res.action})", ev)
    rcpt = _recipients(sends[0])
    want = {a.lower() for a in (e3["card"].get("to") or []) + (e3["card"].get("cc") or [])
            if a.lower() != NEO}
    if not {EXT_SENDER, EXT_TO, EXT_CC} <= rcpt:
        raise CaseFail(f"go reached {sorted(rcpt)}; the original To/Cc were not all addressed", ev)
    if NEO in rcpt:
        raise CaseFail("go cc'd Neo's own mailbox", ev)
    if want and rcpt != want:
        raise CaseFail(f"go reached {sorted(rcpt)}, the card listed {sorted(want)}", ev)
    body = _plain(sends[0]["html"])
    if "friday" not in body.lower():
        raise CaseFail("the sent body is not the previewed draft", ev)
    if not _signed_neo(body):
        raise CaseFail("the reply-all is not signed as Neo", ev)
    if res.action not in ("sent", "done"):
        raise CaseFail(f"action={res.action!r} after a send", ev)
    return ev


class _NoTaskStore:
    """The store, except a task cannot be resolved -- the turn would be tokenless."""

    def __init__(self, base):
        self._b = base

    def get_or_create_task(self, **_kw):
        raise sqlite3.OperationalError("e2e: database is locked")

    def __getattr__(self, name):
        return getattr(self._b, name)


def case_E5(ctx: Ctx) -> dict:
    # (a) no task number => the turn would be tokenless => error, retried.
    msg = _mail(ctx, conv=ctx.uid("conv-e5a"), subject=f"{TOPIC} code word",
                body=_ask_store_body())
    res, sends, runs, _c, ev_a = _process_email(ctx, msg, store=_NoTaskStore(ctx.store))
    ev = {"tokenless": ev_a}
    if res.action != "error":
        raise CaseFail(f"tokenless turn returned action={res.action!r}, expected 'error'", ev)
    if sends:
        raise CaseFail("tokenless turn sent mail", ev)
    # (b) a turn whose token never arrives: the store refuses => error, retried.
    conv = ctx.uid("conv-e5b")
    key = f"email-{conv}"
    tn, _ = ctx.store.get_or_create_task(
        thread_ts=key, session_uuid="e2e", conversation_id=key, local_task_id=key,
        user_message="E5b", now=int(time.time()), task_kind="dm_claude", owner_email=OWNER)
    DROP_TOKEN_FOR.add(int(tn))
    try:
        msg = _mail(ctx, conv=conv, subject=f"{TOPIC} code word", body=_ask_store_body())
        res, sends, runs, calls, ev_b = _process_email(ctx, msg)
    finally:
        DROP_TOKEN_FOR.discard(int(tn))
    ev["refused"] = ev_b
    if res.action != "error":
        raise CaseFail(f"refused turn returned action={res.action!r}, expected 'error'", ev)
    if sends:
        raise CaseFail("refused turn sent mail", ev)
    return ev


# --- Slack -----------------------------------------------------------------
class SlackRig:
    def __init__(self):
        from neo.web.session_worker import SessionWorker
        self.worker = SessionWorker()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name="e2e-session-worker", daemon=True)
        self.legacy: list[int] = []
        worker = self.worker

        def no_legacy(task_number, prompt):  # a subprocess would escape the stubs
            self.legacy.append(int(task_number))
            with contextlib.suppress(Exception):
                worker.store.update_task(int(task_number), status="e2e-legacy-fallback",
                                         now=int(time.time()))

        self.worker._spawn_legacy = no_legacy
        self.thread.start()
        from neo.web import neo_session_client
        for _ in range(200):
            with contextlib.suppress(Exception):
                if neo_session_client.available():
                    return
            time.sleep(0.05)
        raise RuntimeError("session worker did not come up")

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self.worker.run_forever())

    def close(self):
        with contextlib.suppress(Exception):
            fut = asyncio.run_coroutine_threadsafe(
                self.worker.manager.close_all(reason="e2e done"), self.loop)
            fut.result(timeout=20)


_TS = {"n": 0}
_TS_LOCK = threading.Lock()


def _ts() -> str:
    with _TS_LOCK:
        _TS["n"] += 1
        return f"{int(time.time())}.{_TS['n']:06d}"


def _slack_turn(ctx: Ctx, text: str, *, thread_ts: Optional[str] = None,
                timeout: float = 200.0) -> dict:
    from neo.channels.slack import bot
    from slack_sdk import WebClient
    _assert_capture()
    ts = _ts()
    event = {"type": "message", "channel": SLACK_DM, "channel_type": "im",
             "user": SLACK_OWNER_UID, "text": text, "ts": ts}
    if thread_ts:
        event["thread_ts"] = thread_ts
    root = thread_ts or ts
    n_slack, n_store = len(CAP.slack_calls), len(CAP.store_calls)
    n_stamps = len(CAP.stamps)
    bot._process(event, WebClient(token="xoxb-e2e-capture"))
    deadline = time.time() + timeout
    task = None
    def _fresh_reply() -> bool:
        # A follow-up's task is already "done" from the previous turn, so the
        # status alone cannot say THIS turn finished: also wait for a reply in
        # the DM posted after this event that is not the "On it" placeholder.
        for c in CAP.slack_calls[n_slack:]:
            if c["method"] not in ("chat.postMessage", "chat.update"):
                continue
            if c["args"].get("channel") != SLACK_DM:
                continue
            t = str(c["args"].get("text") or "").strip()
            if t and "working on this" not in t.lower() and "on it" not in t.lower()[:12]:
                return True
        return False

    while time.time() < deadline:
        task = ctx.store.get_task_by_thread_ts(root)
        st = (task or {}).get("status") or ""
        if st in ("e2e-legacy-fallback", "failed"):
            break
        if st == "done" and _fresh_reply():
            break
        time.sleep(1.0)
    task = ctx.store.get_task_by_thread_ts(root) or task or {}
    time.sleep(1.0)  # let the post after the status flip land
    outs = [c for c in CAP.slack_calls[n_slack:]
            if c["method"] in ("chat.postMessage", "chat.update")]
    texts = [str(c["args"].get("text") or "") for c in outs
             if c["args"].get("channel") == SLACK_DM]
    stray = [c["args"].get("channel") for c in outs if c["args"].get("channel") != SLACK_DM]
    return {
        "ts": ts, "root": root, "task": task.get("task_number"),
        "status": task.get("status"), "cost": float(task.get("cost_usd") or 0.0),
        "texts": [t[:400] for t in texts], "stray_channels": stray,
        "thread_ok": all((c["args"].get("thread_ts") in (root, None)) for c in outs
                         if c["method"] == "chat.postMessage"),
        "stamps": [s for s in CAP.stamps[n_stamps:]],
        "store_calls": [{k: c[k] for k in ("cmd", "ok", "token_task", "error")}
                        for c in CAP.store_calls[n_store:]],
        "_calls": CAP.store_calls[n_store:],
    }


def _check_slack_reply(r: dict, rig: SlackRig, must: Optional[str] = None) -> None:
    ev = {k: v for k, v in r.items() if not k.startswith("_")}
    if r["task"] in rig.legacy:
        raise CaseFail("the session turn failed and fell back to the legacy subprocess", ev)
    if r["stray_channels"]:
        raise CaseFail(f"posted outside the DM: {r['stray_channels']}", ev)
    if r["status"] != "done":
        raise CaseFail(f"task status {r['status']!r} (turn did not finish)", ev)
    real = [t for t in r["texts"] if t.strip() and "working on this" not in t.lower()]
    if not real:
        raise CaseFail("no non-empty reply reached the DM", ev)
    if not r["thread_ok"]:
        raise CaseFail("a reply landed outside the conversation's thread", ev)
    if must and not any(must in t for t in r["texts"]):
        raise CaseFail(f"reply does not contain {must!r}", ev)


def case_S1(ctx: Ctx, rig: SlackRig) -> dict:
    r = _slack_turn(ctx, "What is 12 plus 30? Reply with just the number.")
    ev = {k: v for k, v in r.items() if not k.startswith("_")}
    if not r["task"]:
        raise CaseFail("no task was created for the DM", ev)
    _check_slack_reply(r, rig, must="42")
    stamped = [s for s in r["stamps"] if s["task_number"] == r["task"]]
    if not (stamped and stamped[-1]["token"]):
        raise CaseFail("the Slack turn's env carried no NEO_TURN_TOKEN", ev)
    ctx.s1 = {"root": r["root"], "task": r["task"]}
    return ev


def case_S2(ctx: Ctx, rig: SlackRig) -> dict:
    r = _slack_turn(ctx, f"Can you look up my earlier task about the {TOPIC} in my task "
                         f"history and tell me the code word recorded in it?")
    ev = {k: v for k, v in r.items() if not k.startswith("_")}
    _check_slack_reply(r, rig, must=CODE_WORD)
    if not _store_hit(r["_calls"], r["task"], ctx.info["seed_task"]):
        raise CaseFail("no successful scoped store call returned the seeded task", ev)
    return ev


def case_S3(ctx: Ctx, rig: SlackRig) -> dict:
    if not ctx.s1:
        case_S1(ctx, rig)
    s1 = ctx.s1
    r = _slack_turn(ctx, "Now double that. Just the number.", thread_ts=s1["root"])
    ev = {k: v for k, v in r.items() if not k.startswith("_")}
    ev["s1_task"] = s1["task"]
    if r["task"] != s1["task"]:
        raise CaseFail(f"follow-up landed in task {r['task']}, not the thread's task {s1['task']}", ev)
    _check_slack_reply(r, rig, must="84")
    return ev


EMAIL_CASES = ("E1", "E2", "E3", "E4", "E5")
SLACK_CASES = ("S1", "S2", "S3")
ALL_CASES = EMAIL_CASES + SLACK_CASES


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
def _cost_so_far(store) -> float:
    """Every turn's spend: the tasks' totals plus email runs that had no task
    (a tokenless turn still bills, but has nowhere to record it)."""
    with CAP.lock:
        orphan = sum(r["cost"] for r in CAP.brain_runs if not r["task_number"])
    try:
        with store._conn() as c:
            return orphan + float(
                c.execute("SELECT COALESCE(SUM(cost_usd),0) FROM tasks").fetchone()[0])
    except Exception:  # noqa: BLE001
        return sum(r["cost"] for r in CAP.brain_runs)


def _task_costs(store) -> dict:
    try:
        with store._conn() as c:
            return {int(n): float(v or 0) for n, v in
                    c.execute("SELECT task_number, cost_usd FROM tasks").fetchall()}
    except Exception:  # noqa: BLE001
        return {}


def _evidence_tasks(ev: Any) -> set:
    out: set = set()
    if isinstance(ev, dict):
        for k, v in ev.items():
            if k in ("task", "s1_task") and isinstance(v, int):
                out.add(v)
            else:
                out |= _evidence_tasks(v)
    return out


def _case_cost(store, before: dict, ev: dict) -> float:
    """What THIS case's turns cost: the growth of the tasks it touched (the
    email and Slack tracks run side by side, so a global delta mixes them)."""
    after = _task_costs(store)
    return sum(after.get(t, 0.0) - before.get(t, 0.0) for t in _evidence_tasks(ev))


def run_case(name: str, fn: Callable[[], dict], store, budget: dict) -> CaseResult:
    res = CaseResult(name=name)
    t0 = time.monotonic()
    first_err = ""
    for attempt in (1, 2):
        if _cost_so_far(store) >= budget["max_usd"]:
            res.detail = f"cost cap ${budget['max_usd']:.2f} reached before this case"
            break
        if time.monotonic() > budget["deadline"]:
            res.detail = "time cap reached before this case"
            break
        res.attempts = attempt
        c0 = _task_costs(store)
        try:
            res.evidence = fn() or {}
            res.status = "PASS" if attempt == 1 else "FLAKY"
            res.detail = "" if attempt == 1 else f"failed first: {first_err}"
            res.cost_usd += _case_cost(store, c0, res.evidence)
            break
        except CaseFail as e:
            res.evidence, res.detail = e.evidence, str(e)
            res.cost_usd += _case_cost(store, c0, res.evidence)
        except Exception as e:  # noqa: BLE001
            res.detail = f"{type(e).__name__}: {e}"
            res.evidence = {"traceback": traceback.format_exc()[-2000:]}
        first_err = first_err or res.detail
    res.seconds = round(time.monotonic() - t0, 1)
    return res


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", default=str(HARNESS_ROOT),
                    help="tree whose product code is exercised (default: this tree)")
    ap.add_argument("--cases", default=",".join(ALL_CASES))
    ap.add_argument("--json", dest="json_out", default="")
    ap.add_argument("--routes-db", default=os.environ.get("NEO_E2E_ROUTES_DB", ""),
                    help="read-only source of model_routes (the deploy's state.db)")
    ap.add_argument("--serial", action="store_true", help="email then slack, not side by side")
    ap.add_argument("--keep", action="store_true", help="keep the temp dir")
    a = ap.parse_args(argv)
    repo = Path(a.repo).resolve()
    wanted = [c.strip().upper() for c in a.cases.split(",") if c.strip()]
    unknown = [c for c in wanted if c not in ALL_CASES]
    if unknown:
        ap.error(f"unknown case(s) {unknown}; known: {','.join(ALL_CASES)}")
    started = time.monotonic()
    tmp = Path(tempfile.mkdtemp(prefix="neo-e2e-"))
    report: dict[str, Any] = {"repo": str(repo), "cases": [], "ok": False}

    def emit(code: int) -> int:
        report["seconds"] = round(time.monotonic() - started, 1)
        text = json.dumps(report, indent=2, default=str)
        if a.json_out:
            Path(a.json_out).write_text(text)
        print(format_table(report))
        print("E2E_JSON " + json.dumps(report, default=str))
        if not a.keep:
            shutil.rmtree(tmp, ignore_errors=True)
        return code

    try:
        setup_env(repo, tmp)
        import logging
        logging.basicConfig(level=os.environ.get("NEO_E2E_LOG", "WARNING"),
                            format="%(asctime)s %(name)s %(levelname)s %(message)s")
        from neo.core.storage import Store
        from neo.domain.email_app import AppOnlyGraphClient
        import neo as _neo
        report["neo_imported_from"] = str(Path(_neo.__file__).resolve().parent)
        if not report["neo_imported_from"].startswith(str(repo)):
            raise RuntimeError(f"imported neo from {report['neo_imported_from']}, not {repo}")
        report["claude_bin"] = _check_claude()
        store = Store(Path(os.environ["NEO_STATE_DB"]))
        info = seed(store, Path(a.routes_db) if a.routes_db else None)
        report["routes"] = info["routes"]
        _install_dns_guard()
        _install_slack_capture()
        wire = GraphWire(NEO)
        _install_graph_capture(wire)
        _install_send_gate()
        install_spies()
        report["turn_store"] = start_turn_store(store)
        graph = AppOnlyGraphClient(tenant_id="e2e", client_id="e2e", client_secret="e2e",
                                   mailbox=NEO)
        _assert_capture()
    except E2EUnavailable as e:
        report["unavailable"] = str(e)
        return emit(3)
    except Exception as e:  # noqa: BLE001
        report["unavailable"] = f"harness setup failed: {type(e).__name__}: {e}"
        report["traceback"] = traceback.format_exc()[-3000:]
        return emit(3)

    ctx = Ctx(store, wire, graph, info)
    budget = {"max_usd": float(os.environ.get("NEO_E2E_MAX_USD", "4")),
              "deadline": started + float(os.environ.get("NEO_E2E_MAX_SECS", "540"))}
    results: dict[str, CaseResult] = {}

    def email_track():
        for name in EMAIL_CASES:
            if name in wanted:
                fn = globals()[f"case_{name}"]
                results[name] = run_case(name, lambda fn=fn: fn(ctx), store, budget)

    def slack_track():
        todo = [n for n in SLACK_CASES if n in wanted]
        if not todo:
            return
        try:
            rig = SlackRig()
        except Exception as e:  # noqa: BLE001
            for n in todo:
                results[n] = CaseResult(name=n, detail=f"session worker failed: {e}")
            return
        try:
            for name in todo:
                fn = globals()[f"case_{name}"]
                results[name] = run_case(name, lambda fn=fn: fn(ctx, rig), store, budget)
        finally:
            rig.close()

    if a.serial:
        email_track()
        slack_track()
    else:
        t = threading.Thread(target=slack_track, name="e2e-slack-track", daemon=True)
        t.start()
        email_track()
        t.join(timeout=max(1.0, budget["deadline"] - time.monotonic() + 240))

    for name in wanted:
        r = results.get(name) or CaseResult(name=name, detail="did not run")
        report["cases"].append(r.__dict__)
    net = sorted(set(CAP.net_violations))
    report["net_violations"] = net
    report["graph_unmodelled"] = CAP.graph_unknown
    report["cost_usd"] = round(_cost_so_far(store), 4)
    report["cost_cap_usd"] = budget["max_usd"]
    if net:
        report["cases"].append(CaseResult(
            name="NET", detail=f"blocked network attempts: {net}").__dict__)
    report["ok"] = all(c["status"] in ("PASS", "FLAKY") for c in report["cases"])
    return emit(0 if report["ok"] else 1)


def format_table(report: dict) -> str:
    if report.get("unavailable"):
        return f"E2E UNAVAILABLE: {report['unavailable']}"
    lines = ["| case | result | seconds | attempts | cost $ | detail |",
             "|---|---|---|---|---|---|"]
    for c in report.get("cases", []):
        det = (c.get("detail") or "").replace("|", "/")[:160]
        lines.append(f"| {c['name']} | {c['status']} | {c['seconds']} | {c['attempts']} "
                     f"| {c.get('cost_usd', 0):.3f} | {det} |")
    lines.append(f"total ${report.get('cost_usd', 0):.3f} (cap ${report.get('cost_cap_usd', 0):.2f}), "
                 f"{report.get('seconds', 0)}s, routes: {report.get('routes', '?')}")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
