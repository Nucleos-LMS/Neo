"""The first-load step of the preview fixtures must not hide a hung page."""
from __future__ import annotations

import http.server
import threading

import pytest

pytest.importorskip("playwright.sync_api")

from ._preview_warm import warm  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _browser():
    """``warm`` does nothing without a browser, so there is nothing to test then."""
    from playwright.sync_api import Error, sync_playwright
    with sync_playwright() as p:
        try:
            p.chromium.launch().close()
        except Error as e:
            if "Executable doesn't exist" not in str(e):
                raise   # a browser that is there but broken is a failure
            pytest.skip("no Playwright Chromium installed")


@pytest.fixture
def base():
    release = threading.Event()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/stuck.js":
                release.wait(60)
            body = b"" if self.path.endswith(".js") else (
                b"<script src='/stuck.js'></script>" if self.path == "/hangs" else b"<p>ok</p>")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript" if self.path.endswith(".js") else "text/html")
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    release.set()
    srv.shutdown()


def test_a_page_with_a_request_that_never_finishes_fails_and_is_named(base):
    with pytest.raises(AssertionError, match=r"did not load in 5 s; unfinished: .*stuck\.js"):
        warm(base + "/hangs", limit_s=5)


def test_a_page_that_loads_passes(base):
    warm(base + "/fine")
