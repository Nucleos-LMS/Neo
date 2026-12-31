"""The turn's side of neo/domain/app_sends.py: a service's API without its key.

    from neo.core import turn_api
    out = turn_api.call("clickup", "POST", "/task/86abc/comment", json={"comment_text": "hi"})

A call that reads comes straight back. Any other call puts the exact content to
the person and waits a little; ``turn_send.NotSentYet`` with status ``pending``
means they have not answered yet and their yes still sends it: never ask again.
"""
from __future__ import annotations

import io
import json as _json
import urllib.error
from typing import Any

from neo.core import turn_send
from neo.core.turn_send import in_turn  # noqa: F401 - the wrappers ask it here

#: Error codes of a read that say "this one needs the person's yes".
_ASKS = "asks"


def info(slug: str, account: str | None = None) -> dict:
    out = turn_send._call("/internal/turn/read",
                          {"read": "app.info", "args": {"slug": slug, "account": account}})
    if not out.get("ok"):
        return {"connected": False, "code": out.get("error") or "refused",
                "message": out.get("message") or "Neo's service did not answer"}
    return out.get("result") or {}


def need(slug: str, account: str | None, disabled: type[Exception]) -> dict:
    """``info``, or the wrapper's own "not connected" error."""
    out = info(slug, account)
    if not out.get("connected"):
        raise disabled(out.get("message") or f"{slug} is not connected")
    return out


def call(slug: str, method: str, path: str, *, params: Any = None, json: Any = None,
         account: str | None = None, wait: float = turn_send.WAIT_S) -> dict:
    """{"status", "body"} of the service's own answer."""
    request = {"slug": slug, "method": method.upper(), "path": path, "params": params,
               "json": json, "account": account}
    if request["method"] in ("GET", "HEAD", "POST"):
        out = turn_send._call("/internal/turn/read", {"read": "app.get", "args": request})
        if out.get("ok"):
            return out.get("result") or {}
        if out.get("error") != _ASKS:
            raise turn_send.ReadRefused(out.get("message") or out.get("error") or "refused")
    return turn_send.send("app.request", request, wait=wait)


def fetch(slug: str, method: str, path: str, **kw: Any) -> Any:
    """``call`` for the wrappers: the body, or urllib's HTTPError as before."""
    out = call(slug, method, path, **kw)
    status = int(out.get("status") or 0)
    if not 200 <= status < 300:
        body = out.get("body")
        text = body if isinstance(body, str) else _json.dumps(body)
        raise urllib.error.HTTPError(path, status, f"HTTP {status}", None, io.BytesIO(text.encode()))
    return out.get("body")
