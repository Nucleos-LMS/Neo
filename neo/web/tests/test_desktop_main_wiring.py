"""desktop/main.js itself, run whole with stand-ins for Electron and pairing: what a
changed server address, a server that moved and a sign-in's windows really do."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

DESKTOP = Path(__file__).resolve().parents[3] / "desktop"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node missing")
OLD, NEW = "https://neo.example.test", "https://neo.other.test"
SERVICE = "https://acme.example.com/authorize?state=S"

# Steps: open (neo://open), save {patch}, which <address>, link <url>, redirect <from> <to>,
# child <url> (the last window opens one), go <url> (the last window), may <page>.
RUN = """
const Module = require('module'); const { EventEmitter } = require('events');
const [steps, answer] = process.argv.slice(1).map(JSON.parse);
const windows = [], ipc = {}, asked = [], outside = [], paired = [], perms = {};
class Contents extends EventEmitter {
  constructor(url) { super(); this.url = url || ''; this.mainFrame = {}; }
  getURL() { return this.url; } isDestroyed() { return false; } send() {}
  setWindowOpenHandler(f) { this.open = f; }
}
class Win extends EventEmitter {
  constructor(opts, url) { super(); this.webContents = new Contents(url); this.title = (opts || {}).title;
    this.gone = false; windows.push(this); }
  isDestroyed() { return this.gone; } show() {} focus() {} hide() {} setTitle(t) { this.title = t; }
  setMenuBarVisibility() {} loadFile(f) { this.file = f; }
  loadURL(u) { const c = this.webContents; c.emit('did-start-navigation', { url: u, isMainFrame: true });
    c.url = u; c.emit('did-navigate', {}, u); return Promise.resolve(); }
  close() { if (!/stays/.test(this.webContents.url)) this.destroy(); } // a page may refuse to close
  destroy() { if (!this.gone) { this.gone = true; this.emit('closed'); } }
  static getAllWindows() { return windows.filter((w) => !w.gone); }
}
const app = Object.assign(new EventEmitter(), { isReady: () => true, whenReady: () => new Promise(() => {}),
  getPath: () => process.env.HOME, setPath() {}, getVersion: () => '0.0.0', quit() {}, exit() {},
  requestSingleInstanceLock: () => true, setAsDefaultProtocolClient() {}, isPackaged: false,
  getLoginItemSettings: () => ({}), setLoginItemSettings() {}, getAppPath: () => process.cwd() });
const electron = { app, BrowserWindow: Win, Tray: class {}, Menu: { buildFromTemplate: () => ({}), setApplicationMenu() {} },
  shell: { openExternal: (u) => { outside.push(u); return Promise.resolve(); }, showItemInFolder() {} },
  ipcMain: { handle: (n, f) => { ipc[n] = f; }, on() {} }, nativeImage: {}, systemPreferences: {}, desktopCapturer: {},
  powerSaveBlocker: {}, dialog: { showMessageBox: async (...a) => { asked.push(a.pop().message); return { response: answer }; } },
  session: { defaultSession: { setPermissionCheckHandler: (f) => { perms.check = f; }, setPermissionRequestHandler() {} } } };
const load = Module._load;
Module._load = function (name, ...rest) {
  if (name === 'electron') return electron;
  if (name === './pairing') return { ensurePaired: () => { paired.push(require('./config').load()); return () => {}; } };
  return load.call(this, name, ...rest);
};
// main.js as it is, plus a way for the test to open its two small windows.
const compile = Module.prototype._compile;
Module.prototype._compile = function (src, file) {
  if (file.endsWith('main.js')) src += ';module.exports = { createSettingsWindow, createWhichWindow };';
  return compile.call(this, src, file);
};
const { createSettingsWindow, createWhichWindow } = require('./main.js');
const last = () => windows.filter((w) => !w.gone && !w.file).pop();
// One of Neo's own small windows calls a command, as its page does.
const from = (file) => { const w = windows.filter((x) => !x.gone && (x.file || '').endsWith(file)).pop();
  return { sender: w.webContents, senderFrame: w.webContents.mainFrame }; };
