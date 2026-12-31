"""Desktop-Chrome values for the SERVER browser.

As measured, amazon.com from this box: the server's headless Chromium
got HTTP 202 with an empty body, announcing navigator.webdriver=true, a
"HeadlessChrome/149" UA *and* matching Client-Hints brands, zero plugins, no
window.chrome and a SwiftShader WebGL renderer. The same page over the desktop
bridge came back signed in, from a real Chrome 154 on an M5 Mac.

So these tests pin two things that are easy to get backwards:
  * the changed values are OPT-IN PER RECORD and reach only the server browser — a
    bridge run is the person's own Chrome, which already reports its true
    values;
  * the overrides live in ONE file. The sandbox gets them as data in run.json,
    because app_harness.py is the only part of the repo bind-mounted into it.
"""
from __future__ import annotations

import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[3]

from neo.domain import browser_stealth as st  # noqa: E402

ALEX = "alex@example.com"


# --- the payload itself --------------------------------------------------

@pytest.mark.parametrize("version,major", [
    ("149.0.7827.55", "149"),
    ("HeadlessChrome/149.0.7827.55", "149"),
    ("154.0.0.0", "154"),
    (None, "149"),          # a stale UA is survivable; a crashed run is not
    ("", "149"),
])
def test_the_major_version_is_read_from_whatever_playwright_reports(version, major):
    assert st.major_of(version) == major
    assert f"Chrome/{major}.0.0.0" in st.user_agent(version)


def test_nothing_the_browser_announces_still_says_headless():
    ua = st.user_agent("149.0.7827.55")
    assert "Headless" not in ua
    brands = [b["brand"] for b in st.ua_metadata("149.0.7827.55")["brands"]]
    assert brands and not any("Headless" in b for b in brands), brands
    # The UA string alone is not enough: Client Hints are a separate channel
    # and Chrome sends Sec-CH-UA on every request from them.
    assert "Google Chrome" in brands


def test_the_init_script_is_fully_rendered_and_covers_the_measured_tells():
    js = st.init_script("149.0.7827.55")
    assert "__WEBGL_VENDOR__" not in js and "__WEBGL_RENDERER__" not in js
    assert st.WEBGL_RENDERER in js, "the SwiftShader renderer is not replaced"
    for tell in ("webdriver", "window.chrome", "plugins", "languages",
                 "notifications", "hardwareConcurrency"):
        assert tell in js, f"the {tell} tell is not addressed"


def test_the_launch_args_turn_the_automation_flag_off_at_the_source():
    assert any("AutomationControlled" in a for a in st.LAUNCH_ARGS)


def test_the_payload_carries_everything_a_caller_that_cannot_import_us_needs():
    p = st.payload("149.0.7827.55")
    assert set(p) == {"args", "ua_template", "ua_metadata", "init_js"}
    assert "{major}" in p["ua_template"], "the sandbox's Chromium names its own version"
    assert json.loads(json.dumps(p)) == p, "it has to survive run.json"


@pytest.mark.parametrize("spec,want", [
    ({"stealth": True}, True),
    ({"stealth": False}, False),
    ({}, False),
    (None, False),
])
def test_stealth_is_a_record_field_not_a_code_path_per_app(spec, want):
    assert st.wanted(spec) is want


# --- the record ----------------------------------------------------------

@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("ECHO_APP_RUNS", str(tmp_path / "runs"))
    monkeypatch.setenv("NEO_HOME", str(_REPO))
    import importlib
    from neo.domain import app_automations
    from neo.domain import app_egress_proxy
    from neo.domain import app_runner
    from neo.domain import org_apps
    for m in (org_apps, app_automations, app_egress_proxy, app_runner):
        importlib.reload(m)
    monkeypatch.setattr(org_apps, "_is_super", lambda e: e == ALEX)
    monkeypatch.setattr(org_apps, "_is_org_member", lambda e: e == ALEX)
    monkeypatch.setattr(org_apps, "_role_of", lambda e: "member")
    org_apps.add_app({"slug": "shopco", "display_name": "ShopCo",
                      "kind": "browser_session", "identity_mode": "personal",
                      "login_url": "https://www.shopco.example/signin",
                      "stealth": True},
                     created_by=ALEX)
    return SimpleNamespace(org_apps=org_apps, store=app_automations,
                           runner=app_runner, pxy=app_egress_proxy, tmp=tmp_path)


def test_a_browser_session_record_may_declare_stealth(world):
    assert world.org_apps.get_spec("shopco")["stealth"] is True
    world.org_apps.update_app("shopco", {"stealth": False}, actor=ALEX)
    assert world.org_apps.get_spec("shopco")["stealth"] is False


