"""ONE browser path: the regression trials, against a FAKE bridge.

The "device" here is a headless Chromium launched by this test on loopback
(``--remote-debugging-port=0``), standing in for the Chrome on a person's
Mac. Its first tab is the "human's" own tab (a signed-in page). Nothing here
reaches a real device, a real tab or a signed-in site: every page is served
by a local http server.

Each trial replays one past failure from the attempts analysis
(browser-attempts-analysis.md, "Regression trials") and runs three times
(``REPS``); the mutation tests at the bottom switch each refusal off in turn
and show the matching trial's assertion fails.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO / "tools"))
sys.path.insert(0, str(_REPO))

REPS = 3
HARP = "harp@example.com"
OTHER = "other@example.com"
DEVICE = "fake-air"


def _exe() -> str | None:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            exe = p.chromium.executable_path
        return exe if exe and Path(exe).exists() else None
    except Exception:  # noqa: BLE001
        return None


EXE = _exe()
needs_chromium = pytest.mark.skipif(EXE is None, reason="no Playwright Chromium on this box")


# --- local pages -----------------------------------------------------------------

PAGES = {
    "/walker.html": "<title>Statements</title><a id=pdf target=_blank href=/statement.html>Statement PDF</a>",
    "/statement.html": "<title>Statement</title><p>statement body</p>",
    "/signed-in.html": "<title>Account</title><p>signed in as riley</p>",
    "/link.html": "<title>Links</title><a id=l target=_blank href=/target.html>Open</a>",
    "/target.html": "<title>Target</title><p id=t>the clicked page</p>",
    "/blank.html": "<title>Blank</title>",
}


class _H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = PAGES.get(self.path.split("?")[0])
        if body is None:
            self.send_response(404); self.end_headers(); return
        b = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


SITE = "statements.test"


class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


@pytest.fixture(scope="module")
def site():
    s = _Srv(("127.0.0.1", 0), _H)
    t = threading.Thread(target=s.serve_forever, daemon=True)
    t.start()
    # A name, not 127.0.0.1: a script is kept off the computer's own addresses,
    # where Neo answers too.
    yield f"http://{SITE}:{s.server_address[1]}"
    s.shutdown()


# --- the fake bridge: a loopback Chromium ----------------------------------------------

class FakeDevice:
    def __init__(self, tmp: Path, first_url: str):
        self.ud = Path(tempfile.mkdtemp(prefix="obp-chrome-", dir=str(tmp)))
        self.proc = subprocess.Popen(
            [EXE, "--headless=new", "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
             f"--host-resolver-rules=MAP {SITE} 127.0.0.1",
             f"--user-data-dir={self.ud}", "--no-sandbox", "--no-first-run",
             "--no-default-browser-check", "--disable-dev-shm-usage", first_url],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        f = self.ud / "DevToolsActivePort"
        for _ in range(200):
            if f.exists() and len(f.read_text().split()) >= 2:
                break
            time.sleep(0.05)
        port, path = f.read_text().split()[:2]
        self.ws = f"ws://127.0.0.1:{port}{path}"
        for _ in range(100):           # wait for the human's tab to load
            pages = self.pages()
            if pages and pages[0]["url"] == first_url:
                break
            time.sleep(0.05)
        self.human_tab = self.pages()[0]["targetId"]

    def cdp(self, method: str, params: dict | None = None, ws: str | None = None) -> dict:
        from websockets.sync.client import connect
        with connect(ws or self.ws, open_timeout=10, max_size=None) as c:
            c.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
            while True:
                m = json.loads(c.recv(timeout=10))
                if m.get("id") == 1:
                    return m

    def pages(self) -> list[dict]:
        r = self.cdp("Target.getTargets")
        return [t for t in r["result"]["targetInfos"] if t["type"] == "page"]

    def window_state(self, tid: str) -> str:
        r = self.cdp("Browser.getWindowForTarget", {"targetId": tid})
        return r["result"]["bounds"].get("windowState", "")

    def close(self):
        self.proc.kill()
        try:
            self.proc.wait(5)
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(self.ud, ignore_errors=True)


@pytest.fixture()
def device(tmp_path, site):
    d = FakeDevice(tmp_path, site + "/signed-in.html")
    yield d
    d.close()


@pytest.fixture()
def bb(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_BROWSER_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.core import org_config
    org_config.ensure_table()           # as on every install: Neo's own address can be read
    from neo.domain import browser_broker
    return browser_broker


@pytest.fixture()
def world(tmp_path, monkeypatch, device, bb):
    """The real app runner, with the systemd launcher swapped for a direct
    subprocess of the real harness, and device_browser pointed at the fake."""
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("NEO_APP_RUNS", str(tmp_path / "runs"))
    monkeypatch.setenv("NEO_HOME", str(_REPO))
    import importlib
    from neo.domain import org_apps
    from neo.domain import app_automations, app_runner, app_egress_proxy
    for m in (org_apps, app_automations, app_egress_proxy, app_runner):
        importlib.reload(m)
    monkeypatch.setattr(org_apps, "_is_super", lambda e: False)
    monkeypatch.setattr(org_apps, "_is_org_member", lambda e: e in (HARP, OTHER))
    monkeypatch.setattr(org_apps, "_role_of", lambda e: "member")
    from neo.core import connections
    monkeypatch.setattr(connections, "credentials_for",
                        lambda *a, **k: SimpleNamespace(available=False, token_path=None, deny_reason=None))
    org_apps.add_app({"slug": "statements", "display_name": "Statements", "kind": "browser_session",
                      "identity_mode": "personal", "login_url": "https://statements.example/walker.html",
                      "permissions": ["device_browser"]}, created_by=HARP)
    org_apps.grant_permission("statements", "device_browser", actor=HARP)
    calls = []

    def fake_device_browser(requester, slug, spec, device_id=None, **k):
        calls.append(device_id)
        return {"ws": device.ws, "headers": {}, "device_id": device_id or DEVICE,
                "label": "Fake-Air", "is_owner": True, "host": "127.0.0.1"}
    monkeypatch.setattr(app_runner, "device_browser", fake_device_browser)
    # The systemd launcher is swapped below, so no OS account is switched to:
    # the sandbox-user check reports the configured one as present, whatever
    # accounts this box happens to have.
    monkeypatch.setattr(app_runner, "run_user", lambda: (app_runner.RUN_USER, True))
    # The person said yes to the script (test_browser_rule.py has that part). A
    # page that is no send site must not ask for more (exact=True is that question).
    from neo.domain import browser_rule
    monkeypatch.setattr(browser_rule, "app_may_run", lambda *a, exact=False, **k:
                        "asked for another yes" if exact else None)
    pw_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(Path(EXE or "/x").parents[2])

    def launcher(argv):
        run_dir = Path([a for a in argv if a.startswith("BindPaths=")][0].split("=", 1)[1])
        # The sandbox sets no TMPDIR: Playwright's downloads folder is in its /tmp.
        env = {k: v for k, v in os.environ.items()
               if k not in ("PYTHONPATH", "TMPDIR", "HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")}
        env.update({"NEO_APP_RUN_DIR": str(run_dir), "PLAYWRIGHT_BROWSERS_PATH": pw_path})
        return subprocess.run([sys.executable, str(_REPO / "neo" / "domain" / "app_harness.py")],
                              env=env, capture_output=True, text=True, timeout=120)

    def run(src: str, task: int | None = 41, params: dict | None = None, device_id=None):
        app_automations.set_automation("statements", src, actor=HARP)
        return app_runner.run("statements", requester=HARP, task_number=task,
                              params={**(params or {}), "base": site_url(device)},
                              launcher=launcher, device_id=device_id)

    return SimpleNamespace(run=run, runner=app_runner, device=device, bb=bb,
                           device_calls=calls, store=app_automations)


def site_url(device) -> str:
    return "http://" + device.pages()[0]["url"].split("/")[2]


def _transcript(name: str, rep: int, lines: list[str]) -> None:
    """Every trial appends its verbatim refusal/pass lines to the evidence log."""
    out = os.environ.get("OBP_EVIDENCE")
    if not out:
        return
    with open(out, "a", encoding="utf-8") as f:
        f.write(f"--- {name} rep {rep + 1}/{REPS}\n")
        for ln in lines:
            f.write(f"    {ln}\n")


# ---------------------------------------------------------------------------------
# Trial 1 (3913): a walker opens a PDF popup on a fake bridge. The popup is
# registered to the thread (so the pane lists it), is not minimized, and is
# closed at lease end. The human's own tab is untouched.
# ---------------------------------------------------------------------------------

POPUP_WALKER = '''
def run(app):
    base = app.params["base"]
    app.page.goto(base + "/walker.html")
    with app.context.expect_page() as pi:
        app.page.click("#pdf")
    pop = pi.value
    pop.wait_for_load_state()
    states = {}
    for name, pg in (("page", app.page), ("popup", pop)):
        s = app.context.new_cdp_session(pg)
        states[name] = s.send("Browser.getWindowForTarget")["bounds"].get("windowState")
    try:   # hiding a lease's window is itself refused
        s = app.context.new_cdp_session(pop)
        wid = s.send("Browser.getWindowForTarget")["windowId"]
        s.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "minimized"}})
        minimize = "ALLOWED"
    except Exception as e:
        minimize = str(e).splitlines()[0][:200]
    return {"popup": pop.url, "opened_tabs": len(app.context.pages), "states": states,
            "minimize": minimize}
'''


def _tabs_before_any_closes(bb, seen: dict, go):
    """Run ``go`` and keep in ``seen`` the thread's open tabs as they were before
    the first one closed. The broker hears of a close at once, so at the lease's
    end a page the run closed itself is off the list already."""
    kept = {n: getattr(bb, n) for n in ("release", "tab_closed")}

    def spy(name):
        def f(*a, **k):
            seen.setdefault("tabs", bb.list_for_thread(41, HARP))
            return kept[name](*a, **k)
        return f
    for n in kept:
        setattr(bb, n, spy(n))
    try:
        return go()
    finally:
        for n, f in kept.items():
            setattr(bb, n, f)


@needs_chromium
@pytest.mark.parametrize("rep", range(REPS))
def test_trial1_popup_registered_not_minimized_closed_at_lease_end(world, rep):
    dev, bb = world.device, world.bb
    seen = {}
    res = _tabs_before_any_closes(bb, seen, lambda: world.run(POPUP_WALKER))
    assert res.ok, res.error
    tabs = seen["tabs"]
    popups = [t for t in tabs if t.get("popup")]
    assert popups and popups[0]["url"].endswith("/statement.html"), tabs
    assert len(tabs) == 2, tabs                           # the run's tab + its popup
    assert dev.human_tab not in {t["id"] for t in tabs}   # the human's tab is not the lease's
    states = res.result["states"]
    assert set(states) == {"page", "popup"} and "minimized" not in states.values(), states
    assert "neo-broker refused" in res.result["minimize"], res.result["minimize"]
    left = [p["targetId"] for p in dev.pages()]
    assert left == [dev.human_tab], f"lease end must close the run's pages: {dev.pages()}"
    assert bb.list_for_thread(41, HARP) == []
    _transcript("trial1 popup", rep, [
        f"run ok={res.ok} result={res.result}",
        f"registered tabs: {[(t['id'][:8], 'popup' if t.get('popup') else 'tab', t['url'][-16:]) for t in tabs]}",
        f"window states during run: {states}",
        f"minimize attempt: {res.result['minimize']}",
        f"pages after lease end: {[p['url'][-18:] for p in dev.pages()]} (the human's tab only)"])


DYING_WALKER = '''
def run(app):
    import os
    app.page.goto(app.params["base"] + "/walker.html")
    with app.context.expect_page() as pi:
        app.page.click("#pdf")
    pi.value.wait_for_load_state()
    os._exit(3)          # dies without its own cleanup: the broker must close the tabs
'''


@needs_chromium
@pytest.mark.parametrize("rep", range(REPS))
def test_trial1c_a_run_that_dies_leaves_no_tab_behind(world, rep):
    res = world.run(DYING_WALKER)
    assert not res.ok
    left = [p["url"] for p in world.device.pages()]
    assert [p["targetId"] for p in world.device.pages()] == [world.device.human_tab], \
        f"the broker must close a dead run's pages at lease end: {left}"
    closed = [e for e in world.bb.snapshot().get("events", []) if e.get("event") == "release"]
    _transcript("trial1c dying run", rep, [
        f"run status={res.status}; lease release closing={closed[-1].get('closing') if closed else '?'}",
        f"pages after lease end: {[u[-18:] for u in left]} (the human's tab only)"])


# ---------------------------------------------------------------------------------
# Trial 2 (3913): the same failing walker twice -> the second is refused.
# ---------------------------------------------------------------------------------

FAILING_WALKER = '''
def run(app):
    app.page.goto(app.params["base"] + "/walker.html")
    app.page.click("#no-such-button", timeout=1500)
'''


@needs_chromium
@pytest.mark.parametrize("rep", range(REPS))
def test_trial2_a_second_script_after_a_failure_is_refused(world, rep):
    first = world.run(FAILING_WALKER)
    assert not first.ok and first.status == "script_error", (first.status, first.error)
    pages_before = len(world.device.pages())
    second = world.run(FAILING_WALKER)
    assert not second.ok and second.status == "refused", (second.status, second.error)
    assert "refused for" in second.error and "60" in second.error or "min" in second.error
    assert len(world.device.pages()) == pages_before, "a refused run never opens a tab"
    _transcript("trial2 retry block", rep, [
        f"first run: status={first.status}",
        f"second run: status={second.status} error={second.error}"])


# ---------------------------------------------------------------------------------
# Trial 3 (3913, R6): restart_browser from a turn with a human_session tab is
# refused; reload or goto-away on that tab is refused (pane step AND raw CDP).
# ---------------------------------------------------------------------------------

def _turn_request():
    return SimpleNamespace(session={"user": {"email": HARP, "_turn_token": True}})


def _human_request():
    return SimpleNamespace(session={"user": {"email": HARP}})


@pytest.mark.parametrize("rep", range(REPS))
def test_trial3_restart_and_reload_on_a_signed_in_tab_need_a_tap(bb, rep):
    from neo.web import browser_broker_glue as glue
    bb.adopt_tab(task=41, requester=HARP, target_id="T-HUMAN", surface="device",
                 device_id=DEVICE, url="https://portal.example/accounts", human_session=True)
    r1 = glue.device_command_gate(_turn_request(), HARP, DEVICE, "restart_browser", pane_open=False)
    assert r1 and r1["error"] == "human_tap_required", r1
    r2 = glue.device_command_gate(_turn_request(), HARP, DEVICE, "reset_browser_profile", pane_open=False)
    assert r2 and r2["error"] == "human_tap_required"
    # the human's own tap is not a turn
    assert glue.device_command_gate(_human_request(), HARP, DEVICE, "restart_browser", pane_open=False) is None
    g1 = glue.step_gate(_turn_request(), 41, HARP, "T-HUMAN", {"action": "reload"})
    g2 = glue.step_gate(_turn_request(), 41, HARP, "T-HUMAN", {"action": "goto", "url": "https://evil.example/"})
    assert g1 and g1[0] == 409 and g1[1]["error"] == "signed_in_tab", g1
    assert g2 and g2[0] == 409 and g2[1]["error"] == "signed_in_tab", g2
    # same-site navigation on it is fine; a tap unlocks the reload
    assert glue.step_gate(_turn_request(), 41, HARP, "T-HUMAN",
                          {"action": "goto", "url": "https://portal.example/statements"}) is None
    bb.approve("T-HUMAN", "reload", by=HARP)
    assert glue.step_gate(_turn_request(), 41, HARP, "T-HUMAN", {"action": "reload"}) is None
    _transcript("trial3 signed-in tab", rep, [
        f"restart_browser from turn: {r1['why']}",
        f"reset_browser_profile from turn: {r2['why']}",
        f"reload from turn: {g1[1]['why']}",
        f"goto away from turn: {g2[1]['why']}",
        "same-site goto: allowed; reload after human tap: allowed"])


RELOAD_HUMAN = '''
def run(app):
    hum = [p for p in app.context.pages if p.url.endswith("/signed-in.html")][0]
    out = {}
    for name, fn in (("reload", lambda: hum.reload(timeout=4000)),
                     ("goto", lambda: hum.goto(app.params["base"] + "/blank.html", timeout=4000)),
                     ("type", lambda: hum.keyboard.type("x")),
                     ("eval", lambda: hum.evaluate("document.title"))):
        try:
            fn(); out[name] = "ALLOWED"
        except Exception as e:
            out[name] = str(e).splitlines()[0][:220]
    return out
'''


@needs_chromium
@pytest.mark.parametrize("rep", range(REPS))
def test_trial9_the_4217_hijack_replayed_on_the_humans_tab_is_refused(world, rep):
    """A script that connects to the bridge could type into the tab the human
    is using. Through the broker every acting command on a tab that is not
    this thread's comes back as a CDP error, and the human's page is unchanged."""
    res = world.run(RELOAD_HUMAN)
    assert res.ok, res.error
    out = res.result
    for k in ("reload", "goto", "type"):
        assert "neo-broker refused" in out[k], (k, out[k])
    # Playwright rewrites ANY protocol error from evaluate() into "Execution
    # context was destroyed"; the broker's own log is the proof it refused.
    assert out["eval"] != "ALLOWED", out
    refused = [e for e in world.bb.snapshot().get("events", [])
               if e.get("event") == "cdp_refused" and e.get("target") == world.device.human_tab]
    methods = {e["method"] for e in refused}
    assert {"Page.reload", "Page.navigate", "Input.insertText"} & methods, methods
    assert {"Runtime.evaluate", "Runtime.callFunctionOn"} & methods, methods
    assert world.device.pages()[0]["url"].endswith("/signed-in.html")
    _transcript("trial9 hijack replay", rep, [f"{k}: {v}" for k, v in out.items()] + [
        f"broker log, refused on the human's tab: {sorted(methods)}",
        f"human tab still on: {world.device.pages()[0]['url'][-16:]}"])


# ---------------------------------------------------------------------------------
# Trial 4 (3913): the 18-window pile-up. The cap refuses past MAX_TABS_PER_DEVICE,
# the connection stays healthy, and lease end + idle close leave nothing behind.
# ---------------------------------------------------------------------------------

PILE_UP = '''
def run(app):
    cdp = app.context.browser.new_browser_cdp_session()
    made, refused = 0, []
    for i in range(18):
        try:
            cdp.send("Target.createTarget", {"url": "about:blank", "newWindow": True, "background": True})
            made += 1
        except Exception as e:
            refused.append(str(e).splitlines()[0][:160])
    # the connection is still healthy after the refusals
    app.page.goto(app.params["base"] + "/blank.html")
    return {"made": made, "refused": len(refused), "first_refusal": refused[:1],
            "title": app.page.title(), "open": len(app.context.pages)}
'''


@needs_chromium
@pytest.mark.parametrize("rep", range(REPS))
def test_trial4_eighteen_window_pile_up_is_bounded(world, rep):
    cap = world.bb.MAX_TABS_PER_DEVICE
    res = world.run(PILE_UP)
    assert res.ok, res.error
    r = res.result
    assert r["made"] == cap - 1, r              # app.page is the first owned tab
    assert r["refused"] == 18 - (cap - 1), r
    assert "neo-broker refused" in r["first_refusal"][0]
    assert r["title"] == "Blank", "the CDP connection stays healthy after refusals"
    assert [p["targetId"] for p in world.device.pages()] == [world.device.human_tab]
    _transcript("trial4 pile-up", rep, [
        f"created {r['made']} + app.page = {r['made'] + 1} (cap {cap}); refused {r['refused']}",
        f"refusal: {r['first_refusal'][0]}",
        f"connection healthy afterwards: title={r['title']!r}",
        f"pages after lease end: {len(world.device.pages())} (the human's tab only)"])


@pytest.mark.parametrize("rep", range(REPS))
def test_trial4b_idle_and_memory_pressure_close_is_bounded(bb, rep):
    now = time.time()
    lease = bb.acquire(task=41, requester=HARP, surface="device", kind="steps", device_id=DEVICE)
    for i in range(18):
        bb.register_tab(lease["id"], f"T{i:02d}", url=f"https://news.example/{i}")
    at_end = bb.release(lease["id"], "ok")          # lease end closes all 18
    assert len(at_end) == 18 and {t["closing"] for t in at_end} == {"lease_end"}
    for t in at_end:
        bb.tab_closed(t["id"], "lease_end")
    for i in range(18):                # leaked tabs adopted by the pane (the pile-up)
        bb.adopt_tab(task=41, requester=HARP, target_id=f"L{i:02d}", surface="device",
                     device_id=DEVICE, url=f"https://news.example/l{i}")
    assert bb.sweep(now=now + 60) == []              # not idle yet
    mp = bb.sweep(now=now + 60, mem_pressure=True, keep_max=4)
    assert len(mp) == 14 and {t["closing"] for t in mp} == {"memory_pressure"}
    for t in mp:
        bb.tab_closed(t["id"], "memory_pressure")
    idle = bb.sweep(now=now + 15 * 60 + 5)          # the spec's 15 min, not the constant
    assert len(idle) == 4 and {t["closing"] for t in idle} == {"idle"}
    for t in idle:
        bb.tab_closed(t["id"], "idle")
    assert bb.open_tabs(HARP) == []
    _transcript("trial4b lease end / memory / idle", rep, [
        f"lease end closed {len(at_end)} of 18; memory pressure (keep 4) evicted {len(mp)} of 18 leaked; "
        f"idle closed the last {len(idle)}; open now: 0"])


# ---------------------------------------------------------------------------------
# Trial 5 (3904): Node and Python Playwright from Bash against an external host
# are refused by the hook; the broker path is not.
# ---------------------------------------------------------------------------------

GUARD_CASES = [
    ("python launch, external", "python3 -c \"from playwright.sync_api import sync_playwright as s; "
     "p=s().start(); b=p.chromium.launch(); b.new_page().goto('https://portal.example')\"", "launch"),
    ("node launch, external", "node -e \"const {chromium}=require('playwright'); "
     "(async()=>{const b=await chromium.launch(); const p=await b.newPage(); await p.goto('https://x.example')})()\"",
     "launch"),
    ("python connect_over_cdp", "python3 -c \"p.chromium.connect_over_cdp('ws://127.0.0.1:9222')\"", "connect"),
    ("node connectOverCDP", "node -e \"chromium.connectOverCDP('http://127.0.0.1:9333')\"", "connect"),
    ("puppeteer", "node -e \"require('puppeteer').connect({browserWSEndpoint: w})\"", "connect"),
    ("devtools /json/new", "curl -s 'http://127.0.0.1:9222/json/new?https://x.example'", "devtools"),
    ("restart_browser", "curl -X POST http://127.0.0.1:8443/api/desktop/devices/Air/command "
     "-d '{\"cmd\":\"restart_browser\"}'", "device_cmd"),
    ("unleased app_run", "python3 tools/app_run.py statements --as harp@example.com", "app_run"),
]
GUARD_ALLOWED = [
    ("leased app_run", "python3 tools/app_run.py statements --task 41"),
    ("pane step", "neo pane goto https://news.example --task 41"),
    ("local SPA QA", "python3 -c \"b=p.chromium.launch(); b.new_page().goto('http://127.0.0.1:5173/app')\""),
    ("pytest", "cd neo && python -m pytest tests/test_x.py -q"),
    ("app_run management", "python3 tools/app_run.py statements --set-script w.py --as harp@example.com"),
]


@pytest.mark.parametrize("rep", range(REPS))
def test_trial5_raw_browser_from_bash_is_refused_and_the_broker_path_is_not(tmp_path, rep):
    from neo.core import browser_guard as g
    lines = []
    for name, cmd, rule in GUARD_CASES:
        why = g.evaluate("Bash", {"command": cmd}, cwd=str(tmp_path), env={})
        assert why and why.startswith(g.REASONS[rule][:40]), (name, why)
        lines.append(f"REFUSED {name}: {why[:150]}")
    for name, cmd in GUARD_ALLOWED:
        assert g.evaluate("Bash", {"command": cmd}, cwd=str(tmp_path), env={}) is None, name
        lines.append(f"allowed {name}")
    # the same launch hidden in a script file the turn wrote
    s = tmp_path / "walk.mjs"
    s.write_text("import {chromium} from 'playwright';\nconst b = await chromium.launch();\n"
                 "await (await b.newPage()).goto('https://shop.example');\n")
    why = g.evaluate("Bash", {"command": f"node {s.name}"}, cwd=str(tmp_path), env={})
    assert why and "walk.mjs" in why
    lines.append(f"REFUSED script file: {why[:150]}")
    _transcript("trial5 bash guard", rep, lines)


@pytest.mark.parametrize("rep", range(REPS))
def test_trial5b_the_hook_is_wired_on_every_turn(rep):
    eng = (_REPO / "neo" / "core" / "engine.py").read_text()
    loop = (_REPO / "neo" / "core" / "agent_loop.py").read_text()
    assert "_install_browser_guard(kwargs, workspace)" in eng
    assert "browser_guard" in loop
    import asyncio
    from neo.core import browser_guard as g
    out = asyncio.run(g.hook_callback(None)(
        {"tool_name": "Bash", "tool_input": {"command": "curl http://127.0.0.1:9222/json/list"}}, "t", None))
    assert (out.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny", out


# ---------------------------------------------------------------------------------
# Trial 6 (3216, 4095): the pinned device is the one leased; trial 7 (4017) and
# trial 8 (4304) are covered by their existing suites, re-run here 3x.
# ---------------------------------------------------------------------------------

@needs_chromium
@pytest.mark.parametrize("rep", range(REPS))
def test_trial6_the_pinned_device_is_the_one_leased(world, rep):
    leases = []
    orig = world.bb.acquire

    def spy(**kw):
        lz = orig(**kw)
        leases.append(lz)
        return lz
    import neo.domain.browser_broker as _m
    _m.acquire = spy
    try:
        res = world.run("def run(app):\n    return app.page.url\n", device_id="pinned-mini")
    finally:
        _m.acquire = orig
    assert res.ok, res.error
    assert world.device_calls[-1] == "pinned-mini"
    assert leases and leases[0]["device_id"] == "pinned-mini" and leases[0]["surface"] == "device"
    _transcript("trial6 pinned device", rep, [
        f"device_browser asked for: {world.device_calls[-1]}; lease: surface={leases[0]['surface']} "
        f"device={leases[0]['device_id']} task={leases[0]['task']}"])


@pytest.mark.parametrize("rep", range(REPS))
@pytest.mark.parametrize("suite", [
    "test_app_device_pinning.py",          # trial 6: pinned never falls back
    "test_browser_pane_park_drive.py",     # trial 7: bridge heartbeating but refusing => drivable=false
    "test_pane_frame_stall.py",            # trial 8: a device not drawing frames is named
])
def test_trials_6_7_8_existing_suites(suite, rep):
    env = {k: v for k, v in os.environ.items() if k not in (
        "PYTHONPATH", "NEO_TURN_TOKEN", "ECHO_TURN_TOKEN")}
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        str(Path(__file__).parent / suite)],
                       cwd=str(_REPO), env=env, capture_output=True, text=True, timeout=300)
    tail = (r.stdout.strip().splitlines() or [""])[-1]
    assert r.returncode == 0, r.stdout[-2000:]
    _transcript(f"trial6-8 {suite}", rep, [tail])


# ---------------------------------------------------------------------------------
# Trial 9 (4293, 4217): device, VM and server tabs of one thread all list;
# another thread's tabs are untouchable.
# ---------------------------------------------------------------------------------

@pytest.mark.parametrize("rep", range(REPS))
def test_trial9b_all_surfaces_list_and_another_threads_tab_is_untouchable(bb, rep):
    for surface, tid in (("device", "D1"), ("vm", "V1"), ("server", "S1")):
        lz = bb.acquire(task=41, requester=HARP, surface=surface, kind="steps",
                        device_id=DEVICE if surface != "server" else None)
        bb.register_tab(lz["id"], tid, url=f"https://{surface}.example/")
    other = bb.acquire(task=99, requester=OTHER, surface="device", kind="steps", device_id=DEVICE)
    bb.register_tab(other["id"], "OTHER-TAB", url="https://other.example/")
    mine = {t["id"]: t["surface"] for t in bb.list_for_thread(41, HARP)}
    assert mine == {"D1": "device", "V1": "vm", "S1": "server"}, mine
    lz = bb.acquire(task=41, requester=HARP, surface="device", kind="script", device_id=DEVICE)
    pol = bb.CdpPolicy(lz["id"], DEVICE, neo_hosts=set())
    pol.sessions["sess-o"] = "OTHER-TAB"
    pol.sessions["sess-m"] = "D1"
    refusals = {}
    for m in ("Page.navigate", "Input.dispatchKeyEvent", "Runtime.evaluate", "Page.close"):
        refusals[m] = pol.check({"id": 1, "method": m, "sessionId": "sess-o", "params": {"url": "https://x/"}})
        assert refusals[m] and "not this thread's" in refusals[m], (m, refusals[m])
    assert pol.check({"id": 2, "method": "Target.closeTarget", "params": {"targetId": "OTHER-TAB"}})
    assert pol.check({"id": 3, "method": "Runtime.evaluate", "sessionId": "sess-m", "params": {}}) is None
    # a turn's pane step can't reach it either: the glue gates by thread
    from neo.web import browser_broker_glue as glue
    assert bb.get_tab("OTHER-TAB")["task"] == 99
    _transcript("trial9b surfaces + other thread", rep, [
        f"thread 41 lists: {mine}",
        *[f"{m} on thread 99's tab: {w}" for m, w in refusals.items()]])


# ---------------------------------------------------------------------------------
# Trial 10 (3911, 3122): a leaked tab is closed by the idle rule; a tab with
# recent human input is spared; a review tab lives a day.
# ---------------------------------------------------------------------------------

@pytest.mark.parametrize("rep", range(REPS))
def test_trial10_idle_close_spares_a_human_tab(bb, rep):
    now = time.time()
    for tid in ("LEAKED", "HUMAN", "REVIEW"):
        bb.adopt_tab(task=41, requester=HARP, target_id=tid, surface="device",
                     device_id=DEVICE, url=f"https://site.example/{tid.lower()}")
    bb.mark_review("REVIEW", True)
    later = now + bb.IDLE_SECS + 60
    import unittest.mock as um
    with um.patch("time.time", return_value=later - 30):
        bb.note_human("HUMAN")
    closing = {t["id"]: t["closing"] for t in bb.sweep(now=later)}
    assert closing == {"LEAKED": "idle"}, closing
    for tid in closing:
        bb.tab_closed(tid, "test")
    day = {t["id"]: t["closing"] for t in bb.sweep(now=now + bb.REVIEW_SECS + 60)}
    assert "REVIEW" in day and day["REVIEW"] == "review_expired", day
    # memory pressure never evicts the tab a human just used
    with um.patch("time.time", return_value=now + bb.REVIEW_SECS + 50):
        bb.note_human("HUMAN")
    mp = bb.sweep(now=now + bb.REVIEW_SECS + 60, mem_pressure=True, keep_max=0)
    assert "HUMAN" not in {t["id"] for t in mp}
    _transcript("trial10 idle vs human", rep, [
        f"after 15 min idle: closing {closing} (HUMAN spared: input 30s ago; REVIEW kept)",
        f"after 1 day: closing {day}", f"memory pressure with fresh human input: {[t['id'] for t in mp]}"])


# ---------------------------------------------------------------------------------
# Trial 11 (3922): a clicked link opens in the pane, and the agent's next step
# targets that tab.
# ---------------------------------------------------------------------------------

CLICK_LINK = '''
def run(app):
    app.page.goto(app.params["base"] + "/link.html")
    with app.context.expect_page() as pi:
        app.page.click("#l")
    nxt = pi.value
    nxt.wait_for_load_state()
    return {"text": nxt.inner_text("#t"), "url": nxt.url}
'''


@needs_chromium
@pytest.mark.parametrize("rep", range(REPS))
def test_trial11_a_clicked_link_is_the_threads_and_the_next_step_targets_it(world, rep):
    seen = {}
    res = _tabs_before_any_closes(world.bb, seen, lambda: world.run(CLICK_LINK))
    assert res.ok, res.error
    assert res.result["text"] == "the clicked page"       # the step on the new tab was allowed
    new = [t for t in seen["tabs"] if t.get("popup")]
    assert new and new[0]["url"].endswith("/target.html"), seen["tabs"]
    _transcript("trial11 clicked link", rep, [
        f"clicked tab registered: {new[0]['id'][:8]} {new[0]['url'][-12:]} (opener {str(new[0].get('opener'))[:8]})",
        f"next step on it read: {res.result['text']!r}"])


@pytest.mark.parametrize("rep", range(REPS))
def test_trial11b_the_pane_registers_every_broker_tab(bb, rep):
    """sync_tick puts each lease tab (and popup) in the thread's pane list."""
    import asyncio
    from neo.web import browser_broker_glue as glue
    lz = bb.acquire(task=41, requester=HARP, surface="device", kind="script", device_id=DEVICE)
    bb.register_tab(lz["id"], "RUN", url="https://a.example/")
    bb.register_tab(lz["id"], "POP", url="https://a.example/pdf", popup=True, opener="RUN")
    reg = {}

    class Tabs:
        def get(self, task, who, tid):
            return reg.get(tid)

        def register(self, task, who, tid, **kw):
            reg[tid] = kw
            return kw

    async def noop(*a):
        return True
    out = asyncio.run(glue.sync_tick(Tabs(), noop, noop, noop))
    assert out["registered"] == 2
    assert reg["POP"]["origin"] == "app_popup" and reg["RUN"]["origin"] == "app_run"
    assert reg["POP"]["runtime"] == "desktop"
    # the broker learns the popup's URL later (frameNavigated): the pane follows
    Tabs.update = lambda self, task, tid, **kw: reg[tid].update(kw)
    bb.update_tab("POP", url="https://a.example/statement.pdf")
    asyncio.run(glue.sync_tick(Tabs(), noop, noop, noop))
    assert reg["POP"]["url"] == "https://a.example/statement.pdf", reg["POP"]
    Tabs.forget = lambda self, task, tid, why="": reg.pop(tid, None)
    for t in bb.release(lz["id"], "ok"):        # lease end: the broker closes both
        bb.tab_closed(t["id"], "lease_end")
    out2 = asyncio.run(glue.sync_tick(Tabs(), noop, noop, noop))
    assert out2["dropped"] == 2 and reg == {}, (out2, reg)
    _transcript("trial11b pane registration", rep, [
        f"pane list while the lease runs: {[('RUN', 'app_run'), ('POP', 'app_popup')]}",
        f"after lease end: dropped {out2['dropped']}, pane list now {sorted(reg)}"])