const tick = () => new Promise((r) => setImmediate(r));
(async () => {
  let main; const got = [];
  for (const [what, a, b] of steps) {
    const c = last() && last().webContents;
    if (what === 'open') { app.emit('open-url', { preventDefault() {} }, 'neo://open'); main = last(); }
    else if (what === 'link') app.emit('open-url', { preventDefault() {} }, a);
    else if (what === 'save') { createSettingsWindow(); await ipc['config:save'](from('settings.html'), a); }
    else if (what === 'which') { createWhichWindow(); await ipc['which:connect'](from('which.html'), a); }
    else if (what === 'stranger') {         // the page of a website, a frame, a page that is no window
      createSettingsWindow(); createWhichWindow();
      const own = from('settings.html');
      for (const evt of [{}, { sender: main.webContents, senderFrame: main.webContents.mainFrame },
        { sender: own.sender, senderFrame: {} }]) {
        for (const [name, arg] of [['config:save', { serverBase: a }], ['which:connect', a]]) {
          try { await ipc[name](evt, arg); got.push('done'); } catch (e) { got.push(e.message); } } } }
    else if (what === 'redirect') { const m = main.webContents;
      m.emit('did-start-navigation', { url: a, isMainFrame: true });
      m.emit('did-redirect-navigation', { url: b, isMainFrame: true, preventDefault() {} });
      if (!m.url.startsWith('data:')) m.url = b; }
    else if (what === 'child') { const act = c.open({ url: a }).action; got.push(act);
      if (act === 'allow') c.emit('did-create-window', new Win({}, a)); }
    else if (what === 'go') { let ok = true; c.emit('will-navigate', { preventDefault: () => { ok = false; } }, a);
      if (ok) { c.url = a; c.emit('did-navigate', {}, a); } got.push(ok); }
    await tick(); await tick();
  }
  const cfg = require('./config').load();
  console.log(JSON.stringify({ got, asked, outside, server: cfg.serverBase, secret: cfg.secret || '',
    pairedWith: paired.map((p) => [p.serverBase, p.secret || '']),
    main: main && !main.gone ? main.webContents.url : null, title: main && main.title,
    open: windows.filter((w) => !w.gone && !w.file).length }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""


@pytest.fixture
def run(tmp_path):
    def go(*steps, saved=OLD, secret="old-token", answer=0):
        home = tmp_path / ".neo-desktop"
        home.mkdir(exist_ok=True)
        (home / "config.json").write_text(json.dumps({"serverBase": saved, "secret": secret}))
        out = subprocess.run(["node", "-e", RUN, json.dumps(steps), json.dumps(answer)], cwd=DESKTOP,
                             capture_output=True, text=True, timeout=60,
                             env={"HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
                                  "PATH": str(Path(shutil.which("node")).parent)})
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout.strip().splitlines()[-1])
    return go


CHANGES = {"settings": ["save", {"serverBase": NEW + "/"}], "which": ["which", NEW],
           "link": ["link", f"neo://connect?server={NEW}"]}


@pytest.mark.parametrize("how", CHANGES)
def test_another_server_gets_nothing_of_the_old_one(run, how):
    r = run(["open"], CHANGES[how], ["go", f"{OLD}/app/tasks"])
    assert (r["server"], r["secret"], r["title"]) == (NEW, "", "Neo \u2014 neo.other.test")
    assert r["pairedWith"] == [[NEW, ""]]
    # the old server is a website like any other now
    assert (r["got"], r["outside"], r["main"]) == ([False], [f"{OLD}/app/tasks"], f"{NEW}/app/")


def test_only_neos_own_small_windows_change_the_server(run):
    r = run(["open"], ["stranger", NEW])
    assert r["got"] == ["Not allowed from this window."] * 6
    assert (r["server"], r["secret"], r["pairedWith"]) == (OLD, "old-token", [])


def test_a_password_typed_with_the_new_address_is_kept(run):
    r = run(["open"], ["save", {"serverBase": NEW, "secret": "typed"}])
    assert (r["server"], r["secret"], r["pairedWith"]) == (NEW, "typed", [[NEW, "typed"]])


def test_saving_other_settings_leaves_the_server_alone(run):
    r = run(["open"], ["go", f"{OLD}/app/settings"], ["save", {"serverBase": OLD, "autoUpdate": False}])
    assert (r["server"], r["secret"], r["pairedWith"]) == (OLD, "old-token", [])
    assert r["main"] == f"{OLD}/app/settings"
    assert run(["open"], ["save", {"serverBase": "http://neo.other.test"}])["server"] == OLD


def test_the_rename_of_the_same_server_keeps_the_pairing(run):
    r = run(["open"], ["save", {"serverBase": OLD}], saved="https://echo.example.test")
    assert (r["server"], r["secret"], r["main"]) == (OLD, "old-token", f"{OLD}/app/")


@pytest.mark.parametrize("how", CHANGES)
def test_the_old_servers_windows_close_with_it(run, how):
    r = run(["open"], ["child", f"{OLD}/app/x"], ["child", f"{OLD}/app/stays"], CHANGES[how])
    assert (r["got"], r["open"], r["main"]) == (["allow", "allow"], 1, f"{NEW}/app/")


@pytest.mark.parametrize("answer", [0, 1])
def test_a_moved_server_shows_nothing_before_the_answer(run, answer):
    r = run(["open"], ["redirect", f"{OLD}/app/", f"{NEW}/app/"], answer=answer)
    assert r["asked"] == ["Connect Neo to neo.other.test?"]
    if answer == 0:
        assert (r["server"], r["secret"], r["main"]) == (NEW, "", f"{NEW}/app/")
    else:
        assert (r["server"], r["secret"]) == (OLD, "old-token")
        assert r["main"].startswith("data:text/html")


def test_a_window_the_app_opens_follows_the_rules(run):
    r = run(["open"], ["go", "https://news.example.org/"], ["child", "about:blank"], ["go", SERVICE],
            ["go", "https://id.example.net/"])
    assert (r["got"], r["outside"]) == ([False, "allow", True, True], ["https://news.example.org/"])