def test_a_record_with_no_browser_cannot_ask_for_it(world):
    with pytest.raises(ValueError, match="stealth"):
        world.org_apps.add_app({"slug": "payapi", "display_name": "PayAPI",
                                "kind": "api_key", "identity_mode": "org",
                                "api_base_url": "https://api.pay.example/v1",
                                "stealth": True}, created_by=ALEX)


# --- what reaches the sandbox -------------------------------------------

def _runner_world(world, monkeypatch, *, bridge):
    """Run shopco's script through the runner with the sandbox faked out, and
    hand back the run.json the sandbox would have read."""
    from neo.core import connections, org_config
    org_config.ensure_table()           # as on every install: no script starts without Neo's settings
    world.store.set_automation("shopco", "def run(app):\n    return 1\n", actor=ALEX)
    tok = world.tmp / "tok.json"
    tok.write_text(json.dumps([{"name": "sid", "value": "s", "domain": ".shopco.example"}]))
    monkeypatch.setattr(connections, "credentials_for",
                        lambda *a, **k: SimpleNamespace(available=True, token_path=tok,
                                                        deny_reason=None))
    if bridge:
        world.org_apps.update_app("shopco", {"permissions": ["device_browser"]}, actor=ALEX)
        world.org_apps.grant_permission("shopco", "device_browser", actor=ALEX)
        monkeypatch.setattr(world.runner, "device_browser",
                            lambda *a, **k: {"ws": "ws://127.0.0.1:9/devtools/browser/x",
                                             "is_owner": True, "label": "A Mac",
                                             "host": "tunnel.example.com"})

        class _Relay:
            url = "ws://127.0.0.1:1234/x"

            def __enter__(self): return self

            def __exit__(self, *a): return False

        monkeypatch.setattr(world.pxy, "BridgeRelay", lambda *a, **k: _Relay())
    seen = {}

    def launch(argv):
        run_dir = Path([a for a in argv if a.startswith("BindPaths=")][0].split("=", 1)[1])
        seen["run"] = json.loads((run_dir / "run.json").read_text())
        seen["mode"] = stat.S_IMODE((run_dir / "run.json").stat().st_mode)
        (run_dir / "result.json").write_text(json.dumps(
            {"ok": True, "result": 1, "cards": [], "log": []}))
        return SimpleNamespace(returncode=0, stderr="")

    assert world.runner.run("shopco", requester=ALEX, task_number=4342, launcher=launch).ok
    return seen["run"]


def test_the_server_run_is_handed_the_evasions_as_data(world, monkeypatch):
    run = _runner_world(world, monkeypatch, bridge=False)
    assert run["bridge"] is None
    payload = run["stealth"]
    assert payload and payload["init_js"] and payload["args"]
    assert "Headless" not in json.dumps(payload["ua_metadata"])
    # ONE source of truth: what the sandbox gets is what the module produces.
    assert payload == st.payload()


def test_a_bridge_run_is_handed_nothing_because_that_chrome_is_real(world, monkeypatch):
    from neo.domain import browser_rule
    monkeypatch.setattr(browser_rule, "app_may_run", lambda *a, **k: None)
    run = _runner_world(world, monkeypatch, bridge=True)
    assert run["bridge"] is not None, "this run is on the requester's own machine"
    assert run["stealth"] is None, (
        "the person's own Chrome already reports its true values, so a bridge "
        "run must not change them")


def test_a_record_that_does_not_ask_gets_no_shims(world, monkeypatch):
    world.org_apps.update_app("shopco", {"stealth": False}, actor=ALEX)
    assert _runner_world(world, monkeypatch, bridge=False)["stealth"] is None


# --- against a real browser ---------------------------------------------

@pytest.fixture()
def localhost_page_url(tmp_path):
    """http://127.0.0.1 is a SECURE CONTEXT, which about:blank and data: URLs
    are not — and navigator.userAgentData only exists in one."""
    import http.server
    import threading
    (tmp_path / "index.html").write_text("<html><body>hi</body></html>")

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(tmp_path), **kw)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/index.html"
    srv.shutdown()


