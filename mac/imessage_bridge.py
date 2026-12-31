"""
imessage_bridge.py

iMessage bridge running on the owner's Mac. Relays messages between macOS
Messages.app and the Neo server.

Approach: raw AppleScript + chat.db polling (no BlueBubbles dependency).

Why this over BlueBubbles:
  - Zero third-party install on the Mac (BlueBubbles requires a server
    helper app, plugins, and exposes a local HTTP server we'd have to
    secure separately).
  - Apple's chat.db is a stable sqlite file we can read directly. It
    survives macOS updates and is the same source BlueBubbles itself
    polls.
  - osascript ships with macOS, so sending is a one-liner subprocess.
  - Smaller attack surface: only this single Python process talks to
    Messages.app and the VPS.

Outbound  : VPS  -> WebSocket -> this script -> osascript -> Messages.app
Inbound   : chat.db poll -> this script -> HTTPS POST -> VPS
Auth      : shared bearer token (BRIDGE_TOKEN) on both directions
Allowlist : env-driven, mirrors SMS allowlist semantics
Auto-start: LaunchAgent plist (see __doc__ of install_launch_agent)

Run:
    python3 imessage_bridge.py

Required env (sourced by the LaunchAgent):
    NEO_VPS_WS_URL    wss://neo.example.com/imessage/outbound
    NEO_VPS_HTTP_URL  https://neo.example.com/imessage/inbound
    BRIDGE_TOKEN           shared secret, also configured on the server
    IMESSAGE_ALLOWLIST     comma-separated handles (+12025550123,
                           alex@example.com). Empty = drop everything.
    BRIDGE_DEFAULT_DRAFT   "1" to require VPS-side confirmation before
                           sending (default "1")
"""
from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import ClientWebSocketResponse, WSMsgType

LOG_PATH = Path.home() / "Library" / "Logs" / "neo-imessage-bridge.log"
CHAT_DB = Path.home() / "Library" / "Messages" / "chat.db"
STATE_PATH = Path.home() / "Library" / "Application Support" / "neo-imessage" / "state.json"

POLL_INTERVAL_S = 2.0
WS_RECONNECT_BACKOFF_S = (1, 2, 5, 10, 30, 60)
HTTP_TIMEOUT_S = 15.0
SEND_TIMEOUT_S = 30.0
MAX_BODY_LEN = 8000

# Apple stores message dates as nanoseconds since 2001-01-01 UTC.
APPLE_EPOCH_OFFSET_S = 978_307_200


def _make_logger() -> logging.Logger:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("neo.imessage")
    logger.setLevel(logging.INFO)
    handler = logging.handlers.RotatingFileHandler(
        LOG_PATH, maxBytes=10 * 1024 * 1024, backupCount=5
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    logger.addHandler(handler)
    logger.addHandler(logging.StreamHandler(sys.stderr))
    return logger


log = _make_logger()


@dataclass(frozen=True)
class Config:
    ws_url: str
    http_url: str
    token: str
    allowlist: frozenset[str]
    default_draft: bool

    @classmethod
    def from_env(cls) -> "Config":
        ws_url = os.environ.get("NEO_VPS_WS_URL", "").strip()
        http_url = os.environ.get("NEO_VPS_HTTP_URL", "").strip()
        token = os.environ.get("BRIDGE_TOKEN", "").strip()
        if not (ws_url and http_url and token):
            raise SystemExit(
                "missing required env: NEO_VPS_WS_URL, "
                "NEO_VPS_HTTP_URL, BRIDGE_TOKEN"
            )
        # The token and every text go along: plain only to this same computer.
        for name, url, scheme in (("NEO_VPS_WS_URL", ws_url, "wss"),
                                  ("NEO_VPS_HTTP_URL", http_url, "https")):
            u = urlsplit(url)
            if u.scheme != scheme and not (
                    u.scheme == scheme[:-1] and u.hostname in ("localhost", "127.0.0.1", "::1")):
                raise SystemExit(f"{name} must start with {scheme}://")
        raw_allow = os.environ.get("IMESSAGE_ALLOWLIST", "")
        allow = frozenset(
            _normalize_handle(h) for h in raw_allow.split(",") if h.strip()
        )
        if not allow:
            log.warning("IMESSAGE_ALLOWLIST empty — bridge will drop all traffic")
        return cls(
            ws_url=ws_url,
            http_url=http_url,
            token=token,
            allowlist=allow,
            default_draft=os.environ.get("BRIDGE_DEFAULT_DRAFT", "1") != "0",
        )


def _normalize_handle(handle: str) -> str:
    h = handle.strip().lower()
    if "@" in h:
        return h
    return "".join(c for c in h if c.isdigit() or c == "+")


def _load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("state load failed (%s); starting fresh", exc)
        return {}


def _save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE_PATH)


def _applescript_quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


