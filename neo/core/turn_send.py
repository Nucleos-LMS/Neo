"""The turn's side of ``neo/core/service_send.py``: ask, wait, read. No keys.

    from neo.core import turn_send
    if turn_send.in_turn():
        done = turn_send.send("slack.post", {"channel": "C0123", "text": "hi"})

``send`` returns once the message is out. In every other case it raises
``NotSentYet`` with the status: ``pending`` means the person has not answered,
and their later yes still sends it, so it must not be asked again.
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from neo.core import turn_principal as tp
from neo.core.env_guard import under_test

WAIT_S = 50         # inside a turn's limit for one command


class NotSentYet(RuntimeError):
    def __init__(self, view: dict):
        self.view, self.id = view, view.get("id")
        self.status = view.get("status") or view.get("error") or "failed"
        super().__init__(f"{self.status}: {view.get('message') or 'not sent'}")


class ReadRefused(RuntimeError):
    pass


def in_turn() -> bool:
    return bool((os.environ.get(tp.ENV) or "").strip())


_UNKNOWN = {"status": "unknown", "message": "Neo's service gave no answer, so this may or may not have "
                                            "been sent. Check before trying again."}


def _call(path: str, body: dict) -> dict:
    # A test run started by a turn has the turn's token: keep it off the live service.
    if under_test() and not os.environ.get("ECHO_ALLOW_TEST_SEND"):
        raise RuntimeError("the Neo service is not called from a test")
    port = (os.environ.get("VULCAN_PORT") or "8443").strip()
    req = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}{path}", data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", tp.HEADER: (os.environ.get(tp.ENV) or "").strip()})
    # No proxy from the environment: the token goes to this host only.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=120) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            out = json.loads(e.read())
        except ValueError:
            out = {}
        out = {"error": f"http_{e.code}", **(out if isinstance(out, dict) else {}), "ok": False}
        return out if e.code < 500 or out.get("status") else {**out, **_UNKNOWN}
    except (OSError, http.client.HTTPException, ValueError) as e:       # cut off, or no service
        return {"error": type(e).__name__, "ok": False, **_UNKNOWN}


def ask(path: str, request: dict, files: list[str | Path] | None = None) -> dict:
    """Hold the send and put the question. Returns the view, does not wait."""
    raw = [{"name": Path(f).name, "data_b64": base64.b64encode(Path(f).read_bytes()).decode()}
           for f in files or []]
    out = _call("/internal/turn/send", {"path": path, "request": request, "files": raw})
    if not out.get("ok"):
        raise NotSentYet(out)
    return out


def status(send_id: str, wait: float = 0) -> dict:
    return _call("/internal/turn/send-status", {"id": send_id, "wait": wait})


def send(path: str, request: dict, files: list[str | Path] | None = None,
         *, wait: float = WAIT_S) -> dict:
    """Ask, wait up to ``wait`` seconds, return the path's result once sent."""
    v, end = ask(path, request, files), time.monotonic() + wait
    while v.get("status") in ("pending", "sending") and time.monotonic() < end:
        v = {**v, **status(v["id"], wait=min(25, max(0, end - time.monotonic())))}
        if not v.get("ok"):
            break
    if not v.get("ok") or v.get("status") != "sent":
        raise NotSentYet(v)
    return v.get("result") or {}


def read(name: str, args: dict | None = None) -> Any:
    out = _call("/internal/turn/read", {"read": name, "args": args or {}})
    if not out.get("ok"):
        raise ReadRefused(out.get("message") or out.get("error") or "refused")
    return out.get("result")
