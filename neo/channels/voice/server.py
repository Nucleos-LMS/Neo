"""Neo voice — the PSTN transport: Twilio Media Streams + Pipecat + Deepgram STT + ElevenLabs TTS.

This process carries words, it decides nothing. A call to the Neo number is
a task in the web app owned by the VERIFIED caller:

  POST /twilio/voice   Twilio webhook. The web app (``/api/calls``) validates
                       the Twilio signature and resolves the caller
                       (``neo.channels.voice.pstn.inbound``); unknown or
                       unverified callers hear a refusal and a hangup. A
                       verified call gets TwiML that opens a Media Stream to
                       /ws carrying a short-lived per-call token.
  WS   /ws             The media stream: Deepgram STT -> ``PstnBridgeProcessor``
                       (final transcripts become turns in the caller's task;
                       Neo's replies come back as speech) -> ElevenLabs TTS.
  GET  /health         Liveness + which keys are configured.

Run (the neo-voice unit does exactly this):
    uvicorn neo.channels.voice.server:app --host 127.0.0.1 --port 5061
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

# The repo root, for neo.* (newer uvicorn no longer puts cwd on sys.path).
_REPO = Path(__file__).resolve().parents[3]
if str(_REPO) not in sys.path:
    sys.path.append(str(_REPO))  # appended, as the old auth stub did

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response

from xml.sax.saxutils import quoteattr  # type: ignore

from neo.channels.voice.auth import (
    mint_ws_token,
    verify_ws_token,
    TRUSTED_PROXY,
    VOICE_PUBLIC_URL,
)
from neo.channels.voice import pstn as _pstn  # the call logic (pure asyncio, unit-tested)

# Secrets + settings come from the one instance env file; the phone agent's
# state (recordings/, canned_audio/, its db) lives under paths.voice_dir().
from neo.core import paths  # noqa: E402
paths.load_env()
HERE = paths.voice_dir()
for _sub in ("", "recordings", "canned_audio"):
    try:
        (HERE / _sub).mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

# ---- Pipecat imports ---------------------------------------------------------
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import EndFrame, TTSSpeakFrame
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from neo.channels.voice.recorder import build_serializer as _build_twilio_serializer
from pipecat.services.deepgram.stt import DeepgramSTTService, LiveOptions
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService
from pipecat.transports.websocket.fastapi import (
    FastAPIWebsocketParams,
    FastAPIWebsocketTransport,
)

# ---- Config ------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s pipecat | %(message)s",
)
log = logging.getLogger("pipecat-voice")


# ---- ElevenLabs WS error-surfacing wrapper -----------------------------------
# Wraps an async-iterable of raw WS messages from the ElevenLabs streaming TTS
# endpoint and emits ERROR-level logs for the two known failure modes that
# otherwise look like silence on the wire:
#   1. Explicit protocol errors (e.g. bad voice_id, bad auth) — JSON has an
#      "error" field plus optional "code"/"message".
#   2. Quota exhaustion / silent finals — JSON has audio=null with isFinal=true.
# Messages are yielded verbatim regardless of logging, so downstream consumers
# (pipecat's _receive_messages) keep behaving identically.
class _ElevenLabsErrorLoggingWS:
    def __init__(self, inner):
        self._inner = inner

    def __aiter__(self):
        return self._aiter()

    async def _aiter(self):
        async for raw in self._inner:
            try:
                msg = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else None
            except Exception:
                msg = None

            if isinstance(msg, dict):
                if msg.get("error") is not None or (
                    msg.get("code") not in (None, 200) and msg.get("audio") is None
                ):
                    log.error(
                        "elevenlabs WS protocol error: error=%s code=%s message=%s",
                        msg.get("error"),
                        msg.get("code"),
                        msg.get("message"),
                    )
                elif msg.get("isFinal") and msg.get("audio") is None:
                    log.error(
                        "elevenlabs WS final with no audio (likely quota exhausted) "
                        "contextId=%s",
                        msg.get("contextId"),
                    )

            yield raw


PORT = int(os.environ.get("PIPECAT_PORT", "5060"))
PIPECAT_WS_URL = os.environ.get("PIPECAT_WS_URL", "")  # e.g. wss://abc.ngrok.app/ws

ELEVEN_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
ELEVEN_VOICE_ID = os.environ.get("ELEVENLABS_VOICE_ID", "pFZP5JQG7iQjIQuC4Bku")  # Neo
ELEVEN_MODEL = os.environ.get("ELEVENLABS_MODEL", "eleven_turbo_v2_5")

DEEPGRAM_API_KEY = os.environ.get("DEEPGRAM_API_KEY", "")
DEEPGRAM_MODEL = os.environ.get("DEEPGRAM_MODEL", "nova-2-general")

TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")

# The assistant's spoken name comes from the org's settings (default "Neo").


def _org_people():
    try:
        from neo.domain import org_people
        return org_people
    except Exception:  # noqa: BLE001 — voice must never die on config
        return None


def _assistant_name() -> str:
    op = _org_people()
    return op.assistant_name() if op else "Neo"


app = FastAPI()


async def _start_twilio_dual_recording(call_sid: str) -> None:
    """Kick off Twilio-side dual-channel recording for the active call.

    Posts to /2010-04-01/Accounts/{AcctSid}/Calls/{CallSid}/Recordings.json
    with RecordingChannels=dual + RecordingTrack=both, so caller audio
    (track L) and Neo audio (track R) are captured cleanly for offline
    pause / turn-taking analysis. Fire-and-forget — failure to start
    recording must not break the call.

    Cost is roughly $0.0025/min.
    """
    import urllib.request as _ur
    import urllib.parse as _up
    import base64 as _b64

    url = (
        f"https://api.twilio.com/2010-04-01/Accounts/"
        f"{TWILIO_ACCOUNT_SID}/Calls/{call_sid}/Recordings.json"
    )
    body = _up.urlencode({
        "RecordingChannels": "dual",
        "RecordingTrack": "both",
    }).encode("utf-8")
    auth = _b64.b64encode(
        f"{TWILIO_ACCOUNT_SID}:{TWILIO_AUTH_TOKEN}".encode("utf-8")
    ).decode("ascii")
    req = _ur.Request(
        url, data=body, method="POST",
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        def _do() -> bytes:
            with _ur.urlopen(req, timeout=5) as resp:
                return resp.read()
        await asyncio.to_thread(_do)
        log.info("twilio dual recording started for %s", call_sid[:12])
    except Exception as e:
        log.warning("twilio recording start failed for %s: %s", call_sid[:12], e)


@app.get("/health")
async def health():
    return {
        "ok": True,
        "voice_id": ELEVEN_VOICE_ID,
        "deepgram_key_set": bool(DEEPGRAM_API_KEY),
        "elevenlabs_key_set": bool(ELEVEN_API_KEY),
        "ws_url_set": bool(PIPECAT_WS_URL),
    }


def _twiml(xml: str) -> Response:
    # Twilio honors TwiML only on 2xx, so refusals are 200 too.
    return Response(content=xml, media_type="text/xml", status_code=200)


async def _twilio_voice_unified(form_dict: dict, full_url: str, sig: str,
                                public_origin: str | None) -> Response:
    """Phase 2 of one-thread-many-transports (neo/web/routes/calls.py).

    the web app validates the Twilio signature and resolves the caller
    (phone_auth.resolve_caller — VERIFIED numbers only) in the brain's own
    process, then opens the call + task as that user. Anything else — unknown,
    unverified, anonymous, unsigned, guest, web app down — is a spoken refusal
    and a hangup. Never a default user. The turn token stays in THIS process
    (``_pstn.put_session``); Twilio only ever sees the L4 ws token.
    """
    call_sid = form_dict.get("CallSid", "")
    result = await asyncio.to_thread(_pstn.inbound, full_url, form_dict, sig)
    if not result.get("ok"):
        log.warning("PSTN unified REFUSED: %s (CallSid=%s)",
                    result.get("reason"), call_sid[:12])
        return _twiml(_pstn.refusal_twiml(result.get("reason") or "unverified"))
    if public_origin:
        ws_url = "wss://" + public_origin.split("://", 1)[-1].rstrip("/") + "/ws"
    else:
        ws_url = PIPECAT_WS_URL
    if not ws_url:
        log.error("PSTN unified: no WS URL; cannot stream")
        await asyncio.to_thread(_pstn.end, result["call_id"], result["token"], "no_ws_url")
        return _twiml(_pstn.refusal_twiml("unavailable"))
    _pstn.put_session(call_sid, result)
    log.info("PSTN unified call %s -> task %s", result["call_id"], result["task_number"])
    return _twiml(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Response>\n'
        '  <Connect>\n'
        f'    <Stream url={quoteattr(ws_url)}>\n'
        f'      <Parameter name="auth_token" value={quoteattr(mint_ws_token(call_sid))}/>\n'
        '      <Parameter name="pstn" value="1"/>\n'
        '    </Stream>\n'
        '  </Connect>\n'
        '</Response>'
    )


async def _run_unified_call(websocket, call_sid: str, transport, stt, tts) -> None:
    """The media stream of a unified PSTN call: STT -> /api/calls turns ->
    replies from the caller's own task -> TTS."""
    from neo.channels.voice.pstn_bridge import PstnBridgeProcessor

    session = _pstn.take_session(call_sid)
    if not session:
        log.warning("PSTN unified: no session for %s; closing", call_sid[:12])
        await websocket.close(code=4403, reason="no session")
        return
    bridge = PstnBridgeProcessor(session)
    pipeline = Pipeline([transport.input(), stt, bridge, tts, transport.output()])
    task = PipelineTask(pipeline, params=PipelineParams(
        allow_interruptions=True, audio_in_sample_rate=8000, audio_out_sample_rate=16000,
    ))
    name = (session.get("name") or "").strip()
    greeting = f"Hi{(' ' + name) if name else ''}, it's {_assistant_name()}. What can I do for you?"

    # Pipecat transport events for this call: greet on connect, end on hangup.
    async def _on_pstn_connected(_t, _client):
        await task.queue_frames([TTSSpeakFrame(greeting)])

    async def _on_pstn_disconnected(_t, _client):
        await task.queue_frames([EndFrame()])

    transport.add_event_handler("on_client_connected", _on_pstn_connected)
    transport.add_event_handler("on_client_disconnected", _on_pstn_disconnected)

    try:
        await PipelineRunner(handle_sigint=False).run(task)
    except Exception:
        log.exception("PSTN unified pipeline crashed")
    finally:
        await bridge.call.close("hangup")  # idempotent; writes the kind=call row
        log.info("PSTN unified call %s done (%s turns)", session["call_id"],
                 bridge.call.turns_posted)


