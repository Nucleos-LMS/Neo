"""Neo refuses to hand its pages out early (prefetch, prerender), and a stored
copy cannot answer such a fetch."""
from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

from neo.web.early_load_guard import EarlyLoadGuardMiddleware

ROOT = Path(__file__).resolve().parents[3]
EARLY = [("Sec-Purpose", "prefetch"), ("Sec-Purpose", "prefetch;prerender"),
         ("Sec-Purpose", "prefetch;anonymous-client-ip"), ("Purpose", "prefetch"),
         ("Purpose", "Prerender"), ("X-Moz", "prefetch"), ("X-Purpose", "prefetch")]


def ask(method="GET", host="neo.corp-a.example", kind="http", **headers):
    async def inner(scope, receive, send):
        inner.called = True
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"vary", b"Cookie")]})
        await send({"type": "http.response.body", "body": b"page"})
    inner.called, sent = False, []

    async def send(m):
        sent.append(m)
    raw = [(b"host", host.encode())] + [
        (k.replace("_", "-").lower().encode(), v.encode()) for k, v in headers.items()]
    asyncio.run(EarlyLoadGuardMiddleware(inner)(
        {"type": kind, "method": method, "headers": raw}, None, send))
    return inner.called, sent[0].get("status"), [
        (k.decode().lower(), v.decode()) for k, v in sent[0]["headers"]]


@pytest.mark.parametrize("name,value", EARLY)
def test_an_early_fetch_is_refused_and_not_stored(name, value):
    called, status, head = ask(**{name: value})
    assert not called and status == 503
    assert ("cache-control", "no-store") in head and ("vary", "Sec-Purpose") in head


def test_an_ordinary_visit_is_served_and_kept_apart_from_an_early_one():
    called, status, head = ask()
    assert called and status == 200
    assert ("vary", "Cookie") in head and ("vary", "Sec-Purpose") in head


@pytest.mark.parametrize("kw", [{"method": "POST"}, {"kind": "websocket"}])
def test_everything_else_passes(kw):
    assert ask(Sec_Purpose="prefetch", **kw)[0]


def test_an_apps_own_host_is_left_alone(monkeypatch):
    from neo.web.routes import app_ui
    monkeypatch.setattr(app_ui, "slug_from_host",
                        lambda h: "shop" if h == "shop.apps.neo.corp-a.example" else None)
    called, _, head = ask(host="shop.apps.neo.corp-a.example:443", Sec_Purpose="prefetch")
    assert called and ("vary", "Sec-Purpose") not in head


def test_it_is_the_apps_own_middleware():
    src = (ROOT / "neo/web/app.py").read_text()
    assert src.index("app.add_middleware(RequestTimingMiddleware") \
        < src.index("app.add_middleware(EarlyLoadGuardMiddleware)")


@pytest.mark.skipif(not shutil.which("node"), reason="node is missing")
def test_the_service_worker_answers_no_early_fetch():
    js = r"""
const on = {}, vm = require('vm');
const self = { addEventListener: (k, f) => { on[k] = f; }, location: { origin: 'https://neo.example' } };
const never = () => new Promise(() => {});
vm.runInNewContext(require('fs').readFileSync(0, 'utf8'), { self, URL, console,
  caches: { match: never, open: never }, fetch: never, clients: {} });
console.log(JSON.stringify(['', 'prefetch', 'prefetch;prerender'].map((purpose) => {
  let answered = false;
  const h = { accept: 'text/html', 'sec-purpose': purpose };
  on.fetch({ request: { method: 'GET', url: 'https://neo.example/app', mode: 'navigate',
    headers: { get: (k) => h[k.toLowerCase()] || null } },
    respondWith: () => { answered = true; }, waitUntil: () => {} });
  return answered;
})));
"""
    out = subprocess.run(["node", "-e", js], input=(ROOT / "neo/web/static/sw.js").read_text(),
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [True, False, False]


NGINX = shutil.which("nginx") or ("/usr/sbin/nginx" if os.path.exists("/usr/sbin/nginx") else None)


@pytest.mark.skipif(not NGINX, reason="nginx is missing")
@pytest.mark.parametrize("rel", ["deploy/nginx/primary.conf.tmpl", "neo/install/nginx-neo.conf",
                                 "neo/install/nginx-neo-public.conf.tmpl",
                                 "deploy/nginx/legacy.conf.tmpl"])
def test_nginx_does_the_same_for_the_pages_it_serves_itself(rel, tmp_path):
    text = (ROOT / rel).read_text()
    # Every place that hands out files of the web app, and the way there.
    place = "".join(m[0] for m in re.finditer(
        r"^    location [^\n]*/app\b[^\n]*\{(?: [^\n]*\}\n|\n.*?^    \}\n)", text, re.M | re.S))
    old_address = "legacy" in rel               # its pages are somewhere else by now
    web = tmp_path / "app"
    web.mkdir()
    (web / "index.html").write_text("page")
    (web / "version.json").write_text("page")
    (web / "assets").mkdir()
    (web / "assets" / "main-1a2b.js").write_text("page")
    place = place.replace("{{SPA_ROOT}}", str(tmp_path)).replace("{{WEB_ROOT}}", str(web)) \
        .replace("{{FRAME_SRC}}", "").replace("{{BASE}}", "https://neo.example") \
        .replace("$neo_page_method", "$request_method")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    t = tmp_path
    (t / "nginx.conf").write_text(
        f"daemon off; master_process off; pid {t}/pid; error_log {t}/err.log; events {{}}\n"
        f"http {{ access_log off; client_body_temp_path {t}; proxy_temp_path {t};"
        f" fastcgi_temp_path {t}; uwsgi_temp_path {t}; scgi_temp_path {t};\n"
        f"server {{ listen 127.0.0.1:{port};\n{place}}} }}\n")

    def get(path, **headers):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        c.request("GET", path, headers={k.replace("_", "-"): v for k, v in headers.items()})
        r = c.getresponse()
        return r.status, r.read(), r.getheader("Vary") or ""

    run = subprocess.Popen([NGINX, "-p", str(t), "-e", f"{t}/err.log", "-c", str(t / "nginx.conf")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                get("/app/")
                break
            except OSError:
                assert run.poll() is None, (t / "err.log").read_text()
                time.sleep(.05)
        pages = ("/app/", "/app/index.html", "/app/tasks/12")
        for path in ("/app", *(pages if old_address else ())):
            for name, value in (("Accept", "*/*"), *EARLY):     # sent on, with nothing in hand
                status, body, _ = get(path, **{name: value})
                assert status == 301 and body != b"page", (path, name, value)
        for path in (*(() if old_address else pages), "/app/version.json", "/app/assets/main-1a2b.js"):
            status, body, vary = get(path)
            assert (status, body) == (200, b"page") and "Sec-Purpose" in vary, path
            for name, value in EARLY:
                status, body, _ = get(path, **{name: value})
                assert status == 503 and b"page" not in body, (path, name, value)
    finally:
        run.terminate()
        run.wait(10)
