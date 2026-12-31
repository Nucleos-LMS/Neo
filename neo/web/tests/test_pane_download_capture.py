"""Pane download capture: a Download click in the pane lands in the TASK.

A billing portal's statements page: Download buttons with no href; the page
fetch()es the PDF, wraps it in a blob: URL and clicks a synthetic
<a download>. The file went to the browser machine's Downloads and nothing
reached the task. ``neo pane download`` (action "download") now saves it into
the task's <workspace>/attachments.

The end-to-end half is a REAL Chromium pane (``_run_session``) behind the real
act route + turn-token auth; only the human's pane socket is faked. The unit
half pins the Fetch handler (every paused request is resolved; a page fetch is
fulfilled, a navigation download is aborted), the file naming (no escape from
attachments/), and the CLI/foreground wiring.
"""
import asyncio
import base64
import http.server
import json
import pathlib
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web import pane_download as pdl  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

PDF = b"%PDF-1.4\n% statement november\n" + bytes(range(256)) * 8 + b"\n%%EOF\n"
PDF2 = b"%PDF-1.4\n% statement october (attachment)\n%%EOF\n"


# ── unit: classification + naming ──────────────────────────────────────────

def test_download_response_classification():
    pdf = {"content-type": "application/pdf"}
    att = {"content-type": "text/plain", "content-disposition": 'attachment; filename="a.txt"'}
    html = {"content-type": "text/html; charset=utf-8"}
    assert pdl.is_download_response("XHR", 200, pdf)
    assert pdl.is_download_response("Document", 200, att)
    assert pdl.is_download_response("Fetch", 200, {"content-type":
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"})
    assert not pdl.is_download_response("Document", 200, html)
    assert not pdl.is_download_response("XHR", 304, pdf)
    assert not pdl.is_download_response("XHR", 404, pdf)
    assert not pdl.is_download_response("Image", 200, pdf)
    assert not pdl.is_download_response("XHR", 200, {"content-disposition": "inline"})


def test_disposition_and_safe_names(tmp_path):
    assert pdl.disposition_filename('attachment; filename="Nov 2026.pdf"') == "Nov 2026.pdf"
    assert pdl.disposition_filename("attachment; filename*=UTF-8''st%C3%A4t.pdf; "
                                    'filename="x.pdf"') == "stät.pdf"
    assert pdl.disposition_filename(None) == ""
    assert pdl.safe_name("../../etc/passwd") == "passwd"
    assert pdl.safe_name("..\\..\\x.pdf") == "x.pdf"
    assert pdl.safe_name(".bashrc") == "bashrc"
    assert pdl.safe_name("", "application/pdf") == "download.pdf"
    assert pdl.safe_name("stmt", "application/pdf") == "stmt.pdf"
    # saving never leaves the directory, never overwrites
    d = tmp_path / "attachments"
    a = pdl.save(d, b"1", name="../../../tmp/evil.pdf", mime="application/pdf")
    b = pdl.save(d, b"2", name="evil.pdf", mime="application/pdf")
    assert a["ok"] and b["ok"]
    assert pathlib.Path(a["path"]).parent == d.resolve()
    assert a["filename"] == "evil.pdf" and b["filename"] == "evil-1.pdf"
    assert (d / "evil.pdf").read_bytes() == b"1"
    c = pdl.save(d, b"3", name="acme.pdf", save_as="march")
    assert c["filename"] == "march.pdf" and c["bytes"] == 1
    assert not list(d.glob(".*.part"))


# ── unit: the Fetch handler resolves EVERY paused request ──────────────────

class _FakeCdp:
    def __init__(self, body=None, fail_body=False):
        self.sent: list[tuple[str, dict]] = []
        self.listeners: dict = {}
        self.body = body
        self.fail_body = fail_body

    def on(self, ev, fn):
        self.listeners.setdefault(ev, []).append(fn)

    def remove_listener(self, ev, fn):
        self.listeners[ev].remove(fn)

    async def send(self, method, params=None):
        self.sent.append((method, params or {}))
        if method == "Fetch.getResponseBody":
            if self.fail_body:
                raise RuntimeError("No resource with given identifier")
            return {"body": base64.b64encode(self.body).decode(), "base64Encoded": True}
        return {}

    def methods(self):
        return [m for m, _ in self.sent]


def _paused(rtype, headers, status=200, url="https://app.example.com/api/statements/77"):
    return {"requestId": "r1", "resourceType": rtype, "responseStatusCode": status,
            "request": {"url": url},
            "responseHeaders": [{"name": k, "value": v} for k, v in headers.items()]}


async def _run_handler(cdp, params, limit=10 ** 7):
    cap = pdl._Capture(limit)
    pdl._fetch_handler(cdp, cap)(params)
    await asyncio.wait(set(cap.tasks), timeout=5)
    return cap


def test_page_fetch_is_captured_and_fulfilled():
    cdp = _FakeCdp(body=PDF)
    cap = asyncio.run(_run_handler(cdp, _paused("Fetch", {
        "Content-Type": "application/pdf", "Content-Encoding": "gzip",
        "Content-Length": "12"})))
    assert cap.found["data"] == PDF and cap.found["source"] == "network"
    assert cap.found["name"] == "77" and not cap.found["named"]
    assert cdp.methods() == ["Fetch.getResponseBody", "Fetch.fulfillRequest"]
    ful = cdp.sent[-1][1]
    assert base64.b64decode(ful["body"]) == PDF and ful["responseCode"] == 200
    names = {h["name"].lower() for h in ful["responseHeaders"]}
    assert "content-encoding" not in names and "content-length" not in names
    assert "content-type" in names


def test_navigation_attachment_is_captured_and_aborted():
    cdp = _FakeCdp(body=PDF2)
    cap = asyncio.run(_run_handler(cdp, _paused("Document", {
        "Content-Type": "application/pdf",
        "Content-Disposition": 'attachment; filename="Oct.pdf"'})))
    assert cap.found["name"] == "Oct.pdf" and cap.found["named"]
    assert cdp.methods() == ["Fetch.getResponseBody", "Fetch.failRequest"]


def test_other_responses_continue_untouched():
    for params in (_paused("Document", {"Content-Type": "text/html"}),
                   _paused("XHR", {"Content-Type": "application/json"}),
                   _paused("XHR", {"Content-Type": "application/pdf"}, status=500),
                   {"requestId": "r1", "resourceType": "XHR", "request": {"url": "x"}}):
        cdp = _FakeCdp(body=PDF)
        cap = asyncio.run(_run_handler(cdp, params))
        assert cap.found is None
        assert cdp.methods() == ["Fetch.continueRequest"], params


def test_a_failed_read_still_releases_the_request():
    cdp = _FakeCdp(fail_body=True)
    cap = asyncio.run(_run_handler(cdp, _paused("XHR", {"Content-Type": "application/pdf"})))
    assert cap.found is None and any(n.startswith("fetch:") for n in cap.notes)
    assert cdp.methods()[-1] == "Fetch.continueRequest"


def test_too_large_is_refused_by_header_and_by_size():
    cdp = _FakeCdp(body=PDF)
    cap = asyncio.run(_run_handler(cdp, _paused("XHR", {
        "Content-Type": "application/pdf", "Content-Length": "999999"}), limit=100))
    assert cap.found is None and cdp.methods() == ["Fetch.continueRequest"]
    cdp = _FakeCdp(body=PDF)
    cap = asyncio.run(_run_handler(cdp, _paused("XHR", {"Content-Type": "application/pdf"}),
                                   limit=100))
    assert cap.found is None and "too_large" in cap.notes[0]


def test_no_workspace_means_no_capture():
    out = asyncio.run(pdl.capture(object(), object(), None, {"click": "x"}, None))
    assert out == {"ok": False, "error": "no_attachments_dir",
                   "msg": "This task has no workspace to save into."}


class _FakeLocator:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel
        self.first = self

    async def count(self):
        return 1

    async def click(self, timeout=None):
        self.page.clicked.append(self.sel)


class _FakePage:
    def __init__(self):
        self.evals: list[str] = []
        self.clicked: list[str] = []
        self.listeners: dict = {}

    async def evaluate(self, js):
        self.evals.append(js)
        return True if js == pdl.HOOK_JS else []

    def locator(self, sel):
        return _FakeLocator(self, sel)

    def on(self, ev, fn):
        self.listeners.setdefault(ev, []).append(fn)

    def remove_listener(self, ev, fn):
        self.listeners[ev].remove(fn)


def test_a_step_that_catches_nothing_releases_everything(tmp_path, monkeypatch):
    monkeypatch.setattr(pdl, "SETTLE_S", 0.1)
    page, cdp = _FakePage(), _FakeCdp()
    out = asyncio.run(pdl.capture(page, cdp, None, {"click": "#dl", "wait": 1},
                                  str(tmp_path / "attachments")))
    assert out["ok"] is False and out["error"] == "no_download" and out["clicked"] == "selector"
    assert page.clicked == ["#dl"]
    m = cdp.methods()
    assert m[0] == "Fetch.enable" and m[-1] == "Fetch.disable"
    pats = cdp.sent[0][1]["patterns"]
    assert {p["requestStage"] for p in pats} == {"Response"}
    assert {p["resourceType"] for p in pats} == set(pdl.INTERCEPT_TYPES)
    assert cdp.listeners["Fetch.requestPaused"] == []
    assert page.listeners["download"] == []
    assert page.evals[0] == pdl.HOOK_JS and page.evals[-1] == pdl.DISARM_JS
    assert not (tmp_path / "attachments").exists()


class _FakeTab:
    def __init__(self, opener):
        self._opener = opener
        self.closed = False

    async def opener(self):
        return self._opener

    async def close(self):
        self.closed = True


class _FakeContext:
    def __init__(self):
        self.listeners: dict = {}
        self.sessions: list = []

    def on(self, ev, fn):
        self.listeners.setdefault(ev, []).append(fn)

    def remove_listener(self, ev, fn):
        self.listeners[ev].remove(fn)

    async def new_cdp_session(self, page):
        c = _FakeCdp()
        c.detached = False

        async def detach():
            c.detached = True
        c.detach = detach
        self.sessions.append(c)
        return c


def test_only_the_steps_own_popups_are_closed(tmp_path, monkeypatch):
    """A popup THIS tab opened is hooked and closed; a tab the human opens
    meanwhile (no opener, or another opener) is never touched."""
    monkeypatch.setattr(pdl, "SETTLE_S", 0.1)
    page, cdp, ctx = _FakePage(), _FakeCdp(), _FakeContext()
    own, human, other = _FakeTab(page), _FakeTab(None), _FakeTab(object())

    async def click(timeout=None):
        for fn in list(ctx.listeners.get("page", [])):
            for t in (own, human, other):
                fn(t)
    page.locator = lambda sel: type("L", (), {"first": type("F", (), {"click": staticmethod(click)})(),
                                              "count": staticmethod(lambda: _one())})()
    out = asyncio.run(pdl.capture(page, cdp, ctx, {"selector": "#pop", "wait": 1},
                                  str(tmp_path / "attachments")))
    assert out["error"] == "no_download"
    assert own.closed and not human.closed and not other.closed
    assert len(ctx.sessions) == 1                      # only the own popup got a hook
    sess = ctx.sessions[0]
    assert sess.methods() == ["Fetch.enable", "Fetch.disable"] and sess.detached
    assert ctx.listeners["page"] == []


async def _one():
    return 1


# ── unit: CLI + route + budget wiring ──────────────────────────────────────

def test_cli_download_args_and_budget():
    from tools import neo_pane
    a = neo_pane.parser().parse_args(["download", "--click", "Download", "--save-as", "nov",
                                      "--task", "5", "--wait", "12"])
    assert neo_pane.download_args(a) == {"click": "Download", "save_as": "nov", "wait": 12.0}
    a = neo_pane.parser().parse_args(["download", "--selector", "#dl"])
    assert neo_pane.download_args(a) == {"selector": "#dl"}
    seen = {}
    a = neo_pane.parser().parse_args(["download", "--text", "Download PDF", "--task", "5"])
    orig = neo_pane._act
    try:
        neo_pane._act = lambda a_, action, **kw: seen.update(action=action, kw=kw,
                                                             timeout=a_.timeout) or {"ok": True}
        neo_pane.do_step(a)
    finally:
        neo_pane._act = orig
    assert seen == {"action": "download", "kw": {"text": "Download PDF"},
                    "timeout": neo_pane.STEP_MAX_S}
    from neo.core import foreground_budget as fb
    assert fb._pane_op(["neo", "pane", "download", "--click", "x"]) == "step"
    from neo.web.routes import browser_session as bs
    assert "download" in bs._PANE_ACTIONS
    assert "download" not in bs._RETRY_SAFE_ACTIONS  # a click is not safe to repeat


def test_download_dir_is_the_tasks_attachments(tmp_path, monkeypatch):
    from neo.web.routes import browser_session as bs
    from neo.web.routes import tasks as tasks_route
    ws = tmp_path / "thread-1_2"

    class R:
        class app:
            class state:
                class store:
                    @staticmethod
                    def get_task(n):
                        return {"task_number": n, "thread_ts": "1.2"} if n == 7 else None
    monkeypatch.setattr(tasks_route, "_resolve_workspace", lambda t: ws)
    assert bs._download_dir(R, 7) is None          # no workspace on disk: no invented dir
    ws.mkdir()
    assert bs._download_dir(R, 7) == str(ws / "attachments")
    assert bs._download_dir(R, 8) is None          # no such task


# ── end to end: a real Chromium pane ───────────────────────────────────────

REQ = "avery@example.com"
TASK = 4400
PAGE = (b"<html><head><title>Statements</title></head><body><h1>Statements</h1>"
        # billing portal: fetch -> blob -> synthetic <a download>, revoked at once
        b"<button id='acme' onclick=\"fetch('/api/statements/77').then(r=>r.blob())"
        b".then(b=>{const u=window.URL.createObjectURL(b);const a=document.createElement('a');"
        b"a.href=u;a.download='Acme-Statement-Nov-2026.pdf';document.body.appendChild(a);"
        b"a.click();a.remove();window.URL.revokeObjectURL(u);document.title='clicked'})\">"
        b"Download November</button>"
        # a navigation download (Content-Disposition: attachment)
        b"<button id='nav' onclick=\"location.href='/files/oct'\">Download October</button>"
        # a file the page builds itself: no network at all
        b"<button id='gen' onclick=\"const b=new Blob(['%PDF-1.4 generated'],"
        b"{type:'application/pdf'});const a=document.createElement('a');"
        b"a.href=window.URL.createObjectURL(b);a.download='generated.pdf';"
        b"a.dispatchEvent(new MouseEvent('click'))\">Generate</button>"
        # a popup that is the download
        b"<button id='pop' onclick=\"window.open('/files/slow')\">Open in new tab</button>"
        b"<button id='nothing'>Nothing</button>"
        # a REAL anchor the user clicks: <a download href=blob:...>
        b"<a id='real' download='real.pdf'>Download real</a>"
        b"<script>document.getElementById('real').href=URL.createObjectURL("
        b"new Blob(['%PDF-1.4 real anchor'],{type:'application/pdf'}))</script>"
        b"</body></html>")


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            path = self.path.split("?")[0]
            if path == "/api/statements/77":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(PDF)))
                self.end_headers()
                self.wfile.write(PDF)
                return
            if path in ("/files/oct", "/files/slow"):
                if path == "/files/slow":
                    time.sleep(1.0)
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition",
                                 f'attachment; filename="{path.rsplit("/", 1)[1]}.pdf"')
                self.end_headers()
                self.wfile.write(PDF2)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