def test_a_real_headless_chromium_stops_announcing_itself(localhost_page_url):
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True, chromium_sandbox=False,
                                         args=["--disable-dev-shm-usage", *st.LAUNCH_ARGS])
        except Exception as exc:  # noqa: BLE001 — no browser bundle on this box
            pytest.skip(f"no chromium: {exc}")
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 900},
                                      locale="en-US",
                                      user_agent=st.user_agent(browser.version))
            st.apply(ctx, version=browser.version)
            page = ctx.new_page()
            page.goto(localhost_page_url, wait_until="domcontentloaded")
            got = page.evaluate("""() => ({
                webdriver: navigator.webdriver === undefined,
                ua: navigator.userAgent,
                brands: (navigator.userAgentData?.brands || []).map(b => b.brand),
                plugins: navigator.plugins.length,
                mimeTypes: navigator.mimeTypes.length,
                languages: navigator.languages,
                chrome: !!window.chrome,
                cores: navigator.hardwareConcurrency,
                webgl: (() => { const gl = document.createElement('canvas').getContext('webgl');
                    return gl.getParameter(gl.getExtension('WEBGL_debug_renderer_info').UNMASKED_RENDERER_WEBGL); })(),
                masked: Object.getOwnPropertyDescriptor(Object.getPrototypeOf(navigator), 'plugins').get.toString(),
            })""")
        finally:
            browser.close()
    assert got["webdriver"], "navigator.webdriver is still there"
    assert "Headless" not in got["ua"]
    assert got["brands"] and not any("Headless" in b for b in got["brands"]), got["brands"]
    assert got["plugins"] == 5 and got["mimeTypes"] == 2, "real Chrome ships the PDF viewer set"
    assert got["languages"] == ["en-US", "en"], (
        "a q-value leaking out of acceptLanguage into navigator.languages is "
        "wrong")
    assert got["chrome"] and got["cores"] >= 4
    assert "SwiftShader" not in got["webgl"], got["webgl"]
    assert got["masked"] == "function () { [native code] }", (
        "a replaced getter must still report native code as its source")


# --- the control card (/browser-session/<slug>) --------------------------
#
# The streamed-browser page is the OTHER server-launched browser, and the one
# a human is sitting in front of when a step needs a person's click. Its desktop path is a real Chrome;
# its VPS fallback is the same headless Chromium the sandbox runs, so the same
# record field has to reach it. These pin the wiring, which is a two-hop
# carry (record -> browser_platforms -> PLATFORMS) that is easy to drop.

def test_the_record_flag_reaches_the_platform_table(world, monkeypatch):
    import importlib

    from neo.domain import social_browser as sb
    importlib.reload(sb)
    sb.bump_runtime_platforms()
    assert sb.PLATFORMS["shopco"]["stealth"] is True
    assert st.wanted(sb.PLATFORMS["shopco"])

    world.org_apps.update_app("shopco", {"stealth": False}, actor=ALEX)
    sb.bump_runtime_platforms()
    assert st.wanted(sb.PLATFORMS["shopco"]) is False


def test_a_built_in_platform_asks_for_nothing(world):
    from neo.domain import social_browser as sb
    # LinkedIn's refusal was about the address, not navigator.webdriver,
    # so the committed rows change nothing unless someone opts one in by hand.
    for name, row in sb._STATIC_PLATFORMS.items():
        assert not st.wanted(row), f"{name} silently got stealth"


def test_the_async_twin_arms_the_same_browser(localhost_page_url):
    """apply_async exists only because the streamed browser is async. It must
    land the SAME overrides — including the Client-Hints half, which is the
    one that silently stays "HeadlessChrome" when the CDP session is detached
    or attached too late."""
    import asyncio

    aio = pytest.importorskip("playwright.async_api")

    async def go():
        async with aio.async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(
                    headless=True, chromium_sandbox=False,
                    args=["--disable-dev-shm-usage", *st.LAUNCH_ARGS])
            except Exception as exc:  # noqa: BLE001 — no browser bundle here
                pytest.skip(f"no chromium: {exc}")
            try:
                ctx = await browser.new_context(
                    viewport={"width": 1280, "height": 900}, locale="en-US",
                    user_agent=st.user_agent(browser.version))
                await st.apply_async(ctx, version=browser.version)
                page = await ctx.new_page()   # wrapped: armed before any goto
                await page.goto(localhost_page_url, wait_until="domcontentloaded")
                return await page.evaluate("""() => ({
                    webdriver: navigator.webdriver === undefined,
                    ua: navigator.userAgent,
                    brands: (navigator.userAgentData?.brands || []).map(b => b.brand),
                    plugins: navigator.plugins.length,
                    chrome: !!window.chrome,
                })""")
            finally:
                await browser.close()

    got = asyncio.new_event_loop().run_until_complete(go())
    assert got["webdriver"] and got["chrome"] and got["plugins"] == 5
    assert "Headless" not in got["ua"]
    assert got["brands"] and not any("Headless" in b for b in got["brands"]), got["brands"]


# App runs need the dedicated sandbox user; CI has none.
pytestmark = pytest.mark.usefixtures("sandbox_user")
