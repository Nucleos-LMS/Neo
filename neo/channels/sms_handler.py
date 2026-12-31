"""SMS handler for Neo — Twilio webhook + outbound send.

Pattern: signature validation, allowlist, Slack
mirror, runner.py for Claude responses. Outbound send defaults to draft mode
so the super admin confirms before anything actually leaves Twilio.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Final, Optional

from flask import Flask, Response, abort, jsonify, request
from twilio.request_validator import RequestValidator
from twilio.rest import Client as TwilioClient
from twilio.twiml.messaging_response import MessagingResponse

from neo.core import runner
from neo.domain.app_plugins.slack import transmit as slack_transmit
from neo.core.branding import assistant_name as _brand

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

# The primary user's DM with the bot; "" = no mirror (posting is skipped).
SMS_MIRROR_CHANNEL: Final[str] = __import__(
    "neo.core.org_config", fromlist=["env_or"]).env_or(
    "slack_primary_dm_channel", "NEO_DM_CHANNEL")
SMS_SEGMENT_CHARS: Final[int] = 1500
SMS_HARD_CAP_CHARS: Final[int] = 4500
SLACK_DRAFT_PREFIX: Final[str] = ":envelope_with_arrow: SMS DRAFT"

E164_RE: Final[re.Pattern[str]] = re.compile(r"^\+\d{8,15}$")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _bool_env(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _allowed_numbers() -> set[str]:
    raw = _env("SMS_ALLOWED_NUMBERS")
    if not raw:
        return set()
    return {n.strip() for n in raw.split(",") if n.strip()}


def _is_allowed(number: str) -> bool:
    allowed = _allowed_numbers()
    if not allowed:
        logger.warning("SMS_ALLOWED_NUMBERS is empty — denying all inbound by default")
        return False
    return number in allowed


def _validate_e164(number: str) -> bool:
    return bool(E164_RE.match(number))


def _twilio_client() -> Optional[TwilioClient]:
    sid = _env("TWILIO_ACCOUNT_SID")
    token = _env("TWILIO_AUTH_TOKEN")
    if not (sid and token):
        return None
    return TwilioClient(sid, token)


def _validate_signature(req: Any) -> bool:
    auth_token = _env("TWILIO_AUTH_TOKEN")
    if not auth_token:
        logger.error("TWILIO_AUTH_TOKEN missing — refusing all inbound")
        return False
    validator = RequestValidator(auth_token)
    signature = req.headers.get("X-Twilio-Signature", "")
    url = _env("TWILIO_PUBLIC_BASE_URL")
    if url:
        url = url.rstrip("/") + req.path
    else:
        url = req.url
    params = req.form.to_dict()
    return validator.validate(url, params, signature)


def _segment_for_sms(text: str) -> list[str]:
    text = text.strip()
    if len(text) > SMS_HARD_CAP_CHARS:
        text = text[: SMS_HARD_CAP_CHARS - 3] + "..."
    if len(text) <= SMS_SEGMENT_CHARS:
        return [text]
    parts: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= SMS_SEGMENT_CHARS:
            parts.append(remaining)
            break
        cut = remaining.rfind(" ", 0, SMS_SEGMENT_CHARS)
        if cut < SMS_SEGMENT_CHARS // 2:
            cut = SMS_SEGMENT_CHARS
        parts.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    total = len(parts)
    return [f"({i + 1}/{total}) {p}" if total > 1 else p for i, p in enumerate(parts)]


def _mirror_to_slack(text: str) -> None:
    try:
        # A system copy of an inbound SMS: no human arms it, so it goes
        # through the one Slack door declared unarmed (logged, never refused).
        slack_transmit.post(channel=SMS_MIRROR_CHANNEL, text=text,
                            armed_by=None, unarmed="send")
    except Exception:
        logger.exception("Failed to mirror SMS to Slack channel %s", SMS_MIRROR_CHANNEL)


def _ask_claude(body: str, from_number: str) -> str:
    prompt = (
        f"[inbound SMS from {from_number}]\n"
        f"{body}\n\n"
        "Reply concisely. SMS reply will be truncated around 1500 chars; "
        "prefer one short paragraph."
    )
    try:
        reply = runner.run_turn(prompt, source="sms", user_ref=from_number)
    except Exception:
        logger.exception("runner.run_turn failed for SMS from %s", from_number)
        return f"Sorry — {_brand()} hit an error processing that. The owner has been pinged on Slack."
    return (reply or "").strip() or "(no response)"


def create_app() -> Flask:
    app = Flask(__name__)

    @app.route("/healthz", methods=["GET"])
    def healthz() -> Response:
        return jsonify({"status": "ok", "draft_mode": _bool_env("SMS_DRAFT_MODE", True)})

    @app.route("/sms/inbound", methods=["POST"])
    def sms_inbound() -> Response:
        if not _validate_signature(request):
            logger.warning("Rejected SMS: invalid Twilio signature")
            abort(403)

        from_number = (request.form.get("From") or "").strip()
        to_number = (request.form.get("To") or "").strip()
        body = (request.form.get("Body") or "").strip()
        message_sid = (request.form.get("MessageSid") or "").strip()

        if not from_number or not body:
            logger.warning("Rejected SMS: missing From or Body")
            abort(400)

        if not _is_allowed(from_number):
            logger.warning("Rejected SMS from %s — not in allowlist", from_number)
            _mirror_to_slack(
                f":no_entry_sign: SMS BLOCKED from `{from_number}` -> `{to_number}`\n> {body}"
            )
            abort(403)

        _mirror_to_slack(
            f":incoming_envelope: SMS from `{from_number}` (sid `{message_sid}`)\n> {body}"
        )

        reply = _ask_claude(body, from_number)
        segments = _segment_for_sms(reply)

        _mirror_to_slack(
            f":robot_face: {_brand()} SMS reply to `{from_number}` ({len(segments)} segment(s))\n"
            + "\n".join(f"> {s}" for s in segments)
        )

        twiml = MessagingResponse()
        for seg in segments:
            twiml.message(seg)
        return Response(str(twiml), mimetype="application/xml")

    @app.route("/sms/send", methods=["POST"])
    def sms_send() -> Response:
        payload = request.get_json(silent=True) or {}
        to_number = str(payload.get("to", "")).strip()
        body = str(payload.get("body", "")).strip()
        force = bool(payload.get("force", False))

        if not _validate_e164(to_number):
            return jsonify({"ok": False, "error": "invalid 'to' (E.164 required)"}), 400
        if not body:
            return jsonify({"ok": False, "error": "empty 'body'"}), 400
        if not _is_allowed(to_number):
            return jsonify({"ok": False, "error": "destination not in SMS_ALLOWED_NUMBERS"}), 403

        from_number = _env("TWILIO_SMS_FROM")
        if not _validate_e164(from_number):
            return jsonify({"ok": False, "error": "TWILIO_SMS_FROM not configured"}), 500

        draft_mode = _bool_env("SMS_DRAFT_MODE", True)

        if draft_mode and not force:
            segments = _segment_for_sms(body)
            preview = "\n".join(f"> {s}" for s in segments)
            _mirror_to_slack(
                f"{SLACK_DRAFT_PREFIX} to `{to_number}` from `{from_number}` "
                f"({len(segments)} seg)\n{preview}\n"
                "_Reply `confirm sms <token>` to send, or call `/sms/send` with `force=true`._"
            )
            return jsonify(
                {"ok": True, "status": "drafted", "to": to_number, "segments": len(segments)}
            )

        client = _twilio_client()
        if client is None:
            return jsonify({"ok": False, "error": "Twilio credentials not configured"}), 500

        segments = _segment_for_sms(body)
        sids: list[str] = []
        for seg in segments:
            try:
                msg = client.messages.create(to=to_number, from_=from_number, body=seg)
                sids.append(msg.sid)
            except Exception as exc:
                logger.exception("Twilio send failed to %s", to_number)
                _mirror_to_slack(
                    f":warning: SMS send to `{to_number}` failed after {len(sids)} segment(s): {exc}"
                )
                return (
                    jsonify(
                        {
                            "ok": False,
                            "error": str(exc),
                            "sent_segments": sids,
                        }
                    ),
                    502,
                )

        _mirror_to_slack(
            f":outbox_tray: SMS sent to `{to_number}` ({len(sids)} segment(s)) sids=`{','.join(sids)}`"
        )
        return jsonify({"ok": True, "status": "sent", "to": to_number, "sids": sids})

    return app


def listen_host() -> str:
    return (_env("NEO_SMS_HOST") or _env("SMS_HOST") or "127.0.0.1").strip()


app = create_app()


if __name__ == "__main__":
    port = int(_env("SMS_PORT", "8085") or "8085")
    # Loopback by default (nginx / the tunnel front it).
    # NEO_SMS_HOST (or SMS_HOST)=0.0.0.0 to listen on every interface on purpose.
    app.run(host=listen_host(), port=port, debug=False)