async def send_imessage(handle: str, body: str) -> None:
    """Send a message via Messages.app. Raises on failure."""
    if len(body) > MAX_BODY_LEN:
        raise ValueError(f"body too long: {len(body)} > {MAX_BODY_LEN}")

    service = "iMessage"
    target = "buddy" if "@" in handle else "buddy"
    script = (
        f'tell application "Messages"\n'
        f'  set targetService to 1st service whose service type = {service}\n'
        f"  set targetBuddy to {target} {_applescript_quote(handle)} of targetService\n"
        f"  send {_applescript_quote(body)} to targetBuddy\n"
        f"end tell"
    )
    proc = await asyncio.create_subprocess_exec(
        "/usr/bin/osascript",
        "-e",
        script,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=SEND_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"osascript timed out sending to {handle}")
    if proc.returncode != 0:
        raise RuntimeError(
            f"osascript failed (rc={proc.returncode}): "
            f"{stderr.decode('utf-8', 'replace').strip()}"
        )
    log.info("sent imessage to %s (%d chars)", handle, len(body))


def _query_new_messages(since_rowid: int) -> list[dict[str, Any]]:
    if not CHAT_DB.exists():
        return []
    uri = f"file:{CHAT_DB}?mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.OperationalError as exc:
        log.warning("chat.db open failed: %s", exc)
        return []
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT
                m.ROWID            AS rowid,
                m.guid             AS guid,
                m.text             AS text,
                m.is_from_me       AS is_from_me,
                m.date             AS apple_date,
                m.service          AS service,
                h.id               AS handle
            FROM message m
            LEFT JOIN handle h ON m.handle_id = h.ROWID
            WHERE m.ROWID > ?
              AND m.is_from_me = 0
              AND m.text IS NOT NULL
            ORDER BY m.ROWID ASC
            LIMIT 200
            """,
            (since_rowid,),
        ).fetchall()
    finally:
        conn.close()

    out: list[dict[str, Any]] = []
    for r in rows:
        ts_s = r["apple_date"] / 1_000_000_000 + APPLE_EPOCH_OFFSET_S
        out.append(
            {
                "rowid": int(r["rowid"]),
                "guid": r["guid"],
                "text": r["text"],
                "handle": r["handle"] or "",
                "service": r["service"] or "",
                "ts": ts_s,
            }
        )
    return out


async def post_inbound(
    session: aiohttp.ClientSession, cfg: Config, msg: dict[str, Any]
) -> bool:
    headers = {"Authorization": f"Bearer {cfg.token}"}
    payload = {
        "guid": msg["guid"],
        "from": msg["handle"],
        "service": msg["service"],
        "text": msg["text"],
        "ts": msg["ts"],
    }
    try:
        async with session.post(
            cfg.http_url,
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT_S),
            # A redirect would carry the text on to another, maybe unencrypted, address.
            allow_redirects=False,
        ) as resp:
            if resp.status >= 300:
                body = await resp.text()
                log.error("inbound POST %d: %s", resp.status, body[:300])
                return False
            return True
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        log.error("inbound POST failed: %s", exc)
        return False


async def inbound_loop(cfg: Config, state: dict[str, Any]) -> None:
    last_rowid = int(state.get("last_rowid", 0))
    if last_rowid == 0:
        # First run: anchor at the current max so we don't flood with history.
        rows = _query_new_messages(0)
        if rows:
            last_rowid = max(r["rowid"] for r in rows)
            state["last_rowid"] = last_rowid
            _save_state(state)
            log.info("inbound anchor set at rowid=%d", last_rowid)

    async with aiohttp.ClientSession() as session:
        while True:
            try:
                msgs = _query_new_messages(last_rowid)
            except sqlite3.Error as exc:
                log.error("chat.db query failed: %s", exc)
                await asyncio.sleep(POLL_INTERVAL_S)
                continue

            for msg in msgs:
                handle = _normalize_handle(msg["handle"])
                if handle not in cfg.allowlist:
                    log.info("drop inbound from non-allowlisted %s", handle)
                    last_rowid = max(last_rowid, msg["rowid"])
                    continue
                msg["handle"] = handle
                ok = await post_inbound(session, cfg, msg)
                if ok:
                    last_rowid = max(last_rowid, msg["rowid"])
                else:
                    # Stop advancing on failure so we retry next poll.
                    break

            if msgs and last_rowid != state.get("last_rowid"):
                state["last_rowid"] = last_rowid
                _save_state(state)
            await asyncio.sleep(POLL_INTERVAL_S)


async def _handle_outbound_message(
    cfg: Config, ws: ClientWebSocketResponse, raw: str
) -> None:
    try:
        cmd = json.loads(raw)
    except json.JSONDecodeError:
        log.warning("outbound non-JSON frame dropped")
        return

    msg_id = cmd.get("id", "")
    handle = _normalize_handle(cmd.get("to", ""))
    body = cmd.get("body", "")
    confirmed = bool(cmd.get("confirmed", False))

    if not handle or not body:
        await ws.send_json({"id": msg_id, "ok": False, "error": "missing to/body"})
        return
    if handle not in cfg.allowlist:
        log.warning("refused outbound to non-allowlisted %s", handle)
        await ws.send_json({"id": msg_id, "ok": False, "error": "not allowlisted"})
        return
    if cfg.default_draft and not confirmed:
        log.info("draft mode: refused unconfirmed send to %s", handle)
        await ws.send_json(
            {"id": msg_id, "ok": False, "error": "confirmation required"}
        )
        return

    try:
        await send_imessage(handle, body)
    except (RuntimeError, ValueError) as exc:
        log.error("send failed to %s: %s", handle, exc)
        await ws.send_json({"id": msg_id, "ok": False, "error": str(exc)})
        return
    await ws.send_json({"id": msg_id, "ok": True})


async def outbound_loop(cfg: Config) -> None:
    headers = {"Authorization": f"Bearer {cfg.token}"}
    attempt = 0
    while True:
        try:
            timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.ws_connect(
                    cfg.ws_url, headers=headers, heartbeat=30
                ) as ws:
                    log.info("outbound WS connected to %s", cfg.ws_url)
                    attempt = 0
                    async for frame in ws:
                        if frame.type == WSMsgType.TEXT:
                            await _handle_outbound_message(cfg, ws, frame.data)
                        elif frame.type == WSMsgType.ERROR:
                            log.error("WS error frame: %s", ws.exception())
                            break
                        elif frame.type in (WSMsgType.CLOSED, WSMsgType.CLOSING):
                            break
                    log.warning("outbound WS closed; reconnecting")
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            log.error("outbound WS failed: %s", exc)

        delay = WS_RECONNECT_BACKOFF_S[min(attempt, len(WS_RECONNECT_BACKOFF_S) - 1)]
        attempt += 1
        await asyncio.sleep(delay)


LAUNCH_AGENT_LABEL = "com.neo.imessage"  # the label setup.sh installs
LAUNCH_AGENT_PLIST = """\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>            <string>{label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>{script_path}</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>NEO_VPS_WS_URL</key>   <string>{ws_url}</string>
    <key>NEO_VPS_HTTP_URL</key> <string>{http_url}</string>
    <key>BRIDGE_TOKEN</key>          <string>{token}</string>
    <key>IMESSAGE_ALLOWLIST</key>    <string>{allowlist}</string>
    <key>BRIDGE_DEFAULT_DRAFT</key>  <string>1</string>
  </dict>
  <key>RunAtLoad</key>        <true/>
  <key>KeepAlive</key>        <true/>
  <key>ThrottleInterval</key> <integer>10</integer>
  <key>StandardOutPath</key>  <string>{log_path}</string>
  <key>StandardErrorPath</key><string>{log_path}</string>
</dict>
</plist>
"""


def install_launch_agent() -> None:
    """
    Install LaunchAgent so the bridge auto-starts at login and restarts on crash.

    Usage:
        NEO_VPS_WS_URL=... NEO_VPS_HTTP_URL=... BRIDGE_TOKEN=... \\
        IMESSAGE_ALLOWLIST=... \\
            python3 imessage_bridge.py --install

    Then:
        launchctl load ~/Library/LaunchAgents/com.neo.imessage.plist

    Mac must also grant Full Disk Access to /usr/bin/python3 (for chat.db)
    and Automation -> Messages permission (for osascript send).
    """
    cfg = Config.from_env()
    plist_dir = Path.home() / "Library" / "LaunchAgents"
    plist_dir.mkdir(parents=True, exist_ok=True)
    plist_path = plist_dir / f"{LAUNCH_AGENT_LABEL}.plist"
    # Same label setup.sh installs, so the two install paths never run two
    # bridges. An older install may have used another label: flag it.
    for other in sorted(plist_dir.glob("com.*.imessage.plist")):
        if other == plist_path:
            continue
        print(f"WARNING: an older bridge agent is installed: {other}\n"
              f"  unload it first: launchctl unload {shlex.quote(str(other))}")
    plist_path.write_text(
        LAUNCH_AGENT_PLIST.format(
            label=LAUNCH_AGENT_LABEL,
            script_path=str(Path(__file__).resolve()),
            ws_url=cfg.ws_url,
            http_url=cfg.http_url,
            token=cfg.token,
            allowlist=",".join(sorted(cfg.allowlist)),
            log_path=str(LOG_PATH),
        )
    )
    print(f"wrote {plist_path}")
    print("load with:")
    print(f"  launchctl load {shlex.quote(str(plist_path))}")


async def amain() -> None:
    cfg = Config.from_env()
    state = _load_state()
    log.info(
        "bridge starting; allowlist=%d entries; default_draft=%s",
        len(cfg.allowlist),
        cfg.default_draft,
    )
    await asyncio.gather(
        inbound_loop(cfg, state),
        outbound_loop(cfg),
    )


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--install":
        install_launch_agent()
        return
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        log.info("shutdown requested")


if __name__ == "__main__":
    main()