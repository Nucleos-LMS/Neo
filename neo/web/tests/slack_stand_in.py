"""A stand-in Slack: a small local web server that answers the four calls the
setup screen makes, so a test never talks to the real one. ``Slack.reach``
points Neo's one opener for key checks at it."""
from __future__ import annotations

import json
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CLIENT = ("1234567890.0987654321", "a" * 32)
OTHER_CLIENT = ("1234567890.1111111111", "b" * 32)

# token -> (team id, team name, bot user, bot id, Slack app id)
BOTS = {
    "xoxb-right": ("T1", "Acme", "neo", "B1", "A0NEO"),
    "xoxb-second": ("T1", "Acme", "neo2", "B2", "A0TWO"),
    "xoxb-elsewhere": ("T9", "Other Co", "neo", "B9", "A0ELSE"),
}
APPS = {"xapp-1-A0NEO-right", "xapp-1-A0TWO-second", "xapp-1-A0ELSE-elsewhere"}
DEAD = {"xoxb-revoked": "token_revoked", "xapp-1-A0NEO-revoked": "token_revoked",
        "xoxb-uninstalled": "account_inactive", "xapp-1-A0NEO-noscope": "missing_scope"}


class Slack:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.dead = dict(DEAD)
        self.down = False
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                form = dict(urllib.parse.parse_qsl(self.rfile.read(n).decode()))
                tok = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                method = self.path.rsplit("/", 1)[-1]
                outer.calls.append(self.path)
                out = json.dumps(outer.answer(method, tok, form)).encode()
                self.send_response(503 if outer.down else 200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(out)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def answer(self, method: str, tok: str, form: dict) -> dict:
        if method == "oauth.v2.access":
            cid, sec = form.get("client_id"), form.get("client_secret")
            known = dict([CLIENT, OTHER_CLIENT])
            if cid not in known:
                return {"ok": False, "error": "invalid_client_id"}
            if known[cid] != sec:
                return {"ok": False, "error": "bad_client_secret"}
            return {"ok": False, "error": "invalid_code"}
        if tok in self.dead:
            return {"ok": False, "error": self.dead[tok]}
        if method == "apps.connections.open":
            return ({"ok": True, "url": "wss://stand-in.invalid/"} if tok in APPS
                    else {"ok": False, "error": "invalid_auth"})
        if tok not in BOTS:
            return {"ok": False, "error": "invalid_auth"}
        tid, team, user, bid, app = BOTS[tok]
        if method == "auth.test":
            return {"ok": True, "team_id": tid, "team": team, "user": user, "bot_id": bid}
        if method == "bots.info":
            return {"ok": True, "bot": {"id": bid, "app_id": app}}
        return {"ok": False, "error": "unknown_method"}

    def reach(self, req: urllib.request.Request, *, timeout: float = 20):
        """Stands in for neo.core.public_http.open_same_host."""
        host = urllib.parse.urlsplit(req.full_url)
        assert (host.scheme, host.netloc) == ("https", "slack.com"), req.full_url
        here = f"http://127.0.0.1:{self.httpd.server_port}{host.path}"
        return urllib.request.urlopen(urllib.request.Request(
            here, data=req.data, headers=dict(req.header_items()), method="POST"),
            timeout=timeout)
