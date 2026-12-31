"""/api/voice-sessions — upload side of the hands-free SESSION RECORDER.

Opt-in recording of voice sessions for debugging, per account. The SPA records the
hands-free mic, every TTS clip, an event timeline and DOM snapshots, and
batches them here. Storage/layout/retention live in neo/core/voice_sessions.py;
Neo reads sessions back with tools/voice_session.py.

    GET  /api/voice-sessions/status                 {enabled}
    POST /api/voice-sessions/{sid}/batch            JSON {meta?, events[], snapshots[]}
    POST /api/voice-sessions/{sid}/blob?kind=mic|tts&t=<ms>&seq=<n>&clip=<id>
                                                    raw audio body
    POST /api/voice-sessions/optin                  {email, on}  SUPER ADMIN
    GET  /api/voice-sessions/list[?email=]          own sessions; any user's: SUPER ADMIN
    GET  /api/voice-sessions/{sid}/export[?email=]  the session dir as .tar.gz (same rule)

READ-BACK: the web service runs as ROOT, so sessions land in
root's home (voice-sessions/), mode 0700 — unreadable by the service user that runs
tools/voice_session.py. The first real sessions were recorded and nobody could
open them. Reading back now goes through the service itself: ``list`` +
``export`` over loopback with the turn token (``voice_session.py pull``).

Every upload re-checks the caller's own ``voice_debug_recording`` setting
SERVER-SIDE and 403s without it — the client's flag only decides whether to
try. The setting itself is writable only through /optin (super admin) or the
tools command; PATCH /api/settings refuses the key.
"""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from neo.core import voice_sessions as vs
from .auth import _user_from_session

router = APIRouter(prefix="/api/voice-sessions")
log = logging.getLogger("neo.web.voice_sessions")

_SUPER_ROLES = ("super_admin", "owner")


def _base(request: Request):
    store = request.app.state.store
    return getattr(store, "_base", store)


def _email(request: Request) -> str | None:
    user = _user_from_session(request)
    if not user:
        return None
    return (user.get("email") or "").strip().lower() or None


def _gate(request: Request):
    """(email, None) when the caller is signed in AND opted in; else
    (None, error response)."""
    email = _email(request)
    if not email:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    if not vs.enabled_for(_base(request), email):
        return None, JSONResponse({"error": "recording_not_enabled"},
                                  status_code=403)
    return email, None


@router.get("/status")
def voice_sessions_status(request: Request):
    email = _email(request)
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    return JSONResponse({"enabled": vs.enabled_for(_base(request), email),
                         "retention_days": vs.RETENTION_DAYS})


