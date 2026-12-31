"""The right-pane browser streams REAL frames (Avery).

End to end through the real app: create_app() -> SessionMiddleware with a
signed fixture session -> /ws/browser-session/web?runtime=server -> a real
headless Chromium on this box -> Page.startScreencast -> pump_frames -> the
socket. The page is animated (requestAnimationFrame), so a healthy pipeline
sends a steady stream; the test counts frames the viewer would actually
paint (``t == "frame"``, not the cached preview) and asserts

  * ``ready`` arrives,
  * the first live frame lands < 3s after ``ready``,
  * >= 5 live frames land within 10s of ``ready``, and they are JPEGs that
    actually change (a frozen pane repeating one image is a failure too).

It lives under neo/web/tests/, so the promotion gate's "web" suite runs it
before every release. It SKIPS, loudly, only when Chromium is genuinely not
installed; with NEO_REQUIRE_CHROMIUM=1 (set in CI) that skip is a failure.
"""
from __future__ import annotations

import base64
import http.server
import json
import os
import queue
import threading
import time
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

SECRET = "test-secret-stream-viewer-not-real"
EMAIL = "viewer-test@example.com"

READY_TIMEOUT = 30.0  # browser launch on a loaded CI box
FIRST_FRAME_SECS = 3.0
WINDOW_SECS = 10.0
MIN_FRAMES = 5

ANIMATED = b"""<!doctype html><title>stream test</title>
<body style="margin:0;background:#123">
<canvas id=c width=800 height=500></canvas>
<script>
var c=document.getElementById('c').getContext('2d'),n=0;
function f(){n++;c.fillStyle='hsl('+(n*7%360)+',70%,50%)';c.fillRect(0,0,800,500);
c.fillStyle='#fff';c.font='96px sans-serif';c.fillText(n,40,260);
requestAnimationFrame(f)}f();
</script></body>"""


def _chromium_or_skip() -> None:
    """Skip only when Chromium is genuinely absent. Any OTHER launch failure
    is a real regression and must fail the gate, not hide in a skip."""
    required = os.environ.get("NEO_REQUIRE_CHROMIUM") == "1"
    # Resolve Chromium exactly where the app will: importing browser_session
    # applies its PLAYWRIGHT_BROWSERS_PATH default (the service user's cache).
    import neo.web.routes.browser_session  # noqa: F401
    why = None
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        why = f"playwright is not installed ({e})"
    else:
        try:
            with sync_playwright() as p:
                exe = p.chromium.executable_path
                if not exe or not os.path.exists(exe):
                    why = (f"Chromium is not installed at {exe!r} "
                           "(run: python -m playwright install chromium)")
        except Exception as e:  # noqa: BLE001
            why = f"playwright could not locate Chromium: {e}"
    if why:
        msg = ("STREAM VIEWER TEST NOT RUN -- " + why +
               ". The pane frame pipeline is UNTESTED on this box.")
        if required:
            pytest.fail(msg + " (NEO_REQUIRE_CHROMIUM=1)")
        pytest.skip(msg)


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(ANIMATED)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/anim"
    srv.shutdown()


@pytest.fixture
def client(monkeypatch, tmp_path):
    _chromium_or_skip()
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", EMAIL)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", SECRET)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g")
    monkeypatch.setenv("NEO_STREAM_CANARY_SECS", "0")
    monkeypatch.delenv("ECHO_DESKTOP_SECRET", raising=False)
    from neo.web.routes import browser_session as bs
    monkeypatch.setattr(bs, "_DEVICES_FILE", tmp_path / "desktop_devices.json")
    # The test page is served from loopback; allow exactly that host.
    real = bs._host_is_internal
    monkeypatch.setattr(bs, "_host_is_internal",
                        lambda h: False if h == "127.0.0.1" else real(h))
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES, bs._PANE_WHEEL):
        d.clear()
    import neo.web.app as m
    app = m.create_app()
    with TestClient(app, base_url="https://testserver") as c:
        yield c
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES, bs._PANE_WHEEL):
        d.clear()


def _cookie() -> str:
    from itsdangerous import TimestampSigner
    sess = {"user": {"email": EMAIL, "name": "Viewer Test"}}
    data = base64.b64encode(json.dumps(sess).encode())
    return TimestampSigner(SECRET).sign(data).decode()


def test_server_pane_streams_real_frames(client, site):
    url = f"/ws/browser-session/web?runtime=server&url={quote(site, safe='')}"
    inbox: queue.Queue = queue.Queue()
    with client.websocket_connect(
            url, headers={"cookie": f"vulcan_session={_cookie()}"}) as ws:
        stop = threading.Event()

        def pump():
            while not stop.is_set():
                try:
                    inbox.put((time.monotonic(), json.loads(ws.receive_text())))
                except Exception as e:  # noqa: BLE001 — socket closed
                    inbox.put((time.monotonic(), {"t": "_closed", "err": repr(e)}))
                    return
        threading.Thread(target=pump, daemon=True).start()

        seen_types: list[str] = []
        ready_at = None
        deadline = time.monotonic() + READY_TIMEOUT
        while ready_at is None:
            try:
                at, msg = inbox.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                pytest.fail(f"no 'ready' within {READY_TIMEOUT}s; saw {seen_types}")
            seen_types.append(msg.get("t"))
            if msg.get("t") in ("error", "busy", "_closed"):
                pytest.fail(f"pane refused before ready: {msg}")
            if msg.get("t") == "ready":
                ready_at = at

        frames: list[tuple[float, str]] = []
        end = ready_at + WINDOW_SECS
        while time.monotonic() < end and len(frames) < MIN_FRAMES * 4:
            try:
                at, msg = inbox.get(timeout=max(0.05, end - time.monotonic()))
            except queue.Empty:
                break
            if msg.get("t") == "frame" and not msg.get("cached") and msg.get("data"):
                if at <= end:
                    frames.append((at, msg["data"]))
            elif msg.get("t") == "_closed":
                break
        stop.set()

    span = (frames[-1][0] - ready_at) if frames else WINDOW_SECS
    print(f"STREAM: {len(frames)} live frames within {span:.2f}s of ready, first "
          f"{(frames[0][0] - ready_at) if frames else float('nan'):.2f}s after ready, "
          f"{len({d for _, d in frames})} distinct")
    assert frames, ("ZERO live frames in %.0fs after 'ready' -- the pane would "
                    "show a frozen/blank view" % WINDOW_SECS)
    first = frames[0][0] - ready_at
    assert first < FIRST_FRAME_SECS, f"first frame took {first:.2f}s (limit {FIRST_FRAME_SECS}s)"
    assert len(frames) >= MIN_FRAMES, (
        f"only {len(frames)} live frames in {WINDOW_SECS:.0f}s (need {MIN_FRAMES})")
    assert all(d.startswith("/9j/") for _, d in frames), "frames are not JPEG"
    assert len({d for _, d in frames}) >= 2, "every frame identical: the pane is frozen"
