"""The turn's side of ``held_graph`` and ``held_google``: a turn holds no mail,
calendar or file key, so the client classes send their requests here instead of
to the provider. Convenience only: the protection is that the keys are gone.
"""
from __future__ import annotations

import base64
import json
import re
import tempfile
from pathlib import Path
from typing import Any

from neo.core import turn_send

HELD = Path("held-by-service")      # stands where a token file's path stood
READING_POSTS = re.compile(r"(?i)/(findMeetingTimes|getSchedule|getMailTips)(\(\))?$|^search/query$|/freeBusy$")


def in_turn() -> bool:
    return turn_send.in_turn()


def hint(token_path: Any, default: Any = None, admin: Any = None) -> tuple[str, str]:
    """(as, account) for the file a caller would have opened itself."""
    p = Path(token_path) if token_path else HELD
    if default is not None and p == Path(default):
        return "me", ""
    if admin is not None and p == Path(admin):
        return "admin", ""
    return "me", "" if p == HELD else p.name


def accounts(capability: str, person: str) -> list[dict]:
    """The accounts of the turn's own person; the service answers with none
    when ``person`` is somebody else."""
    try:
        return turn_send.read("mail.accounts", {"capability": capability, "person": person})
    except turn_send.ReadRefused:
        return []


def _out(got: dict) -> tuple[int, bytes]:
    return int(got.get("status") or 0), base64.b64decode(got.get("b64") or "")


def _error(status: int, message: str) -> tuple[int, bytes]:
    return status, json.dumps({"error": {"code": status, "message": message}}).encode()


def ask(path: str, request: dict, *, reading: bool, data: bytes | None = None) -> tuple[int, bytes]:
    """(status, body). A send that is waiting for its yes, or was refused by
    the person, raises ``turn_send.NotSentYet``: that is no provider error."""
    if reading:
        try:
            return _out(turn_send.read(path, request))
        except turn_send.ReadRefused as e:
            return _error(403, str(e))
    try:
        if data is None:
            return _out(turn_send.send(path, request))
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "file"
            f.write_bytes(data)
            return _out(turn_send.send(path, request, [f]))
    except turn_send.NotSentYet as e:
        m = re.search(r"Nothing was sent\. HTTP (\d{3})", str(e)) if e.status == "failed" else None
        if m is None:
            raise
        return _error(int(m[1]), str(e))


def graph(client: Any, method: str, url: str, *, data: bytes | None, json_body: dict | None,
          headers: dict | None) -> tuple[int, str, bytes]:
    base = client.graph_base + "/"
    if not url.startswith(base):
        status, raw = _error(403, "a turn reaches Microsoft 365 only through Neo's service")
    else:
        path = url[len(base):].lstrip("/")
        kind, account = client.held_as()
        req = {"as": kind, "account": account, "method": method, "path": path,
               "headers": {k: v for k, v in (headers or {}).items() if k.lower() != "authorization"}}
        if client.turn_person:
            req["person"] = client.turn_person
        if json_body is not None:
            req["json"] = json_body
        reading = method == "GET" or (method == "POST" and bool(READING_POSTS.search(path.split("?")[0])))
        status, raw = ask("mail.graph", req, reading=reading, data=data)
    return status, raw.decode(errors="replace"), raw


class GoogleKey:
    """In place of Google credentials: ``build(..., credentials=...)`` asks it
    for a connection, and that connection is Neo's service."""

    def __init__(self, token_path: Any):
        self.account = hint(token_path)[1]

    def authorize(self, _http: Any) -> "GoogleHttp":
        return GoogleHttp(self.account)


class GoogleHttp:
    def __init__(self, account: str):
        self.account = account

    def request(self, uri: str, method: str = "GET", body: Any = None, headers: dict | None = None,
                **_ignored: Any) -> tuple[Any, bytes]:
        import httplib2
        low = {k.lower(): v for k, v in (headers or {}).items()}
        if low.get("x-http-method-override", "").upper() == "GET":
            # The library's way round long addresses.
            uri, method, body = f"{uri}?{body}", "GET", None
        req: dict = {"account": self.account, "method": method, "url": uri}
        data = None
        if "/upload/" in uri and body is not None:
            data = body.encode() if isinstance(body, str) else bytes(body)
            req["content_type"] = low.get("content-type", "")
        elif body:
            req["body"] = body.decode() if isinstance(body, bytes) else body
        reading = method == "GET" or bool(READING_POSTS.search(uri.split("?")[0]))
        status, raw = ask("mail.google", req, reading=reading, data=data)
        return httplib2.Response({"status": str(status), "content-type": "application/json"}), raw

    def close(self) -> None:
        pass
