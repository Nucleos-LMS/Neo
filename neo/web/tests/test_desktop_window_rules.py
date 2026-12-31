"""desktop/window_rules.js: a sign-in stays in the Mac and Windows app's window
until the service sends it back; other links open in the system browser."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

DESKTOP = Path(__file__).resolve().parents[3] / "desktop"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node missing")
NEO, PAGE = "https://neo.example.test", "https://neo.example.test/app/integrations"
SERVICE = "https://acme.example.com/authorize?state=S"
JS = """const r = require(process.argv[1]); const t = new Set([process.argv[2]]);
console.log(JSON.stringify(JSON.parse(process.argv[3]).map(([f, u, c, , away]) => r[f](u, c, t, away || 0))))"""

CASES = [
    # a step of a sign-in under way, at any service
    ("staysInside", "https://acme.example.com/allow", SERVICE, True),
    ("staysInside", "https://id.other.example.net/login", SERVICE, True),
    ("staysInside", f"{NEO}/auth/acme/callback?code=C&state=S", SERVICE, True),
    ("opensInside", "https://id.other.example.net/popup", SERVICE, True),
    # Neo's own pages, and the pages the login form posts to
    ("staysInside", f"{NEO}/auth/acme/start", PAGE, True),
    ("staysInside", "https://login.microsoftonline.com/x", PAGE, True),
    # the empty window a connect screen opens in the tap
    ("opensInside", "about:blank", PAGE, True),
    ("opensInside", "about:blank", SERVICE, False),
    # a link on a Neo page goes to the system browser
    ("staysInside", "https://news.example.org/", PAGE, False),
    ("opensInside", "https://news.example.org/", PAGE, False),
    # nothing but https is let through because of a sign-in
    ("staysInside", "http://acme.example.com/", SERVICE, False),
    ("staysInside", "file:///etc/hosts", SERVICE, False),
    ("staysInside", "https://news.example.org/", "data:text/html,x", False),
    ("staysInside", "not a url", SERVICE, False),
    # a page that is not Neo's does not turn the window into a browser
    ("staysInside", "https://acme.example.com/allow", SERVICE, True, 14 * 60_000),
    ("staysInside", "https://acme.example.com/allow", SERVICE, False, 15 * 60_000),
    ("opensInside", "https://acme.example.com/popup", SERVICE, False, 15 * 60_000),
    ("staysInside", f"{NEO}/auth/acme/callback?code=C&state=S", SERVICE, True, 60 * 60_000),
]


def test_window_rules():
    out = subprocess.run(["node", "-e", JS, str(DESKTOP / "window_rules.js"), NEO,
                          json.dumps(CASES)],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert [c for c, g in zip(CASES, got) if g != c[3]] == []


def test_the_clock_starts_when_the_window_leaves_neo():
    js = """const r = require(process.argv[1]); const t = new Set([process.argv[2]]);
    let at = null; console.log(JSON.stringify(JSON.parse(process.argv[3]).map(
      (u, i) => (at = r.leftNeo(u, t, at, i)))))"""
    out = subprocess.run(["node", "-e", js, str(DESKTOP / "window_rules.js"), NEO, json.dumps(
        [PAGE, SERVICE, "https://id.other.example.net/login", PAGE, SERVICE])],
        capture_output=True, text=True, timeout=30)
    assert json.loads(out.stdout) == [None, 1, 1, None, 4], out.stderr


def test_the_app_uses_and_ships_the_rules():
    main = (DESKTOP / "main.js").read_text()
    for use in ("windowRules.guard(mainWindow, {", "windowRules.movedServer(from, e.url, trustedOrigins)",
                "setPermissionRequestHandler(", "setPermissionCheckHandler(", "  wirePermissions();",
                "    trustedOrigins.clear();\n"):
        assert use in main, use
    assert "window_rules.js" in json.loads((DESKTOP / "package.json").read_text())["build"]["files"]


def _node(js, *args):
    out = subprocess.run(["node", "-e", js, str(DESKTOP / "window_rules.js"), *map(json.dumps, args)],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


MOVED = [
    (f"{NEO}/app/", "https://neo2.example.test/app/", "https://neo2.example.test"),
    (f"{NEO}/app/tasks/5", "https://neo2.example.test/app/tasks/5", "https://neo2.example.test"),
    # a sign-in's address, which a record's owner writes
    (f"{NEO}/auth/acme/start", "https://evil.example.com/app/x", ""),
    ("", "https://evil.example.com/app/x", ""),
    (SERVICE, "https://evil.example.com/app/", ""),
    (f"{NEO}/app/", "https://evil.example.com/application", ""),
    (f"{NEO}/app/", "http://neo2.example.test/app/", ""),
    (f"{NEO}/app/", "https://a:b@neo2.example.test/app/", ""),
    (f"{NEO}/app/", f"{NEO}/app/login", ""),
]


def test_only_neos_own_page_can_say_the_server_moved():
    js = """const r = require(process.argv[1]); const [neo, cases] = process.argv.slice(2).map(JSON.parse);
    console.log(JSON.stringify(cases.map(([a, u]) => r.movedServer(a, u, new Set([neo])))))"""
    assert _node(js, NEO, MOVED) == [c[2] for c in MOVED]


def test_a_new_address_is_asked_about_before_it_is_trusted():
    """The part of main.js between the redirect and the answer, run as it is."""
    main = (DESKTOP / "main.js").read_text()
    part = main[main.index("  let asked = '';"):main.index("  // Neo's own pages, and a sign-in")]
    js = """const windowRules = require(process.argv[1]);
    const server = require(process.argv[1].replace('window_rules', 'server'));
    const [part, runs] = process.argv.slice(2).map(JSON.parse);
    console.log(JSON.stringify(runs.map(([origin, start, ...hops]) => {
      const on = {}, links = [], adopted = [], trustedOrigins = new Set([origin]);
      const mainWindow = { webContents: { on: (n, f) => { on[n] = f; } }, loadURL: (u) => links.push(u) };
      new Function('mainWindow', 'windowRules', 'trustedOrigins', 'server', 'openDeepLink', 'SERVER_MOVED_PAGE', part)(
        mainWindow, windowRules, trustedOrigins,
        { renamedTwin: server.renamedTwin, adopt: (o) => adopted.push(o) }, (l) => links.push(l), 'data:moved');
      on['did-start-navigation']({ url: start, isMainFrame: true });
      hops.forEach((url) => on['did-redirect-navigation']({ url, isMainFrame: true }));
      return [links, adopted, trustedOrigins.size];
    })))"""
    old = "https://echo.example.test"
    assert _node(js, part, [
        [NEO, f"{NEO}/app/", "https://other.example.com/app/"],
        [old, f"{old}/app/", f"{NEO}/app/"],
        [NEO, f"{NEO}/auth/acme/start", "https://evil.example.com/app/x"],
        [NEO, f"{NEO}/app/apps/x", "https://app.example.com/go", "https://evil.example.com/app/"],
    ]) == [[["data:moved", "neo://connect?server=https%3A%2F%2Fother.example.com"], [], 1],
           [[], [NEO], 2], [[], [], 1], [[], [], 1]]


GUARD = """const r = require(process.argv[1]); const { EventEmitter } = require('events');
const [NEO, steps] = process.argv.slice(2).map(JSON.parse);
let now = 0; Date.now = () => now; const said = [];
const opts = { trusted: new Set([NEO]), openExternal: (u) => said.push('browser ' + u),
  over: (w, child) => said.push(child ? 'close' : 'home') };
