"""A device's CDP bearer is looked up only on THAT
device, and /api/desktop/register refuses an internal cdp_url unless it is
the device's own relay listener."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.tests.test_device_identity import (  # noqa: E402,F401
    ALEX, HARP, _login, app, client, env,
)

VICTIM_URL = "https://victim-relay.example/cdp"
TOKEN = "tok_" + "V" * 39


def _pair(client):
    r = client.post("/api/desktop/pair", json={"label": "box"})
    assert r.status_code == 200, r.text
    return r.json()


def _beat(client, tok, **extra):
    return client.post("/api/desktop/register",
                       json={"secret": tok["token"], "label": "box", **extra})


def test_bearer_never_travels_to_another_devices_entry(client, app, env):
    from neo.core import devices as dv
    _login(client, app, ALEX, role="super_admin")
    victim = _pair(client)
    assert _beat(client, victim, cdp_url=VICTIM_URL, cdp_token=TOKEN).status_code == 200
    _login(client, app, HARP, role="member")
    attacker = _pair(client)
    # token-less device advertising the victim's URL
    assert _beat(client, attacker, cdp_url=VICTIM_URL).status_code == 200
    assert dv.cdp_headers(VICTIM_URL, attacker["device_id"]) == {}
    assert dv.cdp_headers(VICTIM_URL, victim["device_id"]) == {
        "Authorization": "Bearer " + TOKEN}
    # an unknown device id gets nothing either
    assert dv.cdp_headers(VICTIM_URL, "no-such-device") == {}


def test_register_refuses_internal_cdp_urls(client, app, env):
    _login(client, app, HARP, role="member")
    tok = _pair(client)
    for bad in ("http://127.0.0.1:9222", "http://localhost:9222",
                "http://10.0.0.5:9222", "http://169.254.169.254/",
                "http://[::1]:9222", "http://192.168.1.4:9222",
                "http://printer.local:80"):
        r = _beat(client, tok, cdp_url=bad)
        assert r.status_code == 400, (bad, r.text)
        assert r.json()["error"] == "cdp_url_not_public"
    assert _beat(client, tok, cdp_url="https://x.trycloudflare.example").status_code == 200


def test_register_allows_the_devices_own_relay_url(client, app, env, monkeypatch):
    from neo.web import cdp_relay
    _login(client, app, HARP, role="member")
    tok = _pair(client)
    own = "http://127.0.0.1:41999"
    monkeypatch.setattr(cdp_relay, "url_for",
                        lambda did: own if did == tok["device_id"] else None)
    assert _beat(client, tok, cdp_url=own).status_code == 200
    # someone ELSE's relay port is still internal
    assert _beat(client, tok, cdp_url="http://127.0.0.1:42000").status_code == 400
