"""PSTN as a thin transport (phase 2 of "one thread, many transports").

``neo/web/routes/calls.py`` defines the model: a transport may only (a) put the
human's turns into the task and (b) deliver Neo's replies in its own medium.
Phase 1 was the browser. This module is the shared, dependency-light half of
phase 2 — the phone — used by BOTH processes involved in a call:

* ``neo/web/routes/pstn.py`` (the brain's process) authenticates an inbound
  call and mints the call + task AS THE VERIFIED CALLER, in-process, through
  the same ``create_web_task`` / ``start_web_call`` the web call uses;
* ``neo/channels/voice/server.py`` (the audio process — Twilio Media Stream,
  Deepgram STT, ElevenLabs TTS) asks the web app to do that, then posts each spoken
  turn as a BODY-MODE turn into the ordinary ``POST /api/calls/{id}/turn``,
  reads replies off the ordinary ``GET /api/tasks/{n}/messages?since=`` poll, and ends
  with the ordinary ``POST /api/calls/{id}/end`` (which writes the
  ``kind='call'`` summary row). It authenticates to those routes with a
  turn token for the call's task + caller over loopback — the same
  ``X-Neo-Turn-Token`` path every turn uses — so there is no second brain,
  no second thread shape and no new auth surface.

WHY THIS PLACEMENT. The brain is the composer (``_run_composer_message``),
which lives in the web app; the audio stack (pipecat + Silero VAD per 20 ms frame)
lives in the phone agent and stays there, because running VAD in the web app's event
loop would put Neo's main app behind a per-call CPU load (and prod failures
are loop HANGS — the web app has a stall watchdog for exactly that). So the audio
process never decides anything: it carries words in and words out.

This is the ONLY call path: the phone agent process has no brain of its
own (the old fast-brain / Slack-thread voice agent was removed).

FAIL CLOSED. An unknown, unverified, malformed or anonymous caller, an
unsigned webhook, a guest, or an unreachable web app all get the same polite
spoken refusal and a hangup — never a default user.
"""
from __future__ import annotations

from neo.core.legacy_names import msg_is_owner
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Optional
from xml.sax.saxutils import escape

log = logging.getLogger("neo.voice.pstn")

REFUSAL = ("This number isn't verified for Neo. "
           "Add it under Settings, Phone numbers.")
UNATTESTED = ("The phone company could not confirm that this call really comes from "
              "your number, so I can't open your account. "
              "Please use the Neo app, or call from another phone.")
UNAVAILABLE = "Sorry, Neo can't take calls right now. Please try again later."
GUEST = ("Guest accounts can't start new conversations by phone. "
         "Ask the person who shared a thread with you.")
PERMISSION = ("Neo needs your permission before it can use its voice services. "
              "Open the Neo app, go to Settings, General, A I companies, "
              "and then call again.")
TOKEN_TTL_SECS = 4 * 3600
SESSION_TTL_SECS = 120  # webhook -> media stream connect is seconds


def say_hangup_twiml(message: str) -> str:
    """<Say> one sentence, then <Hangup/>. Text is XML-escaped."""
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f"<Response><Say>{escape(message)}</Say><Hangup/></Response>")


def refusal_twiml(reason: str = "unverified") -> str:
    if reason == "guest":
        return say_hangup_twiml(GUEST)
    if reason == "ai_permission":
        return say_hangup_twiml(PERMISSION)
    if reason == "unattested":
        return say_hangup_twiml(UNATTESTED)
    if reason == "unavailable":
        return say_hangup_twiml(UNAVAILABLE)
    return say_hangup_twiml(REFUSAL)


