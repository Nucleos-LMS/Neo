"""REAL end to end: Playwright -> Neo's relay listener -> reverse WS -> the
desktop app's real Bridge -> its CDP gate -> headless Chromium.

No tunnel, no third party. The server half (neo.web.cdp_relay.serve) runs
under uvicorn on an ephemeral loopback port; the app half is the real
desktop/bridge.js Bridge (real _spawnChrome, real _ensureRelay, real
cdp_relay.js RelayClient) in node. The test then does exactly what Neo's
callers do with a device's cdp_url: resolve the WS endpoint with
social_browser._bridge_ws_endpoint and connect_over_cdp, sending the gate's
bearer token.

Proves:
  * the relay comes up and advertises http://127.0.0.1:<port> for the device;
  * Playwright connects through it and loads a page (title read back);
  * the gate's bearer check still applies through the relay (401 without);
  * a bad device secret is refused (no relay registered);
  * when the app goes away the relay is torn down and on_down fires.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
BRIDGE_JS = REPO / "desktop" / "bridge.js"

pytest.importorskip("playwright.async_api")
uvicorn = pytest.importorskip("uvicorn")
starlette_apps = pytest.importorskip("starlette.applications")
starlette_routing = pytest.importorskip("starlette.routing")

from neo.web import cdp_relay  # noqa: E402


def _chromium_path() -> str | None:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            path = p.chromium.executable_path
        return path if path and os.path.exists(path) else None
    except Exception:  # noqa: BLE001
        return None


CHROMIUM = _chromium_path() if shutil.which("node") else None

pytestmark = pytest.mark.skipif(
    CHROMIUM is None or not sys.platform.startswith("linux"),
    reason="needs node, Playwright's bundled Chromium and Linux",
)

GOOD_SECRET = "dev-secret-e2e-relay"
DEVICE_ID = "dev-e2e-1"

HOST_JS = r"""
const { Bridge } = require(process.env.BRIDGE_JS);
const b = new Bridge();
b.running = true;
b._scheduleRestart = () => {};
b._heartbeatOnce = async () => {};   // the beat is tested separately
b.on('log', (l) => process.stderr.write('[bridge] ' + l + '\n'));
const cfg = { secret: process.env.DEV_SECRET, serverBase: process.env.SERVER_BASE };
b._spawnChrome({ chromePath: process.env.CHROME_WRAPPER }).then(async () => {
  await b._ensureRelay(cfg);
  process.stdout.write(JSON.stringify({ token: b._gateToken, relayUp: b._relayAlive(),
    relayError: b.relayError || null }) + '\n');
}).catch((e) => { process.stdout.write(JSON.stringify({ error: String(e) }) + '\n'); });
process.stdin.on('end', () => { b.running = false; b._killProcs(); setTimeout(() => process.exit(0), 300); });
process.stdin.resume();
"""


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class RelayServer:
    """neo.web.cdp_relay.serve under uvicorn, with the device auth stubbed to
    one paired device (the heartbeat's own _auth_device contract)."""

    def __init__(self):
        self.downs: list[tuple[str, str]] = []

        def auth(secret: str):
            if secret == GOOD_SECRET:
                return {"device_id": DEVICE_ID, "owner": "owner@example.com",
                        "label": "e2e", "via": "device"}
            return None

        async def endpoint(ws):
            await cdp_relay.serve(ws, auth, on_down=lambda ident, url:
                                  self.downs.append((ident["device_id"], url)))

        app = starlette_apps.Starlette(routes=[
            starlette_routing.WebSocketRoute(cdp_relay_path(), endpoint)])
        self.port = _free_port()
        self.server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)
        assert self.server.started, "uvicorn did not start"
        self.base = f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)


def cdp_relay_path() -> str:
    return "/ws/desktop/cdp-relay"