# ---------------------------------------------------------------------------------
# Retry limits: three failed steps -> stop + needs-you card.
# ---------------------------------------------------------------------------------

@pytest.mark.parametrize("rep", range(REPS))
def test_three_failed_steps_stop_with_a_needs_you_card(bb, rep):
    from neo.web import browser_broker_glue as glue
    posted = []
    rec = {"runtime": "desktop", "device_id": DEVICE, "url": "https://shop.example/cart"}
    cards = []
    for i in range(3):
        assert glue.step_gate(_turn_request(), 41, HARP, "TAB", {"action": "click"}) is None
        cards.append(glue.step_after(_turn_request(), 41, HARP, "TAB", {"action": "click"},
                                     500, {"ok": False}, rec, posted.append))
    assert cards[:2] == [None, None] and (cards[2] or {}).get("kind") == "stuck", cards
    assert posted and posted[0]["draft_id"].startswith("stuck-41-")
    g = glue.step_gate(_turn_request(), 41, HARP, "TAB", {"action": "click"})
    assert g and g[0] == 409 and g[1]["error"] == "needs_human"
    _transcript("3 failed steps", rep, [f"card: {posted[0]['title']} / {posted[0]['ask']}",
                                       f"4th step: {g[1]['why']}"])


# ---------------------------------------------------------------------------------
# Structural: no raw launch/connect in the repo outside the allowlist.
# ---------------------------------------------------------------------------------

