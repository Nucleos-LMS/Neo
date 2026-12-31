"""Which Mac is the user sitting at?

The setup card used to list every paired Mac's problems on every device,
including an iPad that can do nothing about a Mac's Full Disk Access. It now
shows only the Mac this browser is on. The server's half: each heartbeat
records an opaque tag of the network it came from, and /api/desktop/status
says per device whether that matches the caller's — never the tag or the IP.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.tests.test_device_identity import (  # noqa: E402,F401
    ALEX, _login, app, client, env,
)

HOME = "73.0.0.10"
AWAY = "198.51.100.7"


def _pair(client, label):
    r = client.post("/api/desktop/pair", json={"label": label})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _beat(client, token, label, ip):
    r = client.post("/api/desktop/register",
                    json={"secret": token, "label": label, "version": "0.8.0",
                          "platform": "darwin"},
                    headers={"X-Real-IP": ip})
    assert r.status_code == 200, r.text


def _status(client, ip):
    r = client.get("/api/desktop/status", headers={"X-Real-IP": ip})
    assert r.status_code == 200, r.text
    return {d["label"]: d for d in r.json()["devices"]}


def test_only_the_mac_on_the_callers_network_is_same_network(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client, "Mini"), "Mini", HOME)
    _beat(client, _pair(client, "Air"), "Air", AWAY)
    at_home = _status(client, HOME)
    assert at_home["Mini"]["same_network"] is True
    assert at_home["Air"]["same_network"] is False
    away = _status(client, AWAY)
    assert away["Mini"]["same_network"] is False
    assert away["Air"]["same_network"] is True


def test_the_network_tag_never_leaves_the_server(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client, "Mini"), "Mini", HOME)
    raw = client.get("/api/desktop/status", headers={"X-Real-IP": HOME}).text
    assert HOME not in raw
    assert '"net"' not in raw


def test_a_caller_with_no_ip_matches_nothing(client, app, env):
    _login(client, app, ALEX, role="super_admin")
    _beat(client, _pair(client, "Mini"), "Mini", HOME)
    from neo.core import devices as dv
    assert dv.net_tag("") is None and dv.net_tag("unknown") is None