class AppHost:
    def __init__(self, tmp: Path, server_base: str, secret: str):
        home = tmp / "home"
        home.mkdir(exist_ok=True)
        wrapper = tmp / "chrome.sh"
        wrapper.write_text(
            "#!/bin/sh\nexec \"$REAL_CHROME\" --headless=new --no-sandbox "
            "--disable-gpu --disable-dev-shm-usage \"$@\"\n")
        wrapper.chmod(0o755)
        env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "BRIDGE_JS": str(BRIDGE_JS), "CHROME_WRAPPER": str(wrapper),
               "REAL_CHROME": CHROMIUM, "DEV_SECRET": secret,
               "SERVER_BASE": server_base}
        self.proc = subprocess.Popen(["node", "-e", HOST_JS], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
        line = self.proc.stdout.readline()
        self.info = json.loads(line or "{}")
        if self.info.get("error"):
            self.close()
            raise AssertionError(f"bridge host failed: {self.info}")
        self.token = self.info["token"]

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            self.proc.kill()


def _status(url: str, headers=None) -> int:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}),
                                    timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def _wait_url(timeout=10.0) -> str | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        u = cdp_relay.url_for(DEVICE_ID)
        if u:
            return u
        time.sleep(0.05)
    return None


@pytest.fixture
def relay_server():
    s = RelayServer()
    try:
        yield s
    finally:
        s.stop()


def test_playwright_loads_a_page_through_the_relay(relay_server, tmp_path):
    from neo.domain.social_browser import _bridge_ws_endpoint
    from playwright.async_api import async_playwright

    host = AppHost(tmp_path, relay_server.base, GOOD_SECRET)
    try:
        assert host.info["relayUp"] is True, host.info
        url = _wait_url()
        assert url and url.startswith("http://127.0.0.1:"), url

        hdr = {"Authorization": "Bearer " + host.token}
        # The gate's bearer check still applies end to end.
        assert _status(url + "/json/version") == 401
        assert _status(url + "/json/version", {"Authorization": "Bearer wrong"}) == 401
        assert _status(url + "/json/version", hdr) == 200

        ws = _bridge_ws_endpoint(url, hdr)
        assert ws and ws.startswith(url.replace("http://", "ws://") + "/devtools/browser/"), ws

        async def drive():
            async with async_playwright() as p:
                browser = await p.chromium.connect_over_cdp(ws, headers=hdr, timeout=20000)
                try:
                    ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                    page = await ctx.new_page()
                    await page.goto("data:text/html,<title>relay-ok</title><h1 id=h>through the relay</h1>")
                    title = await page.title()
                    text = await page.inner_text("#h")
                    # A second page while the first is open: concurrent streams.
                    page2 = await ctx.new_page()
                    await page2.goto("data:text/html,<title>relay-two</title>")
                    title2 = await page2.title()
                    await page.close()
                    await page2.close()
                    return title, text, title2
                finally:
                    await browser.close()

        title, text, title2 = asyncio.run(drive())
        assert (title, text, title2) == ("relay-ok", "through the relay", "relay-two")

        # Without the bearer, Playwright cannot connect through the relay.
        async def no_auth():
            async with async_playwright() as p:
                await p.chromium.connect_over_cdp(ws, timeout=8000)

        with pytest.raises(Exception):
            asyncio.run(no_auth())
    finally:
        host.close()

    # App gone -> relay torn down, endpoint no longer advertised, on_down fired.
    deadline = time.time() + 10
    while cdp_relay.url_for(DEVICE_ID) and time.time() < deadline:
        time.sleep(0.05)
    assert cdp_relay.url_for(DEVICE_ID) is None
    deadline = time.time() + 5
    while not relay_server.downs and time.time() < deadline:
        time.sleep(0.05)
    assert relay_server.downs and relay_server.downs[0][0] == DEVICE_ID


def test_bad_device_secret_gets_no_relay(relay_server, tmp_path):
    host = AppHost(tmp_path, relay_server.base, "not-the-secret")
    try:
        assert host.info["relayUp"] is False
        assert host.info["relayError"]
        assert cdp_relay.url_for(DEVICE_ID) is None
    finally:
        host.close()