ALLOW = {
    # the sandbox harness (connects only to the broker relay URL it is handed)
    "neo/domain/app_harness.py",
    # tests and test tooling launch their own loopback Chromium
    "neo/web/tests/", "tests/", "neo/channels/voice/tests/",
}


def test_no_new_raw_browser_entry_points_outside_the_known_set():
    """Every file that launches or connects a browser today is listed in
    KNOWN (domain modules not yet moved onto the broker, reported as not done);
    a NEW one fails here so it has to go through the broker or be added on
    purpose."""
    import re
    pat = re.compile(r"connect_over_cdp\(|connectOverCDP\(|chromium\.launch(?:_persistent_context)?\(")
    hits = set()
    for p in list((_REPO / "neo").rglob("*.py")) + list((_REPO / "tools").rglob("*.py")):
        rel = str(p.relative_to(_REPO))
        if any(rel.startswith(a) for a in ALLOW) or "/tests/" in rel or "test_" in p.name:
            continue
        try:
            if pat.search(p.read_text(errors="replace")):
                hits.add(rel)
        except OSError:
            continue
    known = set(json.loads((Path(__file__).parent / "browser_entry_points.json").read_text()))
    assert hits - known == set(), f"new raw browser entry point(s): {sorted(hits - known)}"


# ---------------------------------------------------------------------------------
# Trial 12: a mutation test per refusal. Each case switches ONE rule off and
# runs the trial that proves it; the trial must FAIL. A guard whose test still
# passes with the guard removed is not tested (feedback: mutation-test every
# guard).
# ---------------------------------------------------------------------------------