@app.post("/twilio/voice")
async def twilio_voice(request: Request):
    """TwiML: tell Twilio to open a Media Stream against /ws.

    The web app validates the Twilio signature over the reconstructed public
    URL and resolves the caller; a refusal is spoken TwiML + hangup. A verified
    call gets a stream carrying a per-call bearer token (L4) that /ws checks.
    """
    if not PIPECAT_WS_URL:
        log.error("PIPECAT_WS_URL not set; Twilio cannot reach the WebSocket")

    # Twilio webhooks are application/x-www-form-urlencoded.
    form = await request.form()
    form_dict = dict(form)
    sig = request.headers.get("X-Twilio-Signature", "")
    # URL reconstruction priority:
    #   1. VOICE_PUBLIC_URL env (if set, pinned — most secure, recommended)
    #   2. X-Forwarded-Proto/Host (only if TRUSTED_PROXY=true — cloudflared/nginx)
    #   3. raw request URL (fallback; only safe when not behind a proxy)
    # NOTE: must include the query string. Twilio computes its signature over
    # the full URL it dialed; dropping query params here breaks the signature.
    qs = f"?{request.url.query}" if request.url.query else ""
    # URL reconstruction. PREFER the trusted proxy's X-Forwarded-Host: cloudflared
    # sets it to the public tunnel hostname, so deriving from it makes the service
    # immune to tunnel-URL churn — a quick-tunnel restart changes the hostname but
    # needs NO .env/code edit (the pinned VOICE_PUBLIC_URL/PIPECAT_WS_URL would
    # otherwise go stale and reject every call). The Twilio HMAC signature (checked
    # below against this same URL) remains the real auth, so trusting the forwarded
    # host here can't be abused — a spoofed host just fails signature validation.
    # Fall back to the pinned env, then the raw request URL.
    # cloudflared QUICK tunnels do NOT send X-Forwarded-Host — they preserve
    # the public hostname in the plain Host header (every real
    # call was rejected 'invalid signature' because this fell through to the
    # STALE pinned VOICE_PUBLIC_URL after a tunnel rotation). Behind the
    # trusted proxy, accept X-Forwarded-Host OR a non-local Host header; a
    # spoofed value still fails the HMAC, so this cannot be abused.
    fwd_host = None
    if TRUSTED_PROXY:
        fwd_host = request.headers.get("X-Forwarded-Host")
        if not fwd_host:
            _h = (request.headers.get("host") or "").split(",")[0].strip()
            if _h and not _h.startswith(("localhost", "127.", "0.0.0.0", "[::1]")):
                fwd_host = _h
    if fwd_host:
        fwd_proto = request.headers.get("X-Forwarded-Proto", "https")
        public_origin = f"{fwd_proto}://{fwd_host}"
        full_url = f"{public_origin}{request.url.path}{qs}"
    elif VOICE_PUBLIC_URL:
        public_origin = VOICE_PUBLIC_URL.rstrip("/")
        full_url = f"{public_origin}{request.url.path}{qs}"
    else:
        public_origin = None
        full_url = str(request.url)

    return await _twilio_voice_unified(form_dict, full_url, sig, public_origin)


