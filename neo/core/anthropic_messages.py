"""Native Anthropic Messages dialect for Neo's loop — with prompt caching.

Neo's loop speaks OpenAI chat-completions to every provider. For Claude that
meant Anthropic's OpenAI-compatible endpoint, which (platform.claude.com/docs
/en/api/openai-sdk) does NOT support prompt caching: every round trip of a
tool loop re-sent and re-processed the whole prefix (a ~9k-token system
prompt, the tool schemas, and the growing transcript) from scratch, while
Claude Code reads the same prefix from cache. The speed baseline
(docs/history/NEO-SPEED-BASELINE.md) measured that gap.

This module is the wire translation, nothing more:

    OpenAI-shaped payload  ->  POST /v1/messages  ->  OpenAI-shaped response

so the loop above it — guards, rulebook, card gates, folding, checkpoints —
is byte-for-byte the same code on either dialect. It adds ``cache_control``
breakpoints (Anthropic allows four): the tool list, the system prompt, and the
two newest user-role messages (a rolling pair, so each step reads the previous
step's prefix from cache and writes its own).

``ECHO_NEO_ANTHROPIC_NATIVE=0`` is the kill switch (back to the compat
endpoint). Errors propagate as ``urllib.error.HTTPError`` exactly like the
compat transport, so the loop classifies them the same way.
"""
from __future__ import annotations

import json
import urllib.request
from typing import Any, Callable, Iterable, Optional

from neo.core.config import setting

API_VERSION = "2023-06-01"
DIALECT = "anthropic_messages"
_EPHEMERAL = {"type": "ephemeral"}
_STOP = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls",
         "max_tokens": "length", "refusal": "content_filter",
         "pause_turn": "stop"}


class StreamIncomplete(Exception):
    """The Messages SSE stream ended or broke before message_stop."""


def enabled() -> bool:
    return setting("NEO_ANTHROPIC_NATIVE", "1").strip().lower() not in (
        "0", "false", "no", "off")


def applies(spec: dict) -> bool:
    """Is this provider spec served natively right now?"""
    return (spec or {}).get("dialect") == DIALECT and enabled()


# --------------------------------------------------------------------------- #
# request                                                                     #
# --------------------------------------------------------------------------- #

def _text_blocks(content: Any) -> list[dict]:
    """OpenAI message content (str or a parts list) as Messages blocks."""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content.strip() else []
    out: list[dict] = []
    for part in content if isinstance(content, list) else [content]:
        if isinstance(part, str):
            if part.strip():
                out.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            if str(part.get("text") or "").strip():
                out.append({"type": "text", "text": str(part["text"])})
        elif kind == "image_url":
            url = str((part.get("image_url") or {}).get("url") or "")
            if url.startswith("data:") and ";base64," in url:
                media, data = url[5:].split(";base64,", 1)
                out.append({"type": "image", "source": {
                    "type": "base64", "media_type": media, "data": data}})
            elif url:
                out.append({"type": "image", "source": {"type": "url", "url": url}})
        else:
            out.append({"type": "text", "text": json.dumps(part)[:20000]})
    return out


def _tool_use(call: dict) -> dict:
    fn = call.get("function") or {}
    raw = fn.get("arguments")
    try:
        args = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or {})
    except ValueError:
        args = {"_unparsed_arguments": str(raw)[:4000]}
    if not isinstance(args, dict):
        args = {"value": args}
    return {"type": "tool_use", "id": str(call.get("id") or ""),
            "name": str(fn.get("name") or ""), "input": args}


def _tool_result(msg: dict) -> dict:
    content = msg.get("content")
    if not isinstance(content, str):
        content = json.dumps(content) if content is not None else ""
    return {"type": "tool_result", "tool_use_id": str(msg.get("tool_call_id") or ""),
            "content": content or "(no output)"}


def _as_text(block: dict) -> dict:
    if block.get("type") == "tool_use":
        return {"type": "text", "text": f"[called {block.get('name')}("
                f"{json.dumps(block.get('input') or {})[:4000]})]"}
    if block.get("type") == "tool_result":
        return {"type": "text", "text": f"[tool result]\n{block.get('content')}"}
    return block


