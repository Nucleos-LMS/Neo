"""Slack works for ANY org with ONE app.

Clean-room: a made-up org (Zephyr Labs: team T0ZEPH01, bot U0ZBOT1, domain
zephyr.example, assistant "Juno") with a single Slack app and no Product11
value anywhere. bot.py builds its primary app at import, so each scenario runs
in a fresh interpreter with a fake slack_bolt.App and fake Slack clients. No
real socket is opened and nothing is sent.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

DRIVER = r'''
import json, os, sys, time, sqlite3
sys.path.insert(0, os.environ["NEO_SRC"])
import slack_bolt
class FakeApp:
    def __init__(self, token=None, **kw):
        if token in os.environ.get("REVOKED", "").split(","):
            raise RuntimeError("invalid_auth")
        self.token = token
        self.client = type("C", (), {"token": token})()
    def _deco(self, *a, **k):
        return lambda fn: fn
    event = shortcut = action = view = command = message = _deco
slack_bolt.App = FakeApp
from neo.channels.slack import bot, apps, access, slack_api
mode = sys.argv[1]
out = {"primary": bot._PRIMARY, "usable": apps.usable_names(),
       "status": bot.setup_status()["state"]}
if mode == "none":
    seen = []
    bot._watch_for_apps = lambda *a, **k: seen.append("waiting")
    bot.main()
    out["main_waited"] = seen == ["waiting"]
    print(json.dumps(out)); sys.exit(0)

if mode == "rekey":
    # New keys saved while the bot runs: restart, but only on a finished save.
    boot = apps.saved_fp("neo")
    seen, exits = [boot], []
    apps.usable_names = lambda: ["neo"]
    apps.saved_fp = lambda name: seen.pop(0) if len(seen) > 1 else seen[0]
    bot.start_extra_apps = lambda *a, **k: []
    bot.os._exit = lambda code: exits.append(code)
    def cycle(*fps):
        seen[:] = fps; exits.clear()
        bot._watch_for_apps(0, sleep=lambda s: None, max_cycles=1)
        return len(exits)
    out["same"] = cycle(boot)
    out["replaced"] = cycle("new.new")
    out["half_saved"] = cycle("new.old", "new.new")
    out["put_back"] = cycle("new.old", boot)
    print(json.dumps(out)); sys.stdout.flush(); sys.exit(0)

# the org: one member (member_a), plus accounts that must never get in
db = os.environ["NEO_STATE_DB"]
c = sqlite3.connect(db)
now = int(time.time())
for e in ("member_a@zephyr.example", "gina.guest@zephyr.example", "gone@zephyr.example",
          "bot@zephyr.example", "conn@other.example"):
    c.execute("INSERT OR IGNORE INTO users (id,email,name,role,is_primary,created_at) "
              "VALUES (?,?,?,?,0,?)", (e, e, e.split("@")[0], "member", now))
c.commit(); c.close()
PROFILES = {
 "UALICE": {"profile": {"email": "member_a@zephyr.example"}, "team_id": "T0ZEPH01"},
 "UGUEST": {"profile": {"email": "gina.guest@zephyr.example"}, "team_id": "T0ZEPH01", "is_restricted": True},
 "UGONE":  {"profile": {"email": "gone@zephyr.example"}, "team_id": "T0ZEPH01", "deleted": True},
 "UBOT":   {"profile": {"email": "bot@zephyr.example"}, "team_id": "T0ZEPH01", "is_bot": True},
 "UCONN":  {"profile": {"email": "conn@other.example"}, "team_id": "T0OTHR01", "is_stranger": True},
 "USTRANGER": {"profile": {"email": "rando@elsewhere.example"}, "team_id": "T0ZEPH01"},
 "UNOMAIL": {"profile": {}, "team_id": "T0ZEPH01"},
}
posts = []
# The access notice leaves through the one guarded Slack door, so count there.
from neo.domain.app_plugins.slack import transmit as _door
_door.post = lambda **kw: posts.append(("door", kw))
class Client:
    token = bot._primary_bot_token()
    def users_info(self, user):
        if user not in PROFILES: raise RuntimeError("user_not_found")
        return {"user": dict(PROFILES[user], id=user)}
    def auth_test(self): return {"team_id": "T0ZEPH01", "user_id": "U0ZBOT1"}
    def chat_postMessage(self, **kw): posts.append(("client", kw)); return {"ok": True}
dispatched = []
bot._process = lambda e, c: dispatched.append(e["user"])
bot._stamp_event_received = lambda *a, **k: None
def dm(user, ts):
    return {"type": "message", "user": user, "channel": "D0ZEPH1", "channel_type": "im",
            "text": "hi", "ts": ts, "event_ts": ts, "team": "T0ZEPH01"}
cl = Client()
n = 0
def send(user, dup=False):
    global n
    n += 1
    ev = dm(user, f"1700000000.{n:06d}")
    bot.on_message(ev, cl, lambda *a, **k: None)
    if dup:
        bot.on_message(ev, cl, lambda *a, **k: None)   # socket + poll twin
    time.sleep(0.15)
    r = list(dispatched); dispatched.clear(); return r
res = {"member_a_once": send("UALICE", dup=True)}
for u in ("USTRANGER", "UGUEST", "UGONE", "UBOT", "UCONN", "UNOMAIL", "UMISSING"):
    res[u] = send(u)
out["res"] = res
out["stranger_notices"] = len(posts)
if mode == "allowlist":
    pass
# reply with THIS org's token
sent = []
class W:
    def __init__(self, token): self.token = token
    def chat_postMessage(self, **kw): sent.append(self.token); return {"ok": True, "ts": "1"}
slack_api._wc = lambda tok: W(tok)
slack_api.assert_can_send = lambda *a, **k: None
slack_api.post_message("D0ZEPH1", "hello from Juno")
out["reply_tokens"] = sent
out["outbound_app"] = apps.outbound_app()
out["health_ok"] = bot.inbound_health()["ok"]
out["status_after"] = bot.setup_status()["state"]
print(json.dumps(out))
'''


def _run(mode="member", **env):
    d = tempfile.mkdtemp()
    base = {"PATH": os.environ["PATH"], "NEO_SRC": str(ROOT), "NEO_DATA": d,
            "NEO_STATE_DB": d + "/s.db", "HOME": d, "SLACK_SIGNING_SECRET": "x",
            "WORKSPACE_BASE": d + "/ws", "NEO_ASSISTANT_NAME": "Juno"}
    base.update(env)
    r = subprocess.run([sys.executable, "-I", "-c", DRIVER, mode], env=base, cwd=ROOT,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-1500:]
    return json.loads(r.stdout.strip().splitlines()[-1])


ONE_NEO_SLOT = {"SLACK_NEO_BOT_TOKEN": "xoxb-zeph-bot", "SLACK_NEO_APP_TOKEN": "xapp-zeph-app"}
ONE_ECHO_SLOT = {"SLACK_BOT_TOKEN": "xoxb-zeph-bot", "SLACK_APP_TOKEN": "xapp-zeph-app"}


def _assert_org_ok(o, tok="xoxb-zeph-bot"):
    assert o["res"]["member_a_once"] == ["UALICE"], "member DM must dispatch exactly once"
    for u in ("USTRANGER", "UGUEST", "UGONE", "UBOT", "UCONN", "UNOMAIL", "UMISSING"):
        assert o["res"][u] == [], u
    assert o["stranger_notices"] == 0, "outsiders get silence, not a reply"
    assert o["reply_tokens"] == [tok]


def test_made_up_org_single_app_in_the_neo_slot_no_echo_app():
    o = _run(**ONE_NEO_SLOT)
    assert o["usable"] == ["neo"] and o["primary"] == "neo"
    _assert_org_ok(o)


def test_made_up_org_single_app_in_the_echo_slot():
    o = _run(**ONE_ECHO_SLOT)
    assert o["usable"] == ["echo"] and o["primary"] == "echo"
    _assert_org_ok(o)


def test_same_app_saved_in_both_slots_is_one_app_one_socket():
    o = _run(**ONE_ECHO_SLOT, **ONE_NEO_SLOT)
    assert len(o["usable"]) == 1
    _assert_org_ok(o)


def test_two_apps_reply_goes_out_with_a_live_app_when_echo_revoked():
    o = _run(SLACK_BOT_TOKEN="xoxb-old", SLACK_APP_TOKEN="xapp-old", **ONE_NEO_SLOT,
             REVOKED="xoxb-old")
    assert o["primary"] == "neo" and o["usable"] == ["neo"]
    _assert_org_ok(o)


def test_explicit_allowlist_still_restricts_members():
    o = _run(**ONE_NEO_SLOT, ALLOWED_USER_IDS="USOMEONEELSE")
    assert o["res"]["member_a_once"] == []          # a member, but not on the list
    assert o["stranger_notices"] == 1            # one short explanation, not silence


def test_allowlist_lets_listed_user_in():
    o = _run(**ONE_NEO_SLOT, ALLOWED_USER_IDS="UALICE")
    assert o["res"]["member_a_once"] == ["UALICE"]
    assert o["res"]["UGUEST"] == [] and o["res"]["USTRANGER"] == []


def test_no_tokens_at_all_imports_and_waits_instead_of_crashing():
    o = _run("none")
    assert o["primary"] is None and o["usable"] == [] and o["main_waited"] is True
    assert o["status"] == "not_configured"


def test_replaced_keys_restart_the_bot_only_once_the_save_is_finished():
    o = _run("rekey", **ONE_NEO_SLOT)
    assert o["primary"] == "neo"
    assert (o["same"], o["replaced"]) == (0, 1)
    assert (o["half_saved"], o["put_back"]) == (0, 0)


# ---- unit-level access cases --------------------------------------------
def test_notice_is_rate_limited_and_only_for_members(tmp_path, monkeypatch):
    from neo.channels.slack import access
    access.reset()
    db = tmp_path / "s.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE users (id TEXT, email TEXT, role TEXT)")
    c.execute("INSERT INTO users VALUES ('1','m@zephyr.example','member')")
    c.commit(); c.close()
    sent = []

    class C:
        def users_info(self, user):
            email = "m@zephyr.example" if user == "UM" else "x@else.example"
            return {"user": {"profile": {"email": email}, "team_id": "T1"}}
        def auth_test(self): return {"team_id": "T1"}
    import neo.channels.slack.access as a
    from neo.domain.app_plugins.slack import transmit as _tx
    # The notice leaves through the one Slack door, armed by the member.
    monkeypatch.setattr(_tx, "post", lambda **kw: sent.append(kw))
    monkeypatch.setattr(a, "_db_path", lambda: str(db))
    assert a.maybe_notice(C(), "D1", "UM", "not on the allowlist", now=1e6) is True
    assert a.maybe_notice(C(), "D1", "UM", "not on the allowlist", now=1e6 + 1) is False
    assert a.maybe_notice(C(), "D2", "UX", "not on the allowlist", now=1e6 + 2) is False
    assert a.maybe_notice(C(), "D3", "UM", "not a Neo member", now=1e6 + 99999) is False
    assert len(sent) == 1 and len(sent[0]["text"]) < 200
    assert sent[0]["armed_by"] == "m@zephyr.example"


def test_deactivated_neo_user_is_not_a_member(tmp_path):
    from neo.channels.slack import access
    db = tmp_path / "s.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE users (id TEXT, email TEXT, disabled INTEGER)")
    c.execute("INSERT INTO users VALUES ('1','a@z.example',1)")
    c.execute("INSERT INTO users VALUES ('2','b@z.example',0)")
    c.commit(); c.close()
    assert access.active_member_email("a@z.example", db_path=str(db)) is False
    assert access.active_member_email("b@z.example", db_path=str(db)) is True


def test_status_says_plainly_connected_but_nobody_allowed(tmp_path, monkeypatch):
    from neo.channels.slack import access

    class A:
        @staticmethod
        def usable_names(): return ["neo"]
    monkeypatch.delenv("ALLOWED_USER_IDS", raising=False)
    monkeypatch.setattr(access, "owner_ids", lambda: set())
    monkeypatch.setattr(access, "allow_all", lambda: False)
    db = tmp_path / "s.db"
    c = sqlite3.connect(db); c.execute("CREATE TABLE users (id TEXT, email TEXT)"); c.commit(); c.close()
    s = access.status(health={}, apps_mod=A, db_path=str(db))
    assert s["state"] == "connected_nobody_allowed" and "nobody is allowed" in s["message"]
    c = sqlite3.connect(db); c.execute("INSERT INTO users VALUES ('1','a@z.example')"); c.commit(); c.close()
    s = access.status(health={}, apps_mod=A, db_path=str(db))
    assert s["state"] == "connected_no_messages" and "no messages handled" in s["message"]
    s = access.status(health={"denied": 2, "last_denied_at": 5, "last_handled_at": 1},
                      apps_mod=A, db_path=str(db))
    assert s["state"] == "denying" and s["ok"] is False


# ---- guard: no deployment values, no EchoBot display name ----------------
_RUNTIME = ["neo/channels/slack/bot.py", "neo/channels/slack/apps.py",
            "neo/channels/slack/access.py", "neo/channels/slack/slack_api.py",
            "neo/channels/slack_host.py", "neo/domain/app_records/manifests/slack.json",
            "neo/domain/app_setup.py", "docs/channels/slack_app_setup.md"]


def test_guard_no_workspace_values_or_echobot_display_name_in_slack_runtime():
    bad = []
    for rel in _RUNTIME:
        if not (ROOT / rel).exists():
            continue  # docs/ is not part of the public tree
        txt = (ROOT / rel).read_text()
        for pat in (r"\b[TUA]0(?=[A-Z0-9]*[0-9])(?=[A-Z0-9]*[A-Z])[A-Z0-9]{7,}\b",
                    r"\bT0[A-Z0-9]{7,}\b", r"EchoBot\s*\("):
            for m in re.finditer(pat, txt):
                line = txt[:m.start()].count("\n") + 1
                bad.append(f"{rel}:{line}:{m.group(0)}")
    assert not bad, bad


def test_manifest_names_the_assistant_not_echobot():
    from neo.domain import app_setup
    m = json.loads(app_setup.render_manifest("slack", "https://neo.zephyr.example",
                                             org_name="Zephyr Labs", fmt="json"))
    assert "echo" not in m["display_information"]["name"].lower()
    assert m["features"]["bot_user"]["display_name"] == m["display_information"]["name"]
