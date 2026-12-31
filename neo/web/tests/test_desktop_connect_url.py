"""neo://connect?server=<origin> and the "Which Neo?" first launch.

The web app's Settings -> Desktop app pane links to neo://connect?server=<its
own origin> so a person never types a hostname. Any web page can try to open
a neo:// URL, so the link is a request: https only, nothing written until the
person confirms, and moving to a different server drops the old device token.

These drive the REAL desktop/deeplink.js + desktop/config.js under node with
HOME pointed at a temp dir (config.js writes ~/.neo-desktop/config.json).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
DESKTOP = REPO / "desktop"
DEEPLINK_JS = DESKTOP / "deeplink.js"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None or not DEEPLINK_JS.exists(),
    reason="node (or desktop/deeplink.js) not available",
)


def _node(script: str, home: Path) -> dict:
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
    p = subprocess.run(["node", "-e", script], cwd=str(DESKTOP), env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout.strip().splitlines()[-1])


def _parse(url: str, tmp_path: Path) -> dict:
    return _node(
        "const d=require('./deeplink');"
        f"console.log(JSON.stringify(d.parseConnectUrl({json.dumps(url)})));",
        tmp_path)


def _cfg(home: Path) -> dict:
    p = home / ".neo-desktop" / "config.json"
    return json.loads(p.read_text()) if p.exists() else {}


def _seed(home: Path, **vals) -> None:
    d = home / ".neo-desktop"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text(json.dumps(vals))


def _connect(url: str, home: Path, answer: str = "true") -> dict:
    return _node(
        "const d=require('./deeplink'); const config=require('./config');"
        "const server=require('./server'); const asked=[];"
        f"d.handleConnectUrl({json.dumps(url)}, {{config, normalize: server.normalize,"
        f" confirm: async (q) => {{ asked.push(q); return {answer}; }}}})"
        ".then(r => console.log(JSON.stringify({r, asked})));",
        home)


# ------------------------------------------------------------ URL validation

def test_https_server_is_accepted(tmp_path):
    r = _parse("neo://connect?server=https://neo.example.org", tmp_path)
    assert r == {"ok": True, "origin": "https://neo.example.org", "host": "neo.example.org"}
    # path, query and trailing slash on the server collapse to its origin
    r = _parse("neo://connect?server=https%3A%2F%2Fneo.example.org%3A8443%2Fapp%2F", tmp_path)
    assert r["ok"] and r["origin"] == "https://neo.example.org:8443"
    # neo:connect?... (no //) is the same action
    assert _parse("neo:connect?server=https://neo.example.org", tmp_path)["ok"]


@pytest.mark.parametrize("url", [
    "neo://connect?server=http://neo.example.org",          # not https
    "neo://connect?server=http://127.0.0.1:8443",           # not even loopback
    "neo://connect?server=javascript:alert(1)",
    "neo://connect?server=file:///etc/passwd",
    "neo://connect?server=https://user:pw@neo.example.org",  # carries a login
    "neo://connect",                                          # no server
    "neo://connect?server=",
    "neo://connect?server=not a url",
    "neo://pair?server=https://neo.example.org",              # unknown action
    "https://neo.example.org",                                # not neo://
    "echo://connect?server=https://neo.example.org",
    "",
])
def test_bad_links_are_refused(url, tmp_path):
    r = _parse(url, tmp_path)
    assert r["ok"] is False and r["reason"]


def test_find_deep_link_in_argv(tmp_path):
    r = _node(
        "const d=require('./deeplink');"
        "console.log(JSON.stringify(["
        "d.findDeepLink(['/app/Neo','--flag','neo://connect?server=https://a.example']),"
        "d.findDeepLink(['/app/Neo','--hidden']), d.findDeepLink(undefined)]));",
        tmp_path)
    assert r == ["neo://connect?server=https://a.example", None, None]


# ------------------------------------------------------------- config write

def test_nothing_is_written_without_confirmation(tmp_path):
    _seed(tmp_path, serverBase="https://old.example.com", secret="tok-old")
    out = _connect("neo://connect?server=https://neo.example.org", tmp_path, answer="false")
    assert out["r"] == {"ok": False, "reason": "declined"}
    assert out["asked"] == [{"host": "neo.example.org", "origin": "https://neo.example.org",
                             "currentHost": "old.example.com"}]
    cfg = _cfg(tmp_path)
    assert cfg["serverBase"] == "https://old.example.com" and cfg["secret"] == "tok-old"
    # anything but a literal true is a no (a truthy string, undefined)
    out = _connect("neo://connect?server=https://neo.example.org", tmp_path, answer="'yes'")
    assert out["r"]["ok"] is False and _cfg(tmp_path)["serverBase"] == "https://old.example.com"


def test_a_refused_link_never_asks(tmp_path):
    _seed(tmp_path, serverBase="https://old.example.com", secret="tok-old")
    out = _connect("neo://connect?server=http://evil.example", tmp_path)
    assert out["r"]["ok"] is False and out["asked"] == []
    assert _cfg(tmp_path)["serverBase"] == "https://old.example.com"


def test_confirmed_link_overrides_a_stale_server_and_drops_its_token(tmp_path):
    _seed(tmp_path, serverBase="https://old.example.com", secret="tok-old")
    out = _connect("neo://connect?server=https://neo.example.org/app/", tmp_path)
    assert out["r"] == {"ok": True, "origin": "https://neo.example.org",
                        "host": "neo.example.org", "changed": True}
    cfg = _cfg(tmp_path)
    assert cfg["serverBase"] == "https://neo.example.org"
    assert cfg["secret"] == ""       # re-pair with the new server


def test_same_server_keeps_the_pairing(tmp_path):
    _seed(tmp_path, serverBase="https://neo.example.org", secret="tok-keep")
    out = _connect("neo://connect?server=https://neo.example.org", tmp_path)
    assert out["r"]["ok"] and out["r"]["changed"] is False
    assert _cfg(tmp_path)["secret"] == "tok-keep"


def test_first_launch_with_no_config(tmp_path):
    out = _connect("neo://connect?server=https://neo.example.org", tmp_path)
    assert out["asked"][0]["currentHost"] == ""
    assert out["r"]["changed"] is True
    assert _cfg(tmp_path)["serverBase"] == "https://neo.example.org"


def test_which_neo_typed_address(tmp_path):
    r = _node(
        "const d=require('./deeplink'); const config=require('./config');"
        "const server=require('./server'); const o={config, normalize: server.normalize};"
        "console.log(JSON.stringify([d.connectTyped('', o), d.connectTyped('ftp://x.example', o),"
        " d.connectTyped('https://neo.example.org/', o)]));",
        tmp_path)
    assert r[0]["ok"] is False and r[0]["error"]
    assert r[1]["ok"] is False
    assert r[2] == {"ok": True, "origin": "https://neo.example.org", "changed": True}
    assert _cfg(tmp_path)["serverBase"] == "https://neo.example.org"


def test_which_neo_accepts_an_address_typed_without_https():
    """The page's script adds https://, so the browser's own type="url" check
    must not refuse "neo.example.org" before that script runs."""
    html = (DESKTOP / "which.html").read_text()
    assert '<form id="f" novalidate>' in html


# ------------------------------------------------------------- wiring

def test_main_wires_the_protocol_and_the_which_window():
    src = (DESKTOP / "main.js").read_text()
    assert "require('./deeplink')" in src
    assert "app.on('open-url'" in src
    assert "setAsDefaultProtocolClient" in src
    assert "'second-instance'" in src
    assert "createWhichWindow()" in src and "which.html" in src
    assert "ipcMain.handle('which:connect'" in src
    assert "Connect Neo to ${host}?" in src
    # the first launch no longer opens Settings to type a host
    no_server = src.split("mainWindow.loadURL(NO_SERVER_PAGE);", 1)[1][:200]
    assert "createWhichWindow()" in no_server and "createSettingsWindow()" not in no_server


def test_new_files_ship_and_the_scheme_is_registered():
    pkg = json.loads((DESKTOP / "package.json").read_text())
    files = pkg["build"]["files"]
    for f in ("deeplink.js", "which.html", "which_preload.js"):
        assert f in files and (DESKTOP / f).exists()
    assert any("neo" in p.get("schemes", []) for p in pkg["build"]["protocols"])
    sh = (REPO / "tools" / "publish_desktop.sh").read_text()
    assert "--protocol=neo" in sh


def test_which_window_is_sandboxed_and_never_names_a_host():
    html = (DESKTOP / "which.html").read_text()
    assert "Content-Security-Policy" in html
    assert "nucleos" not in html.lower()
    pre = (DESKTOP / "which_preload.js").read_text()
    assert "contextBridge" in pre and "which:connect" in pre


# ------------------------------------------------- "Set up your own server"

HELP = "https://yourneo.ai/docs/self-host/"


def test_the_setup_link_opens_the_system_browser_and_never_this_window(tmp_path):
    """The real external_url.js: the fixed guide goes to the OS, and the
    window refuses every navigation and new window, whatever the address."""
    r = _node(
        "const x=require('./external_url'); const opened=[]; const on={}; let h;"
        "const shell={openExternal:(u)=>opened.push(u)};"
        "x.lockToOwnPage({setWindowOpenHandler:(f)=>{h=f}, on:(n,f)=>{on[n]=f}}, shell);"
        "const go=(u)=>{let p=false; on['will-navigate']({preventDefault:()=>{p=true}},u); return p};"
        f"x.openSetupHelp(shell); const first=opened.splice(0);"
        f"const help=[h({{url:{json.dumps(HELP)}}}).action, go({json.dumps(HELP)})]; const byHelp=opened.splice(0);"
        "const bad=['https://evil.example/','file:///etc/passwd','https://yourneo.ai/','https://yourneo.ai/docs/self-host/?x'];"
        "const other=bad.map(u=>[h({url:u}).action, go(u)]);"
        "console.log(JSON.stringify({first,help,byHelp,other,opened}));",
        tmp_path)
    assert r["first"] == [HELP]
    assert r["help"] == ["deny", True] and r["byHelp"] == [HELP, HELP]
    assert r["other"] == [["deny", True]] * 4
    assert r["opened"] == []


def test_the_setup_link_is_help_and_not_a_server_choice():
    src = (DESKTOP / "main.js").read_text()
    # The page passes nothing: main opens its own constant.
    assert "ipcMain.handle('which:setup-help', fromWindow(() => whichWindow, () => openSetupHelp(shell)));" in src
    pre = (DESKTOP / "which_preload.js").read_text()
    assert "setupHelp: () => ipcRenderer.invoke('which:setup-help')" in pre
    window = src.split("function createWhichWindow()", 1)[1].split("\n}\n", 1)[0]
    assert window.index("lockToOwnPage(whichWindow.webContents, shell)") < window.index("loadFile(")


def test_clicking_the_setup_link_stays_on_the_page():
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no browser here: {str(e)[:80]}")
        page = b.new_page(viewport={"width": 464, "height": 356})
        page.add_init_script(
            "window.calls=[]; window.neoWhich={connect:(a)=>{calls.push(['connect',a])},"
            "setupHelp:(...a)=>{calls.push(['help',a.length])}}")
        page.goto((DESKTOP / "which.html").as_uri())
        assert page.get_attribute("#setup-help", "href") == HELP
        page.click("#setup-help")
        assert page.evaluate("calls") == [["help", 0]]
        assert page.url.startswith("file:") and len(page.context.pages) == 1
        # Everything fits: the window cannot be resized.
        page.evaluate("document.getElementById('err').textContent='That address did not work.'")
        assert page.evaluate("document.documentElement.scrollHeight <= innerHeight")
        if os.environ.get("NEO_TEST_SHOTS"):
            page.screenshot(path=f"{os.environ['NEO_TEST_SHOTS']}/which-help.png")
        b.close()