# ---- WebSocket: Twilio Media Stream -> Pipecat pipeline ----------------------
@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket):
    # L4 token now arrives via TwiML <Parameter name="auth_token" .../> in
    # the Twilio start frame, NOT as a WS query param. We accept the
    # connection optimistically and validate the token after reading start.
    # (Earlier we tried query-param auth, but Twilio Media Streams strip
    # the WS-URL query string in some configurations — see commit log.)
    await websocket.accept()
    log.info("WebSocket connected (awaiting Twilio start frame for auth)")

    # Twilio sends "connected" then "start" before any media. We need the
    # streamSid + callSid from "start" to construct the serializer.
    try:
        first = await websocket.receive_text()
        first_evt = json.loads(first)
        if first_evt.get("event") != "connected":
            # Some Twilio test traffic skips "connected"; fall through if it's
            # already "start".
            start_evt = first_evt
        else:
            start_msg = await websocket.receive_text()
            start_evt = json.loads(start_msg)

        if start_evt.get("event") != "start":
            log.error("expected Twilio 'start' event, got %r", start_evt.get("event"))
            await websocket.close()
            return

        stream_sid = start_evt["start"]["streamSid"]
        call_sid = start_evt["start"].get("callSid", "")
        custom_params = start_evt["start"].get("customParameters", {}) or {}
        log.info("twilio start: streamSid=%s callSid=%s params=%s",
                 stream_sid, call_sid, sorted(custom_params.keys()))

        # L4 — token from TwiML <Parameter name="auth_token" .../>
        token = custom_params.get("auth_token", "")
        if not verify_ws_token(token, expected_call_sid=call_sid):
            log.warning(
                "REJECTED WS: token verification failed (token_set=%s call_sid=%s)",
                bool(token), call_sid[:12],
            )
            await websocket.close(code=4403, reason="unauthorized")
            return
        log.info("WS auth OK (call_sid=%s)", call_sid[:12])

        # Optional: kick off Twilio-side dual-channel recording for offline
        # pause / turn-taking analysis. Both legs (caller + Neo) captured
        # cleanly via Twilio's REST Recordings API. Enable with
        # TWILIO_DUAL_RECORD=true. Recordings retained ~30 days on Twilio.
        if os.environ.get("TWILIO_DUAL_RECORD", "false").lower() == "true":
            asyncio.create_task(_start_twilio_dual_recording(call_sid))
    except WebSocketDisconnect:
        log.info("ws disconnected before start")
        return
    except Exception:
        log.exception("failed reading twilio start frames")
        await websocket.close()
        return

    # When DIY_RECORD_CALLS=true, this returns a recording subclass that writes
    # outbound mu-law audio to recordings/<call_sid>.wav for offline post-mortem.
    serializer = _build_twilio_serializer(
        stream_sid=stream_sid,
        call_sid=call_sid,
        account_sid=TWILIO_ACCOUNT_SID,
        auth_token=TWILIO_AUTH_TOKEN,
    )

    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            vad_analyzer=SileroVADAnalyzer(),
            serializer=serializer,
        ),
    )

    # Deepgram endpointing controls how long to wait for silence before
    # marking a transcript `is_final`. Default is 10ms (way too aggressive,
    # ends a turn on the first comma-pause). 800ms is the industry sweet spot
    # (ElevenLabs Conv AI ~700ms, OpenAI Realtime ~500ms): tolerates short
    # mid-sentence pauses, still snappy on direct address.
    stt = DeepgramSTTService(
        api_key=DEEPGRAM_API_KEY,
        model=DEEPGRAM_MODEL,
        live_options=LiveOptions(
            endpointing=800,
            interim_results=True,
            utterance_end_ms=1500,
        ),
    )

    # Pipecat 1.1's ElevenLabsTTSService takes sample_rate, not output_format.
    # `output_format="ulaw_8000"` was silently dropped into **kwargs and ignored,
    # so TTS defaulted to 24 kHz PCM upstream. Use sample_rate=16000 (rock-solid
    # native ElevenLabs format); the TwilioFrameSerializer below resamples to
    # mu-law @ 8 kHz on the wire.
    tts = ElevenLabsTTSService(
        api_key=ELEVEN_API_KEY,
        settings=ElevenLabsTTSService.Settings(
            voice=ELEVEN_VOICE_ID,
            model=ELEVEN_MODEL,
        ),
        sample_rate=16000,
    )

    if custom_params.get("pstn") != "1":
        # Every TwiML this server issues carries pstn=1; a stream without it
        # was not opened by /twilio/voice and has no session to bind to.
        log.warning("REJECTED WS: stream without the pstn parameter (call_sid=%s)",
                    call_sid[:12])
        await websocket.close(code=4403, reason="no session")
        return
    await _run_unified_call(websocket, call_sid, transport, stt, tts)


def listen_host() -> str:
    from neo.core.config import setting as _setting
    return (_setting("VOICE_HOST") or os.environ.get("VOICE_HOST") or "127.0.0.1").strip()


# ---- Entrypoint --------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    # Loopback by default (cloudflared / nginx front it).
    # NEO_VOICE_HOST (or VOICE_HOST)=0.0.0.0 to listen on every interface on purpose.
    uvicorn.run("neo.channels.voice.server:app", host=listen_host(), port=PORT, log_level="info")
