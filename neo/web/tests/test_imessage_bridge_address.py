"""The Mac's message bridge sends its token and every text to the address it
was given: never unencrypted to another computer."""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[3] / "mac" / "imessage_bridge.py"


@pytest.fixture()
def bridge(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BRIDGE_TOKEN", "t")
    # Only the settings are read here; the library is on the Mac, not in this setup.
    monkeypatch.setitem(sys.modules, "aiohttp",
                        types.SimpleNamespace(ClientWebSocketResponse=object, WSMsgType=object))
    spec = importlib.util.spec_from_file_location("imessage_bridge_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def _config(bridge, monkeypatch, ws, http):
    monkeypatch.setenv("NEO_VPS_WS_URL", ws)
    monkeypatch.setenv("NEO_VPS_HTTP_URL", http)
    return bridge.Config.from_env()


@pytest.mark.parametrize("ws,http", [
    ("ws://neo.example.com/o", "https://neo.example.com/i"),
    ("wss://neo.example.com/o", "http://neo.example.com/i"),
    ("ws://localhost.example.com/o", "https://neo.example.com/i"),
    ("ws://localhost@neo.example.com/o", "https://neo.example.com/i"),
    ("neo.example.com/o", "https://neo.example.com/i"),
])
def test_an_unencrypted_address_is_refused(bridge, monkeypatch, ws, http):
    with pytest.raises(SystemExit, match="must start with"):
        _config(bridge, monkeypatch, ws, http)


@pytest.mark.parametrize("ws,http", [
    ("wss://neo.example.com/o", "https://neo.example.com/i"),
    ("WSS://neo.example.com/o", "HTTPS://neo.example.com/i"),
    ("ws://127.0.0.1:8443/o", "http://localhost:8443/i"),
])
def test_an_encrypted_or_same_computer_address_works(bridge, monkeypatch, ws, http):
    assert _config(bridge, monkeypatch, ws, http).ws_url == ws


def test_a_redirect_does_not_carry_the_text_to_another_address(bridge, monkeypatch):
    import asyncio
    asked = {}

    class Session:
        def post(self, url, **kw):
            asked.update(kw)
            return self

        async def __aenter__(self):
            return types.SimpleNamespace(status=307, text=self.text)

        async def __aexit__(self, *a):
            return False

        async def text(self):
            return ""

    aiohttp = sys.modules["aiohttp"]
    monkeypatch.setattr(aiohttp, "ClientTimeout", lambda **kw: None, raising=False)
    monkeypatch.setattr(aiohttp, "ClientError", OSError, raising=False)
    cfg = _config(bridge, monkeypatch, "wss://neo.example.com/o", "https://neo.example.com/i")
    msg = dict(guid="g", handle="+1", service="SMS", text="hi", ts="0")
    assert asyncio.run(bridge.post_inbound(Session(), cfg, msg)) is False
    assert asked["allow_redirects"] is False