def _no_foreign_refusal(monkeypatch, m):
    orig = m.CdpPolicy._verdict

    def v(self, method, params, target, sid):
        why = orig(self, method, params, target, sid)
        return None if why and "not this thread's" in why else why
    monkeypatch.setattr(m.CdpPolicy, "_verdict", v)


def _no_popup_ownership(monkeypatch, m):
    orig = m.CdpPolicy._own

    def own(self, tid, url, popup, opener=None):
        if popup:
            return None
        return orig(self, tid, url, popup, opener)
    monkeypatch.setattr(m.CdpPolicy, "_own", own)


def _no_url_tracking(monkeypatch, m):
    orig = m.CdpPolicy.observe

    def obs(self, msg):
        if msg.get("method") in ("Page.frameNavigated", "Target.targetInfoChanged"):
            return None
        return orig(self, msg)
    monkeypatch.setattr(m.CdpPolicy, "observe", obs)


def _allow_minimize(monkeypatch, m):
    orig = m.CdpPolicy._verdict

    def v(self, method, params, target, sid):
        return None if method == "Browser.setWindowBounds" else orig(self, method, params, target, sid)
    monkeypatch.setattr(m.CdpPolicy, "_verdict", v)


def _guard_connect_blind(monkeypatch, m):
    import re
    from neo.core import browser_guard as g
    monkeypatch.setattr(g, "CONNECT", re.compile(r"(?!x)x"))