function win(url) { const c = new EventEmitter(); c.url = url; c.getURL = () => c.url;
  c.setWindowOpenHandler = (f) => { c.open = f; }; return { webContents: c }; }
let w = win(NEO + '/app/'); r.guard(w, opts);
for (const [what, arg] of steps) { const c = w.webContents;
  if (what === 'wait') now += arg;
  else if (what === 'open') { const a = c.open({ url: arg }).action; said.push(a);
    if (a === 'allow') { w = win(arg === 'about:blank' ? '' : arg); c.emit('did-create-window', w); } }
  else { let ok = true; c.emit('will-navigate', { preventDefault: () => { ok = false; } }, arg);
    if (ok) { c.url = arg; c.emit('did-navigate', {}, arg); said.push('went'); } } }
console.log(JSON.stringify(said));"""


def test_a_window_neo_opens_follows_the_same_rules():
    news, late = "https://news.example.org/", 16 * 60_000
    # the empty window of a connect screen goes to its sign-in, then the clock runs
    assert _node(GUARD, NEO, [["open", "about:blank"], ["go", SERVICE], ["go", news], ["wait", late],
                              ["go", news]]) == ["allow", "went", "went", f"browser {news}", "close"]
    # one that shows Neo again sends other links to the system browser and stays
    assert _node(GUARD, NEO, [["open", f"{NEO}/auth/acme/start"], ["go", news]]) == [
        "allow", f"browser {news}"]
    # a window opened by a sign-in's window has them too
    assert _node(GUARD, NEO, [["open", "about:blank"], ["go", SERVICE], ["open", news], ["wait", late],
                              ["go", "https://more.example.org/"]]) == [
        "allow", "went", "allow", "browser https://more.example.org/", "close"]
    # and shares its fifteen minutes, however many windows it opens
    half = 8 * 60_000
    assert _node(GUARD, NEO, [["open", "about:blank"], ["go", SERVICE], ["wait", half], ["open", news],
                              ["wait", half], ["go", "https://more.example.org/"]]) == [
        "allow", "went", "allow", "browser https://more.example.org/", "close"]
    # but a second sign-in, after the window showed Neo again, has its own
    ms = "https://login.microsoftonline.com/x"
    assert _node(GUARD, NEO, [["go", ms], ["wait", half], ["open", news], ["go", PAGE], ["wait", half],
                              ["go", ms], ["go", news]]) == ["went", "allow", "went", "went", "went"]
    # an empty window is not a way to anything but https
    assert _node(GUARD, NEO, [["open", "about:blank"], ["go", "file:///etc/hosts"]]) == [
        "allow", "browser file:///etc/hosts"]


def test_only_neo_may_use_the_computer():
    asks = [("media", NEO, PAGE), ("notifications", NEO, PAGE), ("media", "https://app.example.net", PAGE),
            ("media", "file:///which.html", "file:///which.html"), ("fullscreen", SERVICE, SERVICE),
            ("media", SERVICE, SERVICE), ("display-capture", SERVICE, SERVICE),
            ("clipboard-read", SERVICE, SERVICE), ("geolocation", "", ""), ("openExternal", SERVICE, SERVICE),
            ("openExternal", "https://app.example.net", PAGE), ("openExternal", NEO, PAGE)]
    js = """const r = require(process.argv[1]); const [neo, asks] = process.argv.slice(2).map(JSON.parse);
    console.log(JSON.stringify(asks.map(([p, u, t]) => r.mayUse(p, u, t, new Set([neo])))))"""
    assert _node(js, NEO, asks) == ["yes"] * 5 + ["no"] * 4 + ["ask", "ask", "yes"]
