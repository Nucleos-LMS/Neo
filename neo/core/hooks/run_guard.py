"""Start one of the send guards with the instance's settings in its environment.

    run_guard.py pretooluse_email_send.py      (the hook's JSON stays on stdin)

The settings file is read here exactly as systemd reads it for Neo's services
(EnvironmentFile=), and is never run as a script: in a shell, an unquoted
``NAME=two words`` ended the hook before the guard ran, and ``$(...)`` was a
command. Claude Code stops a tool only on exit code 2, so whatever goes wrong
here ends in 2 with the reason on stderr.

The Neo service puts the question (neo/web/routes/send_approval.py), and only
its explicit "allow" for this one call lets the tool run: the answer is a press
of a button, which reaches the service and no other process. A turn that runs
under its own Linux account may not read the settings file; it asks with its
turn token. A Claude that Neo started without a task has no such token, and
signs its call with the service secret from that file instead.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

EXIT_BLOCK = 2

_SPACE = b" \t\n\r"
_NEWLINE = b"\n\r"
_NAME = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*")


def parse_settings(raw: bytes) -> dict[bytes, bytes]:
    """systemd's parse_env_file(), state for state. ValueError when systemd
    would refuse the whole file; a single line it would skip is skipped."""
    if b"\0" in raw:
        raise ValueError("it contains a NUL byte")
    out: dict[bytes, bytes] = {}
    key, value = bytearray(), bytearray()
    keep = 0   # this much of value is quoted or escaped: never trimmed
    state = "pre_key"

    def push() -> None:
        name = bytes(key).rstrip(_SPACE)
        val = bytes(value)
        if state == "value":
            val = val[:keep] + val[keep:].rstrip(_SPACE)
        try:
            text = name.decode("utf-8") + val.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("it is not valid UTF-8") from None
        if any(ord(c) & 0xFFFE == 0xFFFE or 0xFDD0 <= ord(c) <= 0xFDEF for c in text):
            raise ValueError("it has characters systemd refuses")
        if _NAME.fullmatch(name):
            out[name] = val

    for n in raw:
        c = bytes((n,))
        if state == "pre_key":
            if c in b"#;":
                state = "comment"
            elif c not in _SPACE:
                key, value, keep, state = bytearray(c), bytearray(), 0, "key"
        elif state == "key":
            if c in _NEWLINE:
                state = "pre_key"
            elif c == b"=":
                state = "pre_value"
            else:
                key += c
        elif state in ("pre_value", "value"):
            if c in _NEWLINE:
                push()
                state = "pre_key"
            elif c == b"\\":
                keep, state = len(value), "escape"
            elif state == "value":
                value += c
            elif c == b"'":
                state = "single"
            elif c == b'"':
                state = "double"
            elif c not in _SPACE:   # a value goes on after a closing quote
                keep, state = len(value), "value"
                value += c
        elif state == "escape":
            if c not in _NEWLINE:
                value += c
            keep, state = len(value), "value"
        elif state == "single":
            if c == b"'":
                state = "pre_value"
            else:
                value += c
        elif state == "double":
            if c == b'"':
                state = "pre_value"
            elif c == b"\\":
                state = "double_escape"
            else:
                value += c
        elif state == "double_escape":
            if c in b'"\\`$':
                value += c
            elif c != b"\n":
                value += b"\\" + c
            state = "double"
        elif state == "comment":
            if c == b"\\":
                state = "comment_escape"
            elif c in _NEWLINE:
                state = "pre_key"
        elif state == "comment_escape":
            state = "pre_key" if c in _NEWLINE else "comment"
    if state not in ("pre_key", "key", "comment", "comment_escape"):
        push()
    return out


def read_settings() -> dict[bytes, bytes]:
    """The instance's settings; {} only for a checkout that never had any."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from neo.core import paths

    path = paths.env_file()
    try:
        if not path.is_file() and path.exists():
            raise ValueError(f"{path} is not a regular file")
        raw = path.read_bytes()
    except FileNotFoundError:
        if paths._conf("NEO_ENV_FILE") or path.is_symlink():
            raise
        return {}
    try:
        return parse_settings(raw)
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from None


