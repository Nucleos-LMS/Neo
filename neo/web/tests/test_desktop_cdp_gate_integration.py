"""REAL Chromium behind the sealed bridge: pipe in, token-gated loopback out.

Drives the actual desktop/bridge.js ``_spawnChrome`` (the code the desktop app
runs) against Playwright's bundled Chromium, headless on this Linux box. A
tiny wrapper adds ``--headless=new`` and execs the real binary, so fds 3/4
(the CDP pipe) pass straight through.

Proves, against a live browser:
  * two concurrent Playwright clients, each sending the bearer header, both
    open a page and navigate it to a data: URL;
  * a client WITHOUT the header is refused (HTTP 401, connect fails);
  * ``ss -ltnp`` shows no listening TCP socket owned by any Chromium
    process: the only listener is the gate, owned by node;
  * two gate instances (two bridges) cannot reach each other's browser with
    their own token.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
BRIDGE_JS = REPO / "desktop" / "bridge.js"

pw_mod = pytest.importorskip("playwright.async_api")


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
    CHROMIUM is None or not sys.platform.startswith("linux") or shutil.which("ss") is None,
    reason="needs node, Playwright's bundled Chromium, Linux and ss",
)

# Host: the real Bridge class, its real _spawnChrome. Prints the gate's port
# and token (to this test only) and Chrome's pid, then idles until stdin ends.
HOST_JS = r"""
const { Bridge } = require(process.env.BRIDGE_JS);
const b = new Bridge();
b.running = true;
b._scheduleRestart = () => {};
b.on('log', (l) => process.stderr.write('[bridge] ' + l + '\n'));
b._spawnChrome({ chromePath: process.env.CHROME_WRAPPER }).then(() => {
  process.stdout.write(JSON.stringify({ port: b.gatePort, token: b._gateToken,
    chromePid: b.chromeProc.pid, nodePid: process.pid }) + '\n');
}).catch((e) => { process.stdout.write(JSON.stringify({ error: String(e) }) + '\n'); });
process.stdin.on('end', () => { b.running = false; b._killProcs(); setTimeout(() => process.exit(0), 300); });
process.stdin.resume();
"""


class Host:
    def __init__(self, tmp: Path, name: str):
        self.home = tmp / name
        self.home.mkdir()
        wrapper = tmp / f"chrome-{name}.sh"
        wrapper.write_text(
            "#!/bin/sh\nexec \"$REAL_CHROME\" --headless=new --no-sandbox "
            "--disable-gpu --disable-dev-shm-usage \"$@\"\n")
        wrapper.chmod(0o755)
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "BRIDGE_JS": str(BRIDGE_JS), "CHROME_WRAPPER": str(wrapper),
               "REAL_CHROME": CHROMIUM}
        self.proc = subprocess.Popen(["node", "-e", HOST_JS], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
        line = self.proc.stdout.readline()
        info = json.loads(line or "{}")
        if not info.get("port"):
            err = self.proc.stderr.read() if self.proc.poll() is not None else ""
            self.close()
            raise AssertionError(f"bridge host failed: {info} {err[-2000:]}")
        self.port = info["port"]
        self.token = info["token"]
        self.chrome_pid = info["chromePid"]
        self.node_pid = info["nodePid"]
        self.base = f"http://127.0.0.1:{self.port}"

    def hdr(self, token: str | None = None) -> dict[str, str]:
        return {"Authorization": "Bearer " + (token or self.token)}

    def close(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            self.proc.kill()


@pytest.fixture
def two_hosts(tmp_path):
    a = Host(tmp_path, "a")
    try:
        b = Host(tmp_path, "b")
    except Exception:
        a.close()
        raise
    try:
        yield a, b
    finally:
        a.close()
        b.close()


def _status(url: str, headers: dict[str, str] | None = None) -> int:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}),
                                    timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def _descendants(pid: int) -> set[int]:
    out = {pid}
    frontier = [pid]
    while frontier:
        p = frontier.pop()
        try:
            kids = Path(f"/proc/{p}/task/{p}/children").read_text().split()
        except OSError:
            kids = []
        for k in kids:
            if int(k) not in out:
                out.add(int(k))
                frontier.append(int(k))
    return out


def test_sealed_bridge_against_real_chromium(two_hosts):
    a, b = two_hosts

    # -- HTTP: no header / wrong token refused, right token served ----------
    assert _status(a.base + "/json/version") == 401
    assert _status(a.base + "/json/version", b.hdr()) == 401       # B's token on A
    assert _status(b.base + "/json/version", a.hdr()) == 401       # A's token on B
    assert _status(a.base + "/json/version", a.hdr()) == 200
    with urllib.request.urlopen(urllib.request.Request(
            a.base + "/json/version", headers=a.hdr()), timeout=10) as r:
        ver = json.load(r)
    assert "Chrome" in ver["Browser"] or "Chromium" in ver["Browser"] or ver["Browser"]
    ws_a = ver["webSocketDebuggerUrl"]
    assert ws_a.startswith(f"ws://127.0.0.1:{a.port}/devtools/browser/")

    # -- no TCP port on any Chromium process ---------------------------------
    chrome_pids = _descendants(a.chrome_pid) | _descendants(b.chrome_pid)
    ss = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True, timeout=10).stdout
    chrome_listeners = [ln for ln in ss.splitlines()
                        if any(f"pid={p}," in ln for p in chrome_pids)]
    gate_lines = [ln for ln in ss.splitlines() if f"pid={a.node_pid}," in ln]
    assert chrome_listeners == [], "Chromium is listening on TCP:\n" + "\n".join(chrome_listeners)
    assert any(f"127.0.0.1:{a.port}" in ln for ln in gate_lines), ss
    # And Chromium's own argv carries the pipe flag and no port flag.
    argv = Path(f"/proc/{a.chrome_pid}/cmdline").read_bytes().split(b"\0")
    assert b"--remote-debugging-pipe" in argv
    assert not [x for x in argv if x.startswith(b"--remote-debugging-port")]

    async def scenario():
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            async def drive(n: int):
                br = await p.chromium.connect_over_cdp(ws_a, headers=a.hdr(), timeout=20000)
                ctx = br.contexts[0] if br.contexts else await br.new_context()
                page = await ctx.new_page()
                await page.goto(f"data:text/html,<title>client{n}</title><p id=x>{n}</p>")
                title = await page.title()
                text = await page.inner_text("#x")
                return br, page, title, text

            (br1, pg1, t1, x1), (br2, pg2, t2, x2) = await asyncio.gather(drive(1), drive(2))
            # Both live at once, each on its own session.
            assert (t1, x1, t2, x2) == ("client1", "1", "client2", "2")
            assert await pg1.evaluate("1+1") == 2 and await pg2.evaluate("2+2") == 4

            # No header -> refused.
            refused_plain = None
            try:
                bad = await p.chromium.connect_over_cdp(ws_a, timeout=8000)
                await bad.close()
            except Exception as e:  # noqa: BLE001
                refused_plain = str(e)
            # B's token against A's browser -> refused.
            refused_cross = None
            try:
                bad = await p.chromium.connect_over_cdp(ws_a, headers=b.hdr(), timeout=8000)
                await bad.close()
            except Exception as e:  # noqa: BLE001
                refused_cross = str(e)
            # The http:// form resolves through /json/version: also refused.
            refused_http = None
            try:
                bad = await p.chromium.connect_over_cdp(a.base, timeout=8000)
                await bad.close()
            except Exception as e:  # noqa: BLE001
                refused_http = str(e)

            await pg1.close()
            await pg2.close()
            # Disconnecting one client must not take the other down.
            await br1.close()
            still = await br2.contexts[0].new_page()
            await still.goto("data:text/html,<title>after</title>")
            after = await still.title()
            await br2.close()
            return refused_plain, refused_cross, refused_http, after

    refused_plain, refused_cross, refused_http, after = asyncio.run(scenario())
    assert refused_plain and re.search(r"401|Unauthorized|unexpected server response", refused_plain, re.I), refused_plain
    assert refused_cross and re.search(r"401|Unauthorized|unexpected server response", refused_cross, re.I), refused_cross
    assert refused_http, "connect over http:// without a token succeeded"
    assert after == "after"

    # The bridge is still up for its next caller.
    assert _status(a.base + "/json/list", a.hdr()) == 200
    time.sleep(0.1)


def test_a_script_reaches_the_browser_only_past_the_policy(tmp_path, monkeypatch):
    """An app script's own first bytes, written by hand: commands in one piece
    with the websocket request, through the relay a run gets, the desktop
    app's real gate and a real Chromium with a made-up cookie in it."""
    from urllib.parse import urlsplit

    from neo.core import org_config
    from neo.domain import browser_broker as bb, cdp_filter
    from neo.domain.app_egress_proxy import BridgeRelay
    monkeypatch.setattr(org_config, "readable", lambda db=None: True)
    monkeypatch.setenv("NEO_BROWSER_BROKER_DIR", str(tmp_path / "broker"))

    def talk(url, msgs, headers=""):
        """Send ``msgs`` along with the request; their answers by id."""
        u = urlsplit(url)
        with socket.create_connection((u.hostname, u.port), timeout=20) as s:
            s.sendall((f"GET {u.path} HTTP/1.1\r\nHost: 127.0.0.1\r\n{headers}Upgrade: websocket\r\n"
                       "Connection: Upgrade\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                       "Sec-WebSocket-Version: 13\r\n\r\n").encode() + b"".join(
                cdp_filter.encode(json.dumps(m).encode(), masked=True) for m in msgs))
            r, got = cdp_filter._Reader(s), {}
            while b"\r\n\r\n" not in r.buf:
                assert r.fill(), r.buf
            assert b" 101 " in r.buf.partition(b"\r\n")[0]
            r.buf = r.buf.partition(b"\r\n\r\n")[2]
            while len(got) < len(msgs):
                got.update((m["id"], m) for m in (json.loads(p) for _f, _o, p, _r in r.frames()) if "id" in m)
                assert len(got) == len(msgs) or r.fill(), got
            return got

    host = Host(tmp_path, "a")
    try:
        with urllib.request.urlopen(urllib.request.Request(
                host.base + "/json/version", headers=host.hdr()), timeout=10) as r:
            ws = json.load(r)["webSocketDebuggerUrl"]
        ours = f"Authorization: Bearer {host.token}\r\n"
        cookie = {"name": "made_up", "value": "secret-1", "domain": "neo.corp-a.example", "path": "/"}
        read = {"id": 2, "method": "Storage.getCookies"}
        assert "error" not in talk(ws, [{"id": 1, "method": "Storage.setCookies",
                                         "params": {"cookies": [cookie]}}], ours)[1]
        assert "secret-1" in json.dumps(talk(ws, [read], ours))        # it is there to be read
        lease = bb.acquire(task=7, requester="ann@corp-a.example", surface="device",
                           slug="shop", device_id="mac-1")
        with BridgeRelay(ws, headers=host.hdr(),
                         policy_factory=lambda: bb.CdpPolicy(lease["id"], "mac-1")) as relay:
            got = talk(relay.url, [read, {"id": 3, "method": "Browser.getVersion"}])
        assert "secret-1" not in json.dumps(got) and "Storage.getCookies" in got[2]["error"]["message"]
        assert got[3]["result"]["product"]                             # and what is allowed works
    finally:
        host.close()