@router.post("/optin")
async def voice_sessions_optin(request: Request):
    email = _email(request)
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    base = _base(request)
    try:
        role = ((base.get_user(email) or {}).get("role") or "").strip().lower()
    except Exception:  # noqa: BLE001 — fail CLOSED on an unreadable role
        role = ""
    if role not in _SUPER_ROLES:
        return JSONResponse({"error": "super_admin_required"}, status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    target = (body.get("email") or "").strip().lower()
    if not target or "@" not in target:
        return JSONResponse({"error": "email_required"}, status_code=400)
    on = bool(body.get("on", True))
    stored = base.set_voice_debug_recording(target, on, now=int(time.time()))
    log.info("voice_sessions: %s set voice_debug_recording=%s for %s",
             email, stored, target)
    return JSONResponse({"ok": True, "email": target,
                         "voice_debug_recording": stored})


def _reader(request: Request):
    """(email whose sessions to read, None) or (None, error). Your own
    sessions need only sign-in; anyone else's needs super admin."""
    email = _email(request)
    if not email:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    target = (request.query_params.get("email") or "").strip().lower() or email
    if target == email:
        return target, None
    try:
        role = ((_base(request).get_user(email) or {}).get("role") or "").strip().lower()
    except Exception:  # noqa: BLE001 — fail CLOSED on an unreadable role
        role = ""
    if role not in _SUPER_ROLES:
        return None, JSONResponse({"error": "super_admin_required"}, status_code=403)
    return target, None


@router.get("/list")
def voice_sessions_list(request: Request):
    target, err = _reader(request)
    if err:
        return err
    try:
        udir = vs.SessionStore(target).user_dir
    except ValueError:
        return JSONResponse({"error": "bad_email"}, status_code=400)
    out = []
    if udir.is_dir():
        for sd in sorted(udir.iterdir()):
            if not sd.is_dir() or not vs.SESSION_ID_RE.match(sd.name):
                continue
            try:
                st = sd.stat()
                out.append({"id": sd.name, "bytes": vs.dir_bytes(sd),
                            "mtime": int(st.st_mtime)})
            except OSError:
                continue
    return JSONResponse({"email": target, "sessions": out})


@router.get("/{session_id}/export")
def voice_sessions_export(session_id: str, request: Request):
    target, err = _reader(request)
    if err:
        return err
    if not vs.SESSION_ID_RE.match(session_id):
        return JSONResponse({"error": "bad_session_id"}, status_code=400)
    try:
        sd = vs.SessionStore(target).session_dir(session_id)
    except ValueError:
        return JSONResponse({"error": "bad_request"}, status_code=400)
    if not sd.is_dir():
        return JSONResponse({"error": "not_found"}, status_code=404)
    import io
    import tarfile
    from fastapi.responses import Response
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        # Regular files only, named relative to the session: no symlinks, no
        # absolute paths for the reader to trip over.
        for f in sorted(sd.rglob("*")):
            if f.is_file() and not f.is_symlink():
                tar.add(str(f), arcname=str(f.relative_to(sd)), recursive=False)
    log.info("voice_sessions: %s exported %s/%s", _email(request), target, session_id)
    return Response(buf.getvalue(), media_type="application/gzip",
                    headers={"Content-Disposition": f'attachment; filename="{session_id}.tar.gz"'})


@router.post("/{session_id}/batch")
async def voice_sessions_batch(session_id: str, request: Request):
    email, err = _gate(request)
    if err:
        return err
    if not vs.SESSION_ID_RE.match(session_id):
        return JSONResponse({"error": "bad_session_id"}, status_code=400)
    raw = await request.body()
    if len(raw) > vs.MAX_EVENTS_BYTES:
        return JSONResponse({"error": "too_large"}, status_code=413)
    try:
        import json
        body = json.loads(raw or b"{}")
    except ValueError:
        return JSONResponse({"error": "bad_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad_json"}, status_code=400)
    vs.maybe_purge()
    try:
        got = vs.SessionStore(email).append_batch(session_id, body)
    except vs.QuotaExceeded as e:
        return JSONResponse({"error": "quota", "which": str(e)}, status_code=507)
    except ValueError:
        return JSONResponse({"error": "bad_request"}, status_code=400)
    got["tts"] = _copy_tts_clips(email, session_id, body.get("events"))
    return JSONResponse({"ok": True, **got})


def _copy_tts_clips(email: str, session_id: str, events) -> int:
    """Neo's side of the conversation: a ``tts_play`` event names the stash
    key of the clip the phone is playing, and the audio is copied from the
    server's own TTS stash (neo/web/tts.py) — nothing re-uploaded over
    cellular. A clip already stored (a replayed paragraph) is not copied
    twice. Never fails the batch."""
    if not isinstance(events, list):
        return 0
    try:
        from neo.web import tts
    except Exception:  # noqa: BLE001
        return 0
    saved = 0
    st = vs.SessionStore(email)
    for e in events:
        if not isinstance(e, dict) or e.get("type") != "tts_play":
            continue
        key = str(e.get("tts_key") or "")
        if not vs.CLIP_ID_RE.match(key):
            continue
        clip = vs.clip_id_for_key(key)
        try:
            if st.has_clip(session_id, clip):
                continue
            audio = tts.stashed_audio(key, owner=email)
            if not audio:
                continue
            st.save_blob(session_id, "tts", audio, mime="audio/mpeg",
                         t=int(e.get("t") or 0), clip=clip)
            saved += 1
        except vs.QuotaExceeded:
            break
        except Exception:  # noqa: BLE001
            log.exception("voice_sessions: tts copy failed")
    return saved


@router.post("/{session_id}/blob")
async def voice_sessions_blob(session_id: str, request: Request):
    email, err = _gate(request)
    if err:
        return err
    if not vs.SESSION_ID_RE.match(session_id):
        return JSONResponse({"error": "bad_session_id"}, status_code=400)
    q = request.query_params
    kind = q.get("kind") or ""
    if kind not in ("mic", "tts"):
        return JSONResponse({"error": "bad_kind"}, status_code=400)
    try:
        t = int(q.get("t") or 0)
        seq = int(q.get("seq") or 0)
    except ValueError:
        return JSONResponse({"error": "bad_params"}, status_code=400)
    data = await request.body()
    if not data:
        return JSONResponse({"error": "empty"}, status_code=400)
    if len(data) > vs.MAX_BLOB_BYTES:
        return JSONResponse({"error": "too_large"}, status_code=413)
    try:
        name = vs.SessionStore(email).save_blob(
            session_id, kind, data,
            mime=request.headers.get("content-type") or "",
            t=t, seq=seq, clip=q.get("clip"))
    except vs.QuotaExceeded as e:
        return JSONResponse({"error": "quota", "which": str(e)}, status_code=507)
    except ValueError:
        return JSONResponse({"error": "bad_request"}, status_code=400)
    return JSONResponse({"ok": True, "name": name})


def register_router(app) -> None:
    app.include_router(router)