def vulcan_base() -> str:
    explicit = (os.environ.get("PSTN_VULCAN_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    port = (os.environ.get("VULCAN_PORT") or "8443").strip() or "8443"
    return f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# In-memory hand-off from the webhook to the media stream (same process).
# The turn token NEVER goes to Twilio: the TwiML carries only the call SID's
# L4 ws token; the WS looks its session up here by call SID.
# ---------------------------------------------------------------------------
_SESSIONS: dict[str, dict] = {}
_SESSIONS_LOCK = threading.Lock()


def put_session(call_sid: str, session: dict) -> None:
    now = time.time()
    with _SESSIONS_LOCK:
        for k in [k for k, v in _SESSIONS.items() if now - v.get("_at", 0) > SESSION_TTL_SECS]:
            _SESSIONS.pop(k, None)
        _SESSIONS[call_sid] = {**session, "_at": now}


def take_session(call_sid: str) -> Optional[dict]:
    """The session for ``call_sid`` (once), or None if absent/expired."""
    with _SESSIONS_LOCK:
        s = _SESSIONS.pop(call_sid or "", None)
    if not s or time.time() - s.get("_at", 0) > SESSION_TTL_SECS:
        return None
    return s


# ---------------------------------------------------------------------------
# Loopback client — what the audio process calls. Synchronous (urllib) so it
# has no dependency beyond stdlib; the async server wraps it in to_thread.
# ---------------------------------------------------------------------------
def _request(method: str, path: str, *, body: Optional[dict] = None,
             token: Optional[str] = None, timeout: float = 15.0) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Neo-Turn-Token"] = token
    req = urllib.request.Request(vulcan_base() + path, data=data,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    try:
        out = json.loads(raw or b"{}")
    except ValueError:
        out = {}
    return status, out if isinstance(out, dict) else {}


def inbound(url: str, params: dict, signature: str) -> dict:
    """Ask the web app to authenticate this webhook and open the call.

    Returns the web app's dict: ``{ok: True, call_id, task_number, token}`` or
    ``{ok: False, reason}``. Any transport failure is ``unavailable`` —
    fail closed, the caller hears a refusal."""
    try:
        status, out = _request("POST", "/api/pstn/inbound", body={
            "url": url, "params": dict(params), "signature": signature or "",
        })
    except Exception as e:  # noqa: BLE001
        log.warning("pstn inbound: web app unreachable: %s", type(e).__name__)
        return {"ok": False, "reason": "unavailable"}
    if status == 200 and out.get("ok") and out.get("token") and out.get("call_id"):
        return out
    return {"ok": False, "reason": out.get("reason") or "unavailable"}


def post_turn(call_id: str, token: str, body: str) -> dict:
    status, out = _request("POST", f"/api/calls/{call_id}/turn",
                           body={"body": body}, token=token)
    if status != 200:
        log.warning("pstn turn on %s refused: %s %s", call_id, status, out.get("error"))
    return out


def stamp_reply(call_id: str, token: str, turn_id: int, reply_ms: int) -> None:
    try:
        _request("POST", f"/api/calls/{call_id}/turn/{int(turn_id)}/reply",
                 body={"reply_ms": int(reply_ms)}, token=token, timeout=5)
    except Exception:  # noqa: BLE001 — instrumentation only
        pass


def poll(task_number: int, token: str, since_id: int) -> dict:
    status, out = _request("GET", f"/api/tasks/{int(task_number)}/messages?since={int(since_id)}",
                           token=token, timeout=10)
    return out if status == 200 else {}


def end(call_id: str, token: str, reason: str = "hangup") -> dict:
    try:
        _, out = _request("POST", f"/api/calls/{call_id}/end",
                          body={"reason": reason}, token=token)
        return out
    except Exception as e:  # noqa: BLE001
        log.warning("pstn end %s failed: %s", call_id, type(e).__name__)
        return {}


# ---------------------------------------------------------------------------
# What to say out loud
# ---------------------------------------------------------------------------
_MARKER = re.compile(r"\[(?:DRAFT_CARD|CONNECT_CARD|[A-Z_]{3,}):\s*\{.*?\}\]", re.S)
_CODE = re.compile(r"```.*?```", re.S)
_LINK = re.compile(r"\[([^\]]+)\]\((?:[^)]+)\)")
_URL = re.compile(r"https?://\S+")
_MD = re.compile(r"(\*\*|__|`|^#+\s*|^\s*[-*]\s+|^\s*>\s?)", re.M)
MAX_SPOKEN_CHARS = 700


def speakable(msg: dict) -> Optional[str]:
    """The text to read aloud for one projected thread row, or None.

    Only Neo's own replies are spoken: never the caller's turns (they said
    them), never other humans', tool rows, progress/status chips or the call
    summary. A draft card is announced, not read — its content is on screen.
    """
    author = (msg.get("author") or "").lower()
    kind = msg.get("kind") or "message"
    if msg_is_owner(msg) or msg.get("is_participant"):
        return None
    if author not in ("echo", "vulcan"):
        return None
    if kind == "draft":
        meta = msg.get("draft_meta") or {}
        t = str(meta.get("type") or "").lower() if isinstance(meta, dict) else ""
        if t in ("progress", "status", "thread", "app", "browser", "otp", "pane"):
            return None
        return "I put a draft in the thread for you to review."
    if kind != "message":
        return None
    text = msg.get("body") or ""
    text = _MARKER.sub(" ", text)
    text = _CODE.sub(" (code is in the thread) ", text)
    text = _LINK.sub(r"\1", text)
    text = _URL.sub("a link", text)
    text = _MD.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    if len(text) > MAX_SPOKEN_CHARS:
        cut = text[:MAX_SPOKEN_CHARS]
        dot = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        text = (cut[:dot + 1] if dot > 200 else cut.rsplit(" ", 1)[0]) + \
            " The rest is in the thread."
    return text


# ---------------------------------------------------------------------------
# One live phone call, transport-side: words in, words out. Pure asyncio (no
# pipecat) so it is testable without audio; neo/channels/voice/pstn_bridge.py is
# the thin FrameProcessor adapter around it.
# ---------------------------------------------------------------------------
class CallSession:
    """Coalesce final transcripts into turns, post them, speak replies.

    ``client`` is anything with this module's ``post_turn / poll / end /
    stamp_reply`` (tests pass a fake; production passes this module).
    ``speak`` is an ``async (text) -> None`` that queues TTS.
    """

    def __init__(self, session: dict, speak, *, client=None,
                 coalesce_sec: float = 1.0, poll_sec: float = 1.0):
        import sys as _sys

        self.call_id = session["call_id"]
        self.task_number = int(session["task_number"])
        self._token = session["token"]
        self._speak = speak
        self._client = client or _sys.modules[__name__]
        self._coalesce = coalesce_sec
        self._poll_sec = poll_sec
        self._buf: list[str] = []
        self._flush_task = None
        self._poll_task = None
        self._last_id = 0
        self._pending: Optional[tuple[int, float]] = None  # (turn_id, t0)
        self._closed = False
        self.turns_posted = 0

    # -- in --------------------------------------------------------------
    def on_transcript(self, text: str) -> None:
        """A FINAL transcript segment. Debounced: a pause shorter than
        ``coalesce_sec`` continues the same turn."""
        import asyncio

        text = (text or "").strip()
        if not text or self._closed:
            return
        self._buf.append(text)
        if self._flush_task and not self._flush_task.done():
            self._flush_task.cancel()
        self._flush_task = asyncio.ensure_future(self._flush_later())

    async def _flush_later(self) -> None:
        import asyncio

        try:
            await asyncio.sleep(self._coalesce)
        except asyncio.CancelledError:
            return
        await self.flush()

    async def flush(self) -> None:
        import asyncio

        if not self._buf:
            return
        body, self._buf = " ".join(self._buf), []
        t0 = time.monotonic()
        try:
            out = await asyncio.to_thread(self._client.post_turn,
                                          self.call_id, self._token, body)
        except Exception as e:  # noqa: BLE001 — a dropped turn must not kill the call
            log.warning("pstn %s: turn post failed: %s", self.call_id, type(e).__name__)
            return
        if out.get("ok"):
            self.turns_posted += 1
            if out.get("turn_id") is not None:
                self._pending = (int(out["turn_id"]), t0)

    # -- out -------------------------------------------------------------
    def start(self) -> None:
        import asyncio

        if self._poll_task is None:
            self._poll_task = asyncio.ensure_future(self._poll_loop())

    async def poll_once(self) -> int:
        """Fetch new thread rows, speak Neo's. Returns how many were spoken."""
        import asyncio

        out = await asyncio.to_thread(self._client.poll, self.task_number,
                                      self._token, self._last_id)
        spoken = 0
        for m in out.get("messages") or []:
            try:
                mid = int(m.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if mid <= self._last_id:
                continue
            self._last_id = mid
            text = speakable(m)
            if not text:
                continue
            if self._pending:
                turn_id, t0 = self._pending
                self._pending = None
                ms = int((time.monotonic() - t0) * 1000)
                await asyncio.to_thread(self._client.stamp_reply,
                                        self.call_id, self._token, turn_id, ms)
            await self._speak(text)
            spoken += 1
        return spoken

    async def _poll_loop(self) -> None:
        import asyncio

        while not self._closed:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                return
            except Exception as e:  # noqa: BLE001
                log.debug("pstn %s poll failed: %s", self.call_id, type(e).__name__)
            try:
                await asyncio.sleep(self._poll_sec)
            except asyncio.CancelledError:
                return

    # -- end -------------------------------------------------------------
    async def close(self, reason: str = "hangup") -> dict:
        """Post any words still buffered, stop polling, end the call (which
        writes the thread's kind='call' summary row). Idempotent."""
        import asyncio

        if self._closed:
            return {}
        if self._flush_task and not self._flush_task.done():
            self._flush_task.cancel()
        await self.flush()
        self._closed = True
        if self._poll_task:
            self._poll_task.cancel()
        try:
            return await asyncio.to_thread(self._client.end, self.call_id,
                                           self._token, reason)
        except Exception:  # noqa: BLE001
            return {}