class _Store:
    def get_user(self, email):
        return {"id": 1, "name": "Test", "role": "super_admin"} if email == REQ else None

    def get_task(self, n):
        return {"task_number": n, "thread_ts": "4400.1"} if n == TASK else None

    def log_turn_audit(self, *a, **k):
        pass


class _PaneWS:
    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.ready = asyncio.Event()
        self.asked = asyncio.Event()

    async def send_text(self, text):
        m = json.loads(text)
        if m.get("t") == "ready":
            self.ready.set()
        if m.get("t") == "control_request":
            self.asked.set()

    async def receive_text(self):
        from fastapi import WebSocketDisconnect
        item = await self.q.get()
        if item is None:
            raise WebSocketDisconnect(code=1001)
        return json.dumps(item)

    async def close(self):
        self.q.put_nowait(None)


def test_download_step_end_to_end(monkeypatch, site, tmp_path):
    pytest.importorskip("playwright.async_api")
    httpx = pytest.importorskip("httpx")
    from fastapi import FastAPI
    from starlette.middleware.sessions import SessionMiddleware
    from neo.core import turn_principal as tp
    from neo.web import turn_auth
    from neo.web.routes import browser_session as bs
    from neo.web.routes import tasks as tasks_route

    ws_dir = tmp_path / "thread-4400_1"
    ws_dir.mkdir()
    adir = ws_dir / "attachments"
    monkeypatch.setattr(tasks_route, "_resolve_workspace", lambda t: ws_dir)
    monkeypatch.delenv("VULCAN_SESSION_SECRET", raising=False)
    monkeypatch.setenv("NEO_TURN_API_AUTH", "1")
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    monkeypatch.setattr(pdl, "SETTLE_S", 3.0)
    bs._PANE_DRIVERS.clear()
    bs._PARKED.clear()
    bs._LIVE_PANES.clear()
    tok = tp.mint(TASK, REQ)
    app = FastAPI()
    app.include_router(bs.router)
    app.add_middleware(turn_auth.TurnTokenAuthMiddleware)
    app.add_middleware(SessionMiddleware, secret_key="test-only")
    app.state.store = _Store()
    results: dict = {"pages": []}
    real_capture = pdl.capture

    async def counting_capture(page, cdp, context, action, save_dir, **kw):
        out = await real_capture(page, cdp, context, action, save_dir, **kw)
        await asyncio.sleep(0.5)  # a late popup would show up by now
        results["pages"].append(len(context.pages))
        return out
    monkeypatch.setattr(pdl, "capture", counting_capture)

    async def go():
        pane = _PaneWS()
        sess = asyncio.create_task(bs._run_session(
            pane, bs.WEB_PLATFORM, None, TASK, requester=REQ, start_url=site + "/"))
        try:
            await asyncio.wait_for(pane.ready.wait(), READY_WAIT_S)
        except asyncio.TimeoutError:
            sess.cancel()
            pytest.skip("chromium unavailable")
        try:
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50124))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1",
                                         timeout=60) as c:
                H = {"X-Neo-Turn-Token": tok}
                url = f"/api/browser-pane/{TASK}/act"
                for _ in range(100):
                    st = await c.get(f"/api/browser-pane/{TASK}", headers=H)
                    if st.json().get("drivable"):
                        break
                    await asyncio.sleep(0.1)

                async def tap():
                    await pane.asked.wait()
                    pane.q.put_nowait({"t": "control", "who": "neo"})
                tapper = asyncio.create_task(tap())
                r = await c.post(url, headers=H, json={"action": "read", "wait_for_control": 20})
                await tapper
                assert r.status_code == 200, r.text

                async def step(**kw):
                    r = await c.post(url, headers=H, json={"action": "download", **kw})
                    return r.status_code, r.json()

                # a caller can never pick the directory
                results["acme"] = await step(click="#acme", _save_dir=str(tmp_path / "evil"))
                results["nav"] = await step(click="Download October", save_as="october")
                results["gen"] = await step(text="Generate")
                results["pop"] = await step(click="#pop")
                results["nothing"] = await step(click="#nothing", wait=2)
                results["real"] = await step(click="#real")
                r = await c.post(url, headers=H, json={"action": "read"})
                results["after"] = r.json()
        finally:
            await bs.close_pane(TASK, REQ)
            pane.q.put_nowait(None)
            try:
                await asyncio.wait_for(sess, 30)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                sess.cancel()

    asyncio.run(go())

    code, got = results["acme"]
    assert code == 200, got
    assert got["ok"] and got["filename"] == "Acme-Statement-Nov-2026.pdf", got
    assert got["bytes"] == len(PDF) and got["source"] == "network"
    assert pathlib.Path(got["path"]).read_bytes() == PDF
    assert pathlib.Path(got["path"]).parent == adir.resolve()
    assert not (tmp_path / "evil").exists()

    code, nav = results["nav"]
    assert code == 200 and nav["filename"] == "october.pdf", nav
    assert (adir / "october.pdf").read_bytes() == PDF2

    code, gen = results["gen"]
    assert code == 200 and gen["source"] == "blob", gen
    assert (adir / "generated.pdf").read_bytes() == b"%PDF-1.4 generated"

    code, pop = results["pop"]
    assert code == 200 and pop["filename"] == "slow.pdf", pop
    # every tab the step opened is closed: only the pane's own tab is left
    assert results["pages"] == [1, 1, 1, 1, 1, 1], results["pages"]

    code, nothing = results["nothing"]
    assert code == 422 and nothing["error"] == "no_download", nothing

    code, real = results["real"]
    assert code == 200 and real["source"] == "blob" and real["filename"] == "real.pdf", real

    # the pane still works after all of it (the Fetch hook is released)
    assert results["after"]["ok"] and "Statements" in results["after"]["text"]
    assert sorted(p.name for p in adir.iterdir()) == [
        "Acme-Statement-Nov-2026.pdf", "generated.pdf", "october.pdf", "real.pdf", "slow.pdf"]
