#!/usr/bin/env python3
"""``neo mail`` — the requester's OWN mailbox, from inside any turn.

WHY: an isolated member turn runs as its own OS user
and cannot open the DB or any token file, so it could not read the Google
mailbox its requester had connected. This is the turn side of the broker: it
calls Neo's own loopback API with the turn's token (X-Neo-Turn-Token), and the
server resolves the requester's OWN connected mailbox through the provider-
neutral mail interface (Microsoft 365, Google, or any app that declares
``mail:<protocol>``). The token never leaves the server; this file holds no
credentials and imports nothing from neo.*.

    neo mail accounts                      # your connected mailboxes (keys)
    neo mail inbox   [--account KEY]       # what needs you (Home's list)
    neo mail search  "QUERY" [--account KEY] [--top N]
    neo mail read    MESSAGE_ID [--account KEY]

QUERY uses the provider's own syntax; each answer says which ``provider``
served it. One search proves nothing about absence: sweep several phrasings
before saying an email does not exist. Drafting stays on the draft-card path;
this tool never sends.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def _base() -> str:
    return f"http://127.0.0.1:{os.environ.get('VULCAN_PORT') or '8443'}"


def call(method: str, path: str, params: dict | None = None) -> tuple[int, object]:
    """One loopback API call as this turn's requester. Returns (status, json);
    status 0 means the API could not be reached at all."""
    # NEO_TURN_TOKEN only: the spawner (turn_principal.ENV) never sets a
    # legacy ECHO_ spelling, and neo_turn_store reads the same single name.
    token = (os.environ.get("NEO_TURN_TOKEN") or "").strip()
    q = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    url = _base() + path + (("?" + urllib.parse.urlencode(q)) if q else "")
    req = urllib.request.Request(url, method=method,
                                 data=b"" if method == "POST" else None)
    if token:
        req.add_header("X-Neo-Turn-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=45) as r:  # noqa: S310 — loopback only
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, {"error": f"http {e.code}"}
    except (urllib.error.URLError, OSError, ValueError) as e:
        return 0, {"error": f"neo api unreachable: {e}"}


def emit(status: int, body: object) -> int:
    print(json.dumps(body, indent=1, ensure_ascii=False))
    if status == 401:
        sys.stderr.write("not signed in: this needs the turn's NEO_TURN_TOKEN\n")
    return 0 if 200 <= status < 300 else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="neo mail",
                                description="Your OWN mailbox, via Neo's loopback broker.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("accounts", help="your connected mailboxes")
    i = sub.add_parser("inbox", help="inbox, minus what you already answered")
    s = sub.add_parser("search", help="provider-native search")
    s.add_argument("query")
    s.add_argument("--top", type=int, default=10)
    r = sub.add_parser("read", help="one full message, body included")
    r.add_argument("message_id")
    for sp in (i, s, r):
        sp.add_argument("--account", default="",
                        help="key from `neo mail accounts` (default: your first)")
    a = p.parse_args(argv)
    if a.cmd == "accounts":
        return emit(*call("GET", "/api/mail/accounts"))
    if a.cmd == "inbox":
        st, body = call("GET", "/api/inbox", {"account": a.account})
        if st == 200 and isinstance(body, dict) and body.get("connected") is False:
            return emit(404, {**body, "hint": "no mailbox connected: run "
                              "`neo mail accounts` and offer a CONNECT_CARD"})
        return emit(st, body)
    if a.cmd == "search":
        return emit(*call("GET", "/api/mail/search",
                          {"q": a.query, "top": a.top, "account": a.account}))
    return emit(*call("GET", "/api/inbox/" + urllib.parse.quote(a.message_id, safe=""),
                      {"account": a.account}))


if __name__ == "__main__":
    sys.exit(main())
