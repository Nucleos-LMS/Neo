"""neo-slack runs with ONLY the Neo app, and survives a revoked EchoBot token.

bot.py builds its primary Bolt app at import, so each case runs in a fresh
interpreter with a fake slack_bolt.App (Bolt's real one calls auth.test).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SCRIPT = r'''
import json, os, sys
sys.path.insert(0, os.environ["NEO_SRC"])
import slack_bolt
class FakeApp:
    def __init__(self, token=None, **kw):
        if token in os.environ.get("REVOKED", "").split(","):
            raise RuntimeError("invalid_auth")
        self.token = token
        self.client = type("C", (), {"token": token})()
        self.listeners = []
    def _deco(self, *a, **k):
        return lambda fn: fn
    event = shortcut = action = view = command = message = _deco
slack_bolt.App = FakeApp
from neo.channels.slack import bot
from neo.channels.slack import apps
print(json.dumps({"primary": bot._PRIMARY, "tok": bot._primary_bot_token(),
                  "app_tok": bot._primary_app_token(),
                  "recv": bot._receiving_app(),
                  "extra": bot.start_extra_apps(start_thread=False, app_factory=FakeApp)}))
'''


def _run(**env):
    base = {"PATH": os.environ["PATH"], "NEO_SRC": str(ROOT),
            "NEO_DATA": tempfile.mkdtemp(), "NEO_STATE_DB": tempfile.mkdtemp() + "/s.db",
            "HOME": tempfile.mkdtemp(), "SLACK_SIGNING_SECRET": "x",
            "WORKSPACE_BASE": tempfile.mkdtemp()}
    base.update(env)
    r = subprocess.run([sys.executable, "-I", "-c", SCRIPT], env=base, cwd=ROOT,
                       capture_output=True, text=True, timeout=90)
    return r


ECHO = {"SLACK_BOT_TOKEN": "xoxb-echo", "SLACK_APP_TOKEN": "xapp-echo"}
NEO = {"SLACK_NEO_BOT_TOKEN": "xoxb-neo", "SLACK_NEO_APP_TOKEN": "xapp-neo"}


def _out(r):
    assert r.returncode == 0, r.stderr[-800:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_both_apps_echo_primary_neo_extra():
    o = _out(_run(**ECHO, **NEO))
    assert o["primary"] == "echo" and o["tok"] == "xoxb-echo" and o["extra"] == ["neo"]


def test_neo_only_when_echo_tokens_absent():
    o = _out(_run(**NEO))
    assert o == {"primary": "neo", "tok": "xoxb-neo", "app_tok": "xapp-neo",
                 "recv": "neo", "extra": []}


def test_survives_revoked_echo_token():
    o = _out(_run(**ECHO, **NEO, REVOKED="xoxb-echo"))
    assert o["primary"] == "neo" and o["tok"] == "xoxb-neo" and o["app_tok"] == "xapp-neo"


def test_explicit_disable_switch():
    o = _out(_run(**ECHO, **NEO, NEO_SLACK_DISABLE_ECHO="1"))
    assert o["primary"] == "neo"


def test_no_app_at_all_imports_without_crashing():
    """No tokens (a fresh org before setup, or all revoked): bot.py imports with
    no primary app; main() idles instead of exiting into a restart loop."""
    r = _run()
    assert r.returncode == 0, r.stderr[-800:]
    o = json.loads(r.stdout.strip().splitlines()[-1])
    assert o["primary"] is None and o["tok"] == ""