def to_request(payload: dict) -> dict:
    """An OpenAI chat-completions payload as a Messages request body."""
    system_parts: list[str] = []
    turns: list[dict] = []   # {"role", "content": [blocks]}

    def push(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)   # Messages needs alternation
        else:
            turns.append({"role": role, "content": list(blocks)})

    for m in payload.get("messages") or []:
        role = m.get("role")
        if role == "system":
            text = m.get("content")
            if isinstance(text, str) and text.strip():
                system_parts.append(text)
            continue
        if role == "tool":
            push("user", [_tool_result(m)])
        elif role == "assistant":
            blocks = _text_blocks(m.get("content"))
            blocks += [_tool_use(c) for c in (m.get("tool_calls") or [])]
            push("assistant", blocks or [{"type": "text", "text": "(no reply)"}])
        else:
            push("user", _text_blocks(m.get("content"))
                 or [{"type": "text", "text": "(empty message)"}])

    if not any((t or {}).get("function", {}).get("name")
               for t in payload.get("tools") or []):
        # Messages refuses tool_use / tool_result blocks in a request that
        # declares no tools (the loop's tool-less backstop step does exactly
        # that). Render them as text: same information, valid request.
        for t in turns:
            t["content"] = [_as_text(b) for b in t["content"]]

    # Rolling cache breakpoints on the two newest USER-role turns: this step
    # writes the cache at the newest; the next step finds it at what is then
    # the second-newest (its prefix is unchanged), and so on.
    marked = 0
    for t in reversed(turns):
        if marked >= 2:
            break
        if t["role"] == "user" and t["content"]:
            t["content"][-1] = {**t["content"][-1], "cache_control": _EPHEMERAL}
            marked += 1

    body: dict[str, Any] = {
        "model": payload.get("model"),
        "max_tokens": int(payload.get("max_tokens")
                          or payload.get("max_completion_tokens") or 4096),
        "messages": turns,
    }
    if system_parts:
        body["system"] = [{"type": "text", "text": "\n\n".join(system_parts),
                           "cache_control": _EPHEMERAL}]
    tools = []
    for t in payload.get("tools") or []:
        fn = (t or {}).get("function") or {}
        if not fn.get("name"):
            continue
        tools.append({"name": fn["name"],
                      "description": str(fn.get("description") or ""),
                      "input_schema": fn.get("parameters")
                      or {"type": "object", "properties": {}}})
    if tools:
        tools[-1] = {**tools[-1], "cache_control": _EPHEMERAL}
        body["tools"] = tools
    # Claude 5.x models 400 on a non-default temperature/top_p (claude-api
    # reference): pass them through only for models that still take them.
    from neo.core.intelligence import rejects_sampling_params  # noqa: WPS433
    if not rejects_sampling_params(str(payload.get("model") or "")):
        for k in ("temperature", "top_p"):
            if k in payload:
                body[k] = payload[k]
    if payload.get("stop"):
        stop = payload["stop"]
        body["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    return body


# --------------------------------------------------------------------------- #
# response                                                                    #
# --------------------------------------------------------------------------- #

def _shape(text: str, calls: list[dict], stop: Optional[str],
           usage: Optional[dict]) -> dict:
    msg: dict = {"role": "assistant", "content": text or None}
    if calls:
        msg["tool_calls"] = calls
    out: dict = {"choices": [{"message": msg,
                              "finish_reason": _STOP.get(stop or "", stop)}]}
    if usage:
        out["usage"] = usage
    return out


def _call(block: dict) -> dict:
    return {"id": block.get("id"), "type": "function",
            "function": {"name": block.get("name"),
                         "arguments": json.dumps(block.get("input") or {})}}


def from_response(body: dict) -> dict:
    """A Messages response as the OpenAI chat-completions shape the loop reads."""
    text, calls = [], []
    for b in body.get("content") or []:
        if b.get("type") == "text":
            text.append(b.get("text") or "")
        elif b.get("type") == "tool_use":
            calls.append(_call(b))
    return _shape("".join(text), calls, body.get("stop_reason"), body.get("usage"))


# --------------------------------------------------------------------------- #
# transport                                                                   #
# --------------------------------------------------------------------------- #

def _request(spec: dict, cred: Any, body: dict, *, stream: bool) -> urllib.request.Request:
    """``cred`` is the router's Decision (spawn_options.auth_env): its
    headers are the seat's bearer + OAuth beta or the org key. A bare key
    string is refused by providers.auth_headers — nothing here picks one."""
    from neo.core import providers as _providers  # noqa: WPS433 — lazy: cycle
    headers = {**_providers.auth_headers(spec, cred, native=True),
               "anthropic-version": API_VERSION,
               "content-type": "application/json"}
    if stream:
        headers["accept"] = "text/event-stream"
    return urllib.request.Request(
        spec["base"].rstrip("/") + "/messages",
        data=json.dumps(body).encode(), headers=headers, method="POST")


def _open(req: urllib.request.Request, timeout_sec: int):
    """Module-level so tests inject a fake transport."""
    return urllib.request.urlopen(req, timeout=timeout_sec)


def post(spec: dict, key: str, payload: dict, timeout_sec: int) -> dict:
    """One blocking step."""
    with _open(_request(spec, key, to_request(payload), stream=False),
               timeout_sec) as resp:
        return from_response(json.loads(resp.read().decode("utf-8", "replace")))


def _events(lines: Iterable) -> Iterable[dict]:
    for raw in lines:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        line = line.rstrip("\r\n")
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        evt = json.loads(data)  # a malformed frame raises -> caller falls back
        if not isinstance(evt, dict):
            raise StreamIncomplete(f"non-object SSE frame: {data[:80]!r}")
        yield evt


def stream(spec: dict, key: str, payload: dict, timeout_sec: int,
           on_text: Callable[[str], None],
           on_frame: Optional[Callable[[], None]] = None) -> dict:
    """One STREAMED step: text deltas to ``on_text`` as they arrive; returns
    the same shape as :func:`post`. Raises on any break so the loop falls
    back to the blocking step."""
    body = to_request(payload)
    body["stream"] = True
    text: list[str] = []
    blocks: dict[int, dict] = {}
    stop = None
    usage: dict = {}
    done = False
    with _open(_request(spec, key, body, stream=True), timeout_sec) as resp:
        for evt in _events(resp):
            kind = evt.get("type")
            if kind == "error":
                raise StreamIncomplete(f"in-stream error: {str(evt.get('error'))[:200]}")
            if kind == "message_start":
                usage.update((evt.get("message") or {}).get("usage") or {})
            elif kind == "content_block_start":
                cb = dict(evt.get("content_block") or {})
                if cb.get("type") == "tool_use":
                    cb["_json"] = ""
                    if on_frame is not None:
                        on_frame()
                blocks[int(evt.get("index", 0))] = cb
            elif kind == "content_block_delta":
                d = evt.get("delta") or {}
                cb = blocks.setdefault(int(evt.get("index", 0)), {"type": "text"})
                if d.get("type") == "text_delta" and d.get("text"):
                    if on_frame is not None:
                        on_frame()
                    text.append(d["text"])
                    on_text(d["text"])
                elif d.get("type") == "input_json_delta":
                    cb["_json"] = cb.get("_json", "") + (d.get("partial_json") or "")
            elif kind == "message_delta":
                stop = (evt.get("delta") or {}).get("stop_reason") or stop
                usage.update({k: v for k, v in (evt.get("usage") or {}).items()
                              if v is not None})
            elif kind == "message_stop":
                done = True
                break
    if not done:
        raise StreamIncomplete("stream ended before message_stop")
    calls = []
    for i in sorted(blocks):
        cb = blocks[i]
        if cb.get("type") != "tool_use":
            continue
        raw = cb.get("_json") or ""
        try:
            cb["input"] = json.loads(raw) if raw.strip() else (cb.get("input") or {})
        except ValueError as e:
            raise StreamIncomplete(f"tool input JSON incomplete: {e}") from e
        calls.append(_call(cb))
    return _shape("".join(text), calls, stop, usage or None)