def _guard_off(monkeypatch, m):
    from neo.core import browser_guard as g
    monkeypatch.setattr(g, "evaluate", lambda *a, **k: None)


def _sync_registers_nothing(monkeypatch, m):
    monkeypatch.setattr(m, "open_tabs", lambda *a, **k: [])


MUTATIONS = [
    # (rule switched off, the trial that must then fail, fixture, mutation)
    ("foreign-tab CDP refusal", "test_trial9_the_4217_hijack_replayed_on_the_humans_tab_is_refused",
     "world", _no_foreign_refusal),
    ("createTarget cap", "test_trial4_eighteen_window_pile_up_is_bounded", "world",
     lambda mp, m: mp.setattr(m.CdpPolicy, "_live_owned", lambda self: 0)),
    ("popup registration", "test_trial1_popup_registered_not_minimized_closed_at_lease_end",
     "world", _no_popup_ownership),
    ("minimize refusal", "test_trial1_popup_registered_not_minimized_closed_at_lease_end", "world",
     _allow_minimize),
    ("lease-end close", "test_trial1c_a_run_that_dies_leaves_no_tab_behind",
     "world", lambda mp, m: mp.setattr(m, "close_targets", lambda *a, **k: [])),
    ("tab URL tracking", "test_trial11_a_clicked_link_is_the_threads_and_the_next_step_targets_it",
     "world", _no_url_tracking),
    ("60-min script block", "test_trial2_a_second_script_after_a_failure_is_refused", "world",
     lambda mp, m: mp.setattr(m, "record_script_result", lambda *a, **k: None)),
    ("signed-in tab reload/goto", "test_trial3_restart_and_reload_on_a_signed_in_tab_need_a_tap",
     "bb", lambda mp, m: mp.setattr(m, "protected_act", lambda *a, **k: None)),
    ("device restart from a turn", "test_trial3_restart_and_reload_on_a_signed_in_tab_need_a_tap",
     "bb", lambda mp, m: mp.setattr(m, "device_command_refusal", lambda *a, **k: None)),
    ("3-strikes stop", "test_three_failed_steps_stop_with_a_needs_you_card", "bb",
     lambda mp, m: mp.setattr(m, "step_allowed", lambda *a, **k: None)),
    ("needs-you card", "test_three_failed_steps_stop_with_a_needs_you_card", "bb",
     lambda mp, m: mp.setattr(m, "step_result", lambda *a, **k: False)),
    ("human-input spare", "test_trial10_idle_close_spares_a_human_tab", "bb",
     lambda mp, m: mp.setattr(m, "_human_recent", lambda t, now: False)),
    ("15-min idle close", "test_trial4b_idle_and_memory_pressure_close_is_bounded", "bb",
     lambda mp, m: mp.setattr(m, "IDLE_SECS", 10 ** 9)),
    ("1-day review lifetime", "test_trial10_idle_close_spares_a_human_tab", "bb",
     lambda mp, m: mp.setattr(m, "REVIEW_SECS", m.IDLE_SECS)),
    ("lease-end tab list", "test_trial4b_idle_and_memory_pressure_close_is_bounded", "bb",
     lambda mp, m: mp.setattr(m, "release", lambda *a, **k: [])),
    ("pane registration (sync_tick)", "test_trial11b_the_pane_registers_every_broker_tab", "bb",
     _sync_registers_nothing),
    ("hook: CDP connect pattern", "test_trial5_raw_browser_from_bash_is_refused_and_the_broker_path_is_not",
     "tmp_path", _guard_connect_blind),
    ("hook: evaluate", "test_trial5_raw_browser_from_bash_is_refused_and_the_broker_path_is_not",
     "tmp_path", _guard_off),
    ("hook: callback", "test_trial5b_the_hook_is_wired_on_every_turn", None,
     lambda mp, m: mp.setattr(__import__("neo.core.browser_guard", fromlist=["x"]),
                              "hook_callback", lambda ws: (lambda *a: _async_empty()))),
]