ROUTE = "/internal/turn/send-approval"
# Longer than the service waits for an answer, shorter than the hook's own
# "timeout" in settings.example.json.
SERVICE_WAIT_SEC = 420
MAX_CALL_BYTES = 8_000_000


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def service_url(env: Any = None) -> str:
    """This machine's Neo service, found the way tools/neo_turn_store.py does."""
    env = os.environ if env is None else env
    base = env.get("NEO_TURN_STORE_URL") or env.get("ECHO_TURN_STORE_URL") or ""
    u = urllib.parse.urlsplit(base)
    if u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1"):
        return f"http://{u.netloc}{ROUTE}"
    return f"http://127.0.0.1:{env.get('VULCAN_PORT') or '8443'}{ROUTE}"


def needs_an_answer(call: object) -> bool:
    """False for a call neither guard asks about ("list_comments"): the matchers
    are wider than the guards, and reading must not depend on the service."""
    if not isinstance(call, dict) or not isinstance(call.get("tool_name"), str):
        return True
    try:
        from neo.core.hooks import pretooluse_email_send as guard
        return (guard.is_slack_post(call["tool_name"])
                or guard.is_send_tool(call["tool_name"], call.get("tool_input")))
    except Exception:  # noqa: BLE001 -- cannot judge it: ask
        return True


def service_answer(guard: str, payload: dict, env: Any = None) -> tuple[int, str]:
    """Have the Neo service put the question: (exit code, message) for this
    call. Raises when it did not."""
    env = os.environ if env is None else env
    data = json.dumps({"guard": guard, "payload": payload}).encode()
    if len(data) > MAX_CALL_BYTES:
        raise ValueError("the tool call is too large to show for approval")
    headers = {"Content-Type": "application/json"}
    token = env.get("NEO_TURN_TOKEN") or env.get("ECHO_TURN_TOKEN") or ""
    if token:
        headers["X-Neo-Turn-Token"] = token
    else:
        from neo.core import internal_auth
        signed = internal_auth.sign(ROUTE, data, environ=env)
        if not signed:
            raise PermissionError("there is no turn token to ask the Neo service with")
        headers[internal_auth.HEADER] = signed
    req = urllib.request.Request(service_url(env), method="POST", data=data, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(req, timeout=SERVICE_WAIT_SEC) as r:
            status, body = r.status, r.read(100_000)
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read(100_000)
    except OSError as e:
        raise RuntimeError(f"the Neo service did not answer: {e}") from None
    try:
        out = json.loads(body)
    except ValueError:
        out = None
    out = out if isinstance(out, dict) else {}
    if status == 200 and out.get("ok") is True and out.get("decision") == "allow":
        return 0, ""
    if status == 200 and out.get("decision") == "block" and out.get("message"):
        return EXIT_BLOCK, str(out["message"])
    reason = out.get("reason") or ""
    raise RuntimeError(f"the Neo service refused to ask: "
                       f"{out.get('error') or f'http {status}'}{f' ({reason})' if reason else ''}")


def ask_service(guard: str, why: Exception) -> int:
    """For a turn that may not read the settings: the exit code for its call."""
    raw = sys.stdin.buffer.read(MAX_CALL_BYTES + 1)
    if len(raw) > MAX_CALL_BYTES:
        raise ValueError("the tool call is too large to show for approval")
    call = json.loads(raw)
    if not needs_an_answer(call):
        return 0
    try:
        code, message = service_answer(guard, call)
    except Exception as e:
        raise type(e)(f"{why}; and {e}") from None
    if message:
        print(message, file=sys.stderr)
    return code


def main(argv: list[str]) -> int:
    try:
        guard = Path(__file__).resolve().with_name(argv[0])
        # The file wins over the caller's environment, as it does in a unit.
        try:
            settings = read_settings()
        except PermissionError as e:
            return ask_service(argv[0], e)
        except Exception:
            if not needs_an_answer(json.loads(sys.stdin.buffer.read(MAX_CALL_BYTES))):
                return 0
            raise
        env = {**os.environb, **settings}
        os.execve(sys.executable, [sys.executable, str(guard)], env)
    except Exception as e:  # noqa: BLE001 - every failure must stop the send
        print(f"blocked: the approval guard cannot read its settings or start ({e})",
              file=sys.stderr)
    return EXIT_BLOCK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
