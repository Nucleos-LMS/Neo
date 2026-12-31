"""``/api/neo/feed`` — the invite-gated update feed a publishing Neo serves.

Live only while the org setting ``publisher_enabled`` is ON; otherwise every
route answers 404, exactly as if it did not exist. Nothing is org-specific.

Instance-facing (signed with the instance's own ed25519 key, see
``neo/core/neo_feed_proto.py``; a revoked installation gets 403):
    POST /api/neo/feed/v1/redeem            {invite, instance_pubkey, proof, email?} -> {instance_id, channel}
    POST /api/neo/feed/v1/redeem-email      {email, instance_pubkey, proof} -> {instance_id, channel}
         (redeems the pending invite for that address; rate-limited per client
         address AND per email; no invite = the same 403 as a bad code)
    GET  /api/neo/feed/v1/channels/<ch>.json
    GET  /api/neo/feed/v1/artifacts/<file>
    POST /api/neo/feed/v1/report            {shared: true, version, health, update_result}
         (refused unless ``shared`` is true; any other field refuses the whole body)

Super-admin (session):
    POST /api/neo/feed/admin/invites                    {channel, ttl_hours?: 24|168|336, email?}
                                                        -> code + install_command, shown ONCE
                                                           (email invite: no code at all)
    GET  /api/neo/feed/admin/invites
    POST /api/neo/feed/admin/invites/<id>/revoke
    GET  /api/neo/feed/admin/installations              fleet (opted-in only + counts)
    POST /api/neo/feed/admin/installations/<id>/revoke  {revoked: bool}

Public, unsigned-request (the bootstrap is itself signed by the publisher key):
    GET  /install.sh  /install.sh.sig  /install.sh.sha256   (emitted by the release job)

Open channel, public and unsigned-request, live only while ``feed_open_channel``
is ALSO on (else 404). No invite, no enrollment; the pointer and the artifact
are signed by the publisher key and install-open.sh refuses either if it does
not verify:
    GET  /install-open.sh  /install-open.sh.sig  /install-open.sh.sha256
    GET  /api/neo/feed/v1/open/channels/<ch>.json  (+ .json.sig)
    GET  /api/neo/feed/v1/open/artifacts/<file>    (+ .sig)

Desktop app files, public and unsigned-request while the publisher is on (every
Neo hands the same files to anyone on its download page; a server only trusts
one that matches the list in its own signed release):
    GET  /api/neo/feed/v1/desktop/<sha256>

Public exposure is the feed-host nginx template (deploy/nginx/feed.conf.tmpl),
which serves ONLY the three bootstrap files and /api/neo/feed/v1/*.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from neo.core import neo_feed as feed
from neo.core import neo_feed_proto as proto

from .org import _require_super

log = logging.getLogger("neo.web.neo_feed")
router = APIRouter(prefix="/api/neo/feed")

MAX_BODY = 4096
_REDEEM_LIMIT = 10          # attempts
_REDEEM_WINDOW = 600.0      # seconds, per client address (persisted: neo_feed_rate)
_EMAIL_LIMIT = 5            # redeem-email attempts per address
_EMAIL_WINDOW = 3600.0      # seconds


def _open_enabled() -> bool:
    """The open channel: publisher on AND feed_open_channel on. Fails closed."""
    if not _publisher_enabled():
        return False
    try:
        from neo.core import org_config  # noqa: WPS433

        return bool(org_config.get("feed_open_channel", False))
    except Exception:  # noqa: BLE001 — unreadable setting = feature off
        return False


def _publisher_enabled() -> bool:
    try:
        from neo.core import org_config  # noqa: WPS433

        return bool(org_config.get("publisher_enabled", False))
    except Exception:  # noqa: BLE001 — unreadable setting = feature off
        return False


def _off() -> JSONResponse:
    return JSONResponse({"detail": "Not Found"}, status_code=404)


def _err(e: feed.FeedError) -> JSONResponse:
    body = {"error": e.code}
    if e.detail:
        body["detail"] = e.detail
    return JSONResponse(body, status_code=e.status)


async def _body(request: Request) -> bytes:
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise feed.FeedError(413, "too_large")
    return raw


def _trusted_proxies() -> set[str]:
    """Peers whose X-Forwarded-For we believe: loopback (the local nginx) plus
    NEO_FEED_TRUSTED_PROXIES (comma-separated) for a proxy on another box."""
    import os

    extra = {p.strip() for p in (os.environ.get("NEO_FEED_TRUSTED_PROXIES") or "").split(",")
             if p.strip()}
    return {"127.0.0.1", "::1", "localhost"} | extra


def client_ip(request: Request) -> str:
    """The REAL client address behind a trusted proxy, never a global bucket.

    Behind nginx every request arrives from 127.0.0.1, so keying the limiter on
    the peer address alone puts the whole internet in ONE bucket: ten bad
    attempts from anyone lock out every legitimate install. Equally, believing
    the LEFTMOST X-Forwarded-For entry lets a client pick its own bucket per
    request. So: the header is only read when the direct peer is a trusted
    proxy, and then from the RIGHT — the entry that proxy itself appended — skipping
    any further trusted hops. (uvicorn's proxy_headers may already have done
    this; this is the same rule, made explicit so a launcher change can't undo it.)
    """
    peer = (request.client.host if request.client else "") or ""
    trusted = _trusted_proxies()
    if peer not in trusted:
        return peer or "?"
    xff = request.headers.get("x-forwarded-for") or ""
    hops = [h.strip() for h in xff.split(",") if h.strip()]
    while hops:
        h = hops.pop()
        if h not in trusted:
            return h
    return peer or "?"


def _rate_key(ip: str) -> str:
    """IPv6 clients get a /64 each (one host controls a whole /64), v4 a /32;
    anything unparseable is bucketed as-is."""
    import ipaddress

    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip[:64]
    if a.version == 6:
        if a.ipv4_mapped is not None:
            return str(a.ipv4_mapped)
        return str(ipaddress.ip_network(f"{a}/64", strict=False))
    return str(a)


def _rate_ok(request: Request) -> bool:
    who = _rate_key(client_ip(request))
    try:
        return feed.rate_ok(f"redeem:{who}", _REDEEM_LIMIT, _REDEEM_WINDOW)
    except Exception:  # noqa: BLE001 — limiter unreadable: refuse, never wave through
        log.warning("neo_feed: rate limiter unavailable; refusing redeem", exc_info=True)
        return False


def _email_rate_ok(email: str) -> bool:
    try:
        return feed.rate_ok(feed.email_bucket(email), _EMAIL_LIMIT, _EMAIL_WINDOW)
    except Exception:  # noqa: BLE001 — limiter unreadable: refuse
        log.warning("neo_feed: rate limiter unavailable; refusing redeem-email", exc_info=True)
        return False


async def _json_body(request: Request) -> dict:
    import json

    raw = await _body(request)
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise feed.FeedError(400, "bad_json") from None
    if not isinstance(body, dict):
        raise feed.FeedError(400, "bad_json")
    return body


async def _authed(request: Request) -> tuple[dict, bytes]:
    raw = await _body(request)
    inst = feed.authenticate(request.headers, request.method, request.url.path, raw)
    return inst, raw


# ---------------------------------------------------------------------------
# instance-facing
# ---------------------------------------------------------------------------

@router.post("/v1/redeem")
async def redeem(request: Request):
    if not _publisher_enabled():
        return _off()
    if not _rate_ok(request):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    try:
        body = await _json_body(request)
        email = body.get("email")
        out = feed.redeem(str(body.get("invite") or ""), str(body.get("instance_pubkey") or ""),
                          str(body.get("proof") or ""),
                          email=email if isinstance(email, str) else None)
    except feed.FeedError as e:
        return _err(e)
    log.info("neo_feed: invite redeemed -> %s (%s)", out["instance_id"], out["channel"])
    return JSONResponse(out)


@router.post("/v1/redeem-email")
async def redeem_email(request: Request):
    """The one-liner's path: the admin typed only their email. Same per-IP
    bucket as a code redeem, plus a per-address bucket so one email cannot be
    hammered from many addresses. The answer for "no invite for that address"
    is the code path's 403, and the terminal prints the same line either way."""
    if not _publisher_enabled():
        return _off()
    if not _rate_ok(request):
        return JSONResponse({"error": "rate_limited"}, status_code=429)
    try:
        body = await _json_body(request)
        email = feed.normalize_email(body.get("email"))
        if not email:
            raise feed.FeedError(400, "bad_email")
        if not _email_rate_ok(email):
            return JSONResponse({"error": "rate_limited"}, status_code=429)
        out = feed.redeem_by_email(email, str(body.get("instance_pubkey") or ""),
                                   str(body.get("proof") or ""))
    except feed.FeedError as e:
        return _err(e)
    log.info("neo_feed: email invite redeemed -> %s (%s)", out["instance_id"], out["channel"])
    return JSONResponse(out)


@router.get("/v1/channels/{name}")
async def channel(name: str, request: Request):
    if not _publisher_enabled():
        return _off()
    try:
        await _authed(request)
        if not name.endswith(".json"):
            raise feed.FeedError(404, "not_found")
        data, sig = feed.channel_pointer(name[:-5])
    except feed.FeedError as e:
        return _err(e)
    headers = {"Cache-Control": "no-store"}
    if sig:
        headers[proto.HDR_POINTER_SIG] = sig
    return Response(content=data, media_type="application/json", headers=headers)


@router.get("/v1/artifacts/{name}")
async def artifact(name: str, request: Request):
    if not _publisher_enabled():
        return _off()
    try:
        await _authed(request)
        path = feed.artifact_path(name)
    except feed.FeedError as e:
        return _err(e)
    return FileResponse(str(path), media_type="application/octet-stream", filename=name)


# ---------------------------------------------------------------------------
# open channel: public reads, no invite (the bytes are what is signed)
# ---------------------------------------------------------------------------

@router.get("/v1/open/channels/{name}")
def open_channel(name: str):
    if not _open_enabled():
        return _off()
    try:
        if name.endswith(".json.sig"):
            return Response(content=feed.channel_pointer_sig(name[:-9]), media_type="text/plain",
                            headers={"Cache-Control": "no-store"})
        if not name.endswith(".json"):
            raise feed.FeedError(404, "not_found")
        data, sig = feed.channel_pointer(name[:-5])
    except feed.FeedError as e:
        return _err(e)
    headers = {"Cache-Control": "no-store"}
    if sig:
        headers[proto.HDR_POINTER_SIG] = sig
    return Response(content=data, media_type="application/json", headers=headers)


@router.get("/v1/open/artifacts/{name}")
def open_artifact(name: str):
    if not _open_enabled():
        return _off()
    try:
        path = feed.artifact_path(name)
    except feed.FeedError as e:
        return _err(e)
    return FileResponse(str(path), media_type="application/octet-stream", filename=name)


@router.get("/v1/desktop/{sha256}")
def desktop_file(sha256: str):
    if not _publisher_enabled():
        return _off()
    try:
        path = feed.desktop_path(sha256)
    except feed.FeedError as e:
        return _err(e)
    return FileResponse(str(path), media_type="application/octet-stream", filename=sha256)


@router.post("/v1/report")
async def report(request: Request):
    if not _publisher_enabled():
        return _off()
    try:
        import json

        inst, raw = await _authed(request)
        try:
            body = json.loads(raw or b"null")
        except ValueError:
            raise feed.FeedError(400, "bad_json") from None
        rep = feed.validate_report(body)
        feed.record_report(inst["instance_id"], rep)
    except feed.FeedError as e:
        return _err(e)
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------------------
# super admin
# ---------------------------------------------------------------------------

def _admin(request: Request):
    if not _publisher_enabled():
        return None, _off()
    user, err = _require_super(request)
    if err is not None:
        return None, err
    return (user.get("email") or "").strip().lower(), None


@router.post("/admin/invites")
async def admin_create_invite(request: Request):
    email, err = _admin(request)
    if err is not None:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    channel = str((body or {}).get("channel") or "stable").strip()
    ttl = None
    if (body or {}).get("ttl_hours") is not None:
        try:
            ttl = int((body or {}).get("ttl_hours")) * 3600
        except (TypeError, ValueError):
            ttl = -1
        if ttl not in feed.INVITE_TTL_CHOICES:
            return JSONResponse({"error": "bad_ttl", "detail": "ttl_hours must be one of "
                                 + ", ".join(str(c // 3600) for c in feed.INVITE_TTL_CHOICES)},
                                status_code=400)
    bound = (body or {}).get("email")
    if bound is not None and not isinstance(bound, str):
        return JSONResponse({"error": "bad_email"}, status_code=400)
    try:
        inv = feed.create_invite(channel, by=email, ttl=ttl, email=bound)
    except feed.FeedError as e:
        return _err(e)
    inv["install_command"] = install_command()
    log.info("neo_feed: %s invite %s (%s) created by %s",
             "email" if inv.get("email") else "code", inv["id"], channel, email)
    return JSONResponse(inv, headers={"Cache-Control": "no-store"})


def install_command() -> str | None:
    """The one-liner the admin hands over WITH the invite. None while this
    publisher has no public feed host configured (nothing to point curl at)."""
    try:
        from neo.core import public_urls  # noqa: WPS433

        host = public_urls.feed_host()
    except Exception:  # noqa: BLE001
        host = ""
    if not host:
        return None
    return f"curl --proto '=https' --tlsv1.2 -fsSL https://{host}/install.sh | sudo bash"


@router.get("/admin/invites")
def admin_list_invites(request: Request):
    _email, err = _admin(request)
    if err is not None:
        return err
    return JSONResponse({"invites": feed.list_invites()})


@router.post("/admin/invites/{invite_id}/revoke")
def admin_revoke_invite(invite_id: int, request: Request):
    email, err = _admin(request)
    if err is not None:
        return err
    ok = feed.revoke_invite(invite_id)
    log.info("neo_feed: invite %s revoke by %s -> %s", invite_id, email, ok)
    return JSONResponse({"ok": ok}, status_code=200 if ok else 404)


@router.get("/admin/installations")
def admin_installations(request: Request):
    _email, err = _admin(request)
    if err is not None:
        return err
    return JSONResponse(feed.fleet())


@router.post("/admin/installations/{instance_id}/revoke")
async def admin_revoke_installation(instance_id: str, request: Request):
    email, err = _admin(request)
    if err is not None:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    revoked = bool((body or {}).get("revoked", True))
    ok = feed.revoke_installation(instance_id, revoked)
    log.info("neo_feed: installation %s revoked=%s by %s -> %s", instance_id, revoked, email, ok)
    return JSONResponse({"ok": ok, "revoked": revoked}, status_code=200 if ok else 404)


# ---------------------------------------------------------------------------
# the one-line installer (public: it is signed, and carries no secret)
# ---------------------------------------------------------------------------

bootstrap_router = APIRouter()


def _bootstrap(name: str):
    if not _publisher_enabled():
        return _off()
    if name.startswith("install-open.sh") and not _open_enabled():
        return _off()
    try:
        p = feed.bootstrap_path(name)
    except feed.FeedError as e:
        return _err(e)
    return FileResponse(str(p), media_type="text/plain; charset=utf-8",
                        headers={"Cache-Control": "no-cache",
                                 "X-Content-Type-Options": "nosniff"})


@bootstrap_router.get("/install.sh")
async def bootstrap_script():
    return _bootstrap("install.sh")


@bootstrap_router.get("/install.sh.sig")
async def bootstrap_sig():
    return _bootstrap("install.sh.sig")


@bootstrap_router.get("/install.sh.sha256")
async def bootstrap_sha256():
    return _bootstrap("install.sh.sha256")


@bootstrap_router.get("/install-open.sh")
async def bootstrap_open_script():
    return _bootstrap("install-open.sh")


@bootstrap_router.get("/install-open.sh.sig")
async def bootstrap_open_sig():
    return _bootstrap("install-open.sh.sig")


@bootstrap_router.get("/install-open.sh.sha256")
async def bootstrap_open_sha256():
    return _bootstrap("install-open.sh.sha256")


def register_router(app) -> None:
    app.include_router(router)
    app.include_router(bootstrap_router)