async def _async_empty():
    return {}


_WORLD_TRIALS = {"test_trial1c_a_run_that_dies_leaves_no_tab_behind","test_trial9_the_4217_hijack_replayed_on_the_humans_tab_is_refused",
                 "test_trial4_eighteen_window_pile_up_is_bounded",
                 "test_trial1_popup_registered_not_minimized_closed_at_lease_end",
                 "test_trial11_a_clicked_link_is_the_threads_and_the_next_step_targets_it",
                 "test_trial2_a_second_script_after_a_failure_is_refused"}


@pytest.mark.parametrize("rule,trial,fixture,mutate", MUTATIONS, ids=[m[0] for m in MUTATIONS])
def test_trial12_each_refusal_has_a_test_that_fails_without_it(rule, trial, fixture, mutate,
                                                                request, monkeypatch):
    if trial in _WORLD_TRIALS and not EXE:
        pytest.skip("needs local chromium")
    import neo.domain.browser_broker as m
    arg = request.getfixturevalue(fixture) if fixture else None
    mutate(monkeypatch, m)
    fn = globals()[trial]
    ev = os.environ.pop("OBP_EVIDENCE", None)      # a mutated run is not evidence of a pass
    try:
        with pytest.raises(AssertionError) as ei:
            fn(arg, 0) if fixture else fn(0)
    finally:
        if ev is not None:
            os.environ["OBP_EVIDENCE"] = ev
    first = str(ei.value).splitlines()[0][:200] if str(ei.value) else "AssertionError"
    _transcript(f"trial12 mutation: {rule} OFF", 0, [f"{trial} -> FAILED as it must: {first}"])


# ---------------------------------------------------------------------------------
# E2E as a pane user: the REAL web app (create_app, uvicorn on loopback), a
# Playwright browser signed in as the requester, a live leased app run on the
# fake device. The pane user sees the run's page AND its popup in the pane's
# tab list while the lease runs, switches to the popup, and after lease end
# sees both gone (and the device back to just the human's tab).
# ---------------------------------------------------------------------------------

HOLDING_WALKER = '''
def run(app):
    import os, time
    app.page.goto(app.params["base"] + "/walker.html")
    with app.context.expect_page() as pi:
        app.page.click("#pdf")
    pi.value.wait_for_load_state()
    end = time.time() + 90
    while time.time() < end and not os.path.exists(app.params["flag"]):
        time.sleep(0.2)
    return {"held": os.path.exists(app.params["flag"])}
'''


class _E2EOAuth:
    def create_client(self, name):
        async def authorize_access_token(request):
            return {"userinfo": {"email": HARP, "name": "harp"}}
        return SimpleNamespace(authorize_access_token=authorize_access_token)


@needs_chromium
def test_e2e_pane_user_sees_every_lease_tab_switches_and_sees_them_close(world, tmp_path, monkeypatch):
    pytest.importorskip("authlib")
    import socket
    import threading
    import uvicorn
    from playwright.sync_api import sync_playwright
    for k, v in {"VULCAN_MULTI_USER": "1", "VULCAN_ALLOWED_EMAILS": HARP,
                 "VULCAN_SESSION_SECRET": "e2e-secret", "VULCAN_PUBLIC_URL": "https://neo.example.test",
                 "GOOGLE_CLIENT_ID": "g", "GOOGLE_CLIENT_SECRET": "g"}.items():
        monkeypatch.setenv(k, v)
    import neo.web.app as vapp
    from neo.web import pane_tabs
    pane_tabs.clear()
    a = vapp.create_app()
    a.state.oauth = _E2EOAuth()
    now = int(time.time())
    task, _ = a.state.store.get_or_create_task(
        thread_ts=f"e2e-{now}", session_uuid="s", conversation_id="c", local_task_id="1",
        user_message="statements", now=now, task_kind="dm_claude", owner_email=HARP)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(a, host="127.0.0.1", port=port, log_level="warning",
                                           lifespan="off"))
    st = threading.Thread(target=server.run, daemon=True)
    st.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    flag = tmp_path / "release.flag"
    box: dict = {}
    runner = threading.Thread(target=lambda: box.setdefault(
        "res", world.run(HOLDING_WALKER, task=task, params={"flag": str(flag)})), daemon=True)
    log: list[str] = []
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(executable_path=EXE, headless=True)   # the PANE USER's own browser
            ctx = b.new_context()
            r = ctx.request.get(f"{base}/auth/google/callback?code=x", max_redirects=0)
            log.append(f"sign in as {HARP}: HTTP {r.status}")
            assert r.status in (302, 303, 307), r.text()
            cookie = "; ".join(f"{c['name']}={c['value']}" for c in ctx.cookies())
            hdr = {"Cookie": cookie}     # the session cookie is Secure; this is plain loopback http

            def pane():
                rr = ctx.request.get(f"{base}/api/browser-pane/{task}", headers=hdr)
                assert rr.status == 200, rr.text()
                j = rr.json()
                return j, (j.get("tabs") or []) + (j.get("other_tabs") or [])
            runner.start()
            tabs: list = []
            for _ in range(150):
                j, tabs = pane()
                if len(tabs) >= 2 and all(t.get("url") for t in tabs):
                    break
                time.sleep(0.2)
            urls = sorted(t["url"].rsplit("/", 1)[-1] for t in tabs)
            log.append(f"GET /api/browser-pane/{task} while the run holds its lease: "
                       f"{[(t['id'][:8], t.get('origin'), t['url'].rsplit('/', 1)[-1]) for t in tabs]}")
            assert urls == ["statement.html", "walker.html"], tabs
            assert {t.get("origin") for t in tabs} == {"app_run", "app_popup"}
            pop = [t for t in tabs if t.get("origin") == "app_popup"][0]
            bk = ctx.request.get(f"{base}/api/browser-broker/{task}", headers=hdr).json()
            log.append(f"GET /api/browser-broker/{task}: "
                       f"{[(t['id'][:8], 'popup' if t['popup'] else 'tab', t['surface']) for t in bk['tabs']]}")
            assert len(bk["tabs"]) == 2
            sw = ctx.request.post(f"{base}/api/browser-pane/{task}/tabs/{pop['id']}/switch", headers=hdr)
            log.append(f"POST .../tabs/{pop['id'][:8]}/switch (the popup): HTTP {sw.status} {sw.json()}")
            assert sw.status == 200 and sw.json().get("ok"), sw.text()
            j, _t = pane()
            cur = [t for t in _t if t.get("active")] or [t for t in _t if t["id"] == j.get("tab_id")]
            log.append(f"pane after switch: tab_id={str(j.get('tab_id'))[:8]} "
                       f"active={[t['id'][:8] for t in cur]}")
            assert pane_tabs.current_id(task, HARP) == pop["id"]
            flag.write_text("go")
            runner.join(120)
            res = box["res"]
            log.append(f"run finished: ok={res.ok} result={res.result}")
            assert res.ok, res.error
            j, tabs = pane()
            log.append(f"GET /api/browser-pane/{task} after lease end: tabs={tabs} "
                       f"tab_gone={j.get('tab_gone')}")
            assert tabs == [], tabs
            left = [pg["url"].rsplit("/", 1)[-1] for pg in world.device.pages()]
            log.append(f"device pages after lease end: {left}")
            assert [pg["targetId"] for pg in world.device.pages()] == [world.device.human_tab]
            b.close()
    finally:
        if not flag.exists():
            flag.write_text("stop")
        server.should_exit = True
        st.join(10)
        pane_tabs.clear()
    _transcript("E2E pane user (real web app + Playwright)", 0, log)
