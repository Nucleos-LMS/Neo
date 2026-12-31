"""An app's browser script may not open, read or upload files of the computer the
person's Chrome runs on. First the policy alone, then a REAL Chromium
behind the relay, with a harmless file; what the script was sent is the proof."""
from __future__ import annotations

import json
import time

import pytest

from neo.core import public_urls
from neo.domain import app_egress_proxy as pxy, browser_broker as bb
from neo.web.tests import test_neo_guard_real_chromium as real
from neo.web.tests.test_neo_guard_real_chromium import (  # noqa: F401 (fixtures)
    ANN, CHROME, HELD, SHOP, Run, fresh, neo_is_the_stand_in, shop_tab, world)
from neo.web.tests.test_script_off_neo_pages import OUT, Chrome

chromium = pytest.mark.skipif(not CHROME, reason="chromium is not installed")
WORD = "harmless-marker-5e1f"
LOCAL = ["file:///etc/hosts", "FILE:///etc/hosts", "file:/etc/hosts", "file:etc", " fi\tle:///etc/hosts",
         "\x01file:///x", "file://localhost/etc/hosts", "file://server/share/x", "file:///C:/Users/x",
         "view-source:file:///etc/hosts", "view-source:VIEW-SOURCE:file:///x", "view-source: file:///x", "blob:file:///x",
         "filesystem:file:///temporary/x", "externalfile:x", "content://media/1",
         "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/file:///x.pdf"]
WEB = [OUT, "https://shop.example.net/file:///x", "https://shop.example.net/?u=file:///x", "about:blank",
       "data:text/html,file:///x", "view-source:" + OUT, "blob:https://shop.example.net/1",
       "http://file/", "https://file.example.net/", "chrome-extension://abc/profile:x"]


# ── the policy alone ────────────────────────────────────────────────────────

@pytest.mark.parametrize("url", LOCAL)
def test_no_spelling_of_a_file_opens(url):
    c = Chrome()
    sid = c.tab()
    assert c.refused("Target.createTarget", url=url)
    for method in ("Page.navigate", "Page.getResourceContent", "Fetch.continueRequest"):
        assert c.refused(method, sid, url=url, requestId="r", frameId="T1"), method


@pytest.mark.parametrize("url", WEB)
def test_web_addresses_are_no_files(url):
    c = Chrome()
    sid = c.tab()
    assert not c.refused("Page.navigate", sid, url=url) and not c.refused("Target.createTarget", url=url)


def test_which_addresses_are_files():
    assert [u for u in LOCAL if not public_urls.local_address(u)] == []
    assert [u for u in WEB if public_urls.local_address(u)] == []


@pytest.mark.parametrize("hand", ["", "tapped", "typed"])
def test_only_a_person_takes_a_tab_to_a_file(hand):
    c = Chrome()
    sid = c.tab()
    if hand:
        bb.note_human("T1", signed_in=hand == "typed")
    assert c.wants("T1", LOCAL[0]) == ["Fetch.continueRequest" if hand else "Fetch.failRequest"]
    assert not c.refused("Runtime.evaluate", sid, expression="1")      # the tab stays the script's


def test_a_tab_on_a_file_can_only_be_closed_or_sent_elsewhere():
    c = Chrome()
    sid = c.tab()
    c.go(sid, "T1", LOCAL[0])
    for m in ("Runtime.evaluate", "Runtime.callFunctionOn", "Page.captureScreenshot", "Page.printToPDF",
              "DOM.getDocument", "DOMSnapshot.captureSnapshot", "Accessibility.getFullAXTree",
              "Page.captureSnapshot", "Page.reload", "Input.insertText", "Page.startScreencast"):
        assert c.refused(m, sid, expression="1"), m
    assert c.refused("Page.navigate", sid, url=LOCAL[9])
    for m in ("Page.enable", "DOM.enable", "Runtime.enable", "Page.close"):
        assert not c.refused(m, sid), m
    c.ours.clear()
    assert not c.refused("Page.navigate", sid, url=OUT)
    c.go(sid, "T1", OUT)
    assert "Page.resetNavigationHistory" in [m["method"] for m in c.ours]  # no way back to it
    assert not c.refused("Runtime.evaluate", sid, expression="1")


def test_a_request_for_a_file_goes_on_untouched_or_is_dropped():
    """In the script's own tab, where it may hold requests back itself."""
    c = Chrome()
    sid = c.tab()
    assert not c.refused("Fetch.enable", sid)
    c.say("Fetch.requestPaused", sid=sid, requestId="f1", frameId="T1", request={"url": LOCAL[0]})
    for m, more in (("Fetch.getResponseBody", {}), ("Fetch.takeResponseBodyAsStream", {}),
                    ("Fetch.fulfillRequest", {"responseCode": 200}), ("Fetch.continueResponse", {}),
                    ("Fetch.continueRequest", {"url": OUT}), ("Fetch.continueRequest", {"postData": "eA=="})):
        assert c.refused(m, sid, requestId="f1", **more), m
    assert not c.refused("Fetch.continueRequest", sid, requestId="f1")
    # The same, for a request that is no file's: the refusals above were for the file.
    c.say("Fetch.requestPaused", sid=sid, requestId="f2", frameId="T1", request={"url": OUT})
    assert not c.refused("Fetch.getResponseBody", sid, requestId="f2")


def test_uploads_come_only_from_the_runs_own_files(tmp_path):
    c = Chrome()
    sid = c.tab()
    run, other = tmp_path / "run", tmp_path / "other.txt"
    (run / "files").mkdir(parents=True)
    other.write_text("x")
    (run / "link").symlink_to(other)
    (run / "a/b/c").mkdir(parents=True)
    (run / "deep").symlink_to(run / "a/b/c")            # here deep/../../.. is still in the folder
    ok = str(run / "files/a.pdf")
    drag = lambda f: {"type": "drop", "data": {"items": [], "files": f}}  # noqa: E731
    assert c.refused("DOM.setFileInputFiles", sid, files=[ok])             # no folder: nothing given
    c.p.files_dir = run
    assert not c.refused("DOM.setFileInputFiles", sid, files=[ok])
    assert not c.refused("DOM.setFileInputFiles", sid, files=[])
    assert not c.refused("Input.dispatchDragEvent", sid, **drag([ok]))
    assert not c.refused("Input.dispatchDragEvent", sid, **drag([]))
    for bad in ("/etc/hosts", f"{run}/../other.txt", f"{run}-2/x", f"{run}/link", "C:\\Users\\x", "~/x", "x",
                # What a person's Windows computer makes of it is not in the folder.
                f"{run}/..\\..\\..\\Users\\ann\\x", f"{run}\\..\\x", f"{run}/deep/../../../x"):
        assert c.refused("DOM.setFileInputFiles", sid, files=[ok, bad]), bad
        assert c.refused("Input.dispatchDragEvent", sid, **drag([bad])), bad


def test_a_script_names_no_folder_and_no_app_files():
    c = Chrome()
    sid = c.tab()
    for to in ("/tmp/playwright-artifacts-aB3xY9", ""):
        assert not c.refused("Browser.setDownloadBehavior", behavior="allowAndName", downloadPath=to), to
    name = "playwright-artifacts-aB3xY9"
    for to in ("/Users/ann/Library", "/tmp/playwright-artifacts-a/../../etc", "/x/playwright-artifacts-",
               f"/Users/ann/Desktop/{name}", f"/var/tmp/{name}", f"/tmp/x/{name}", f"/tmp/../etc/{name}",
               f"C:\\Temp\\{name}", f"tmp/{name}", f"//host/tmp/{name}", f"/tmp/{name}/", f"/tmp/{name}\n",
               f"/tmp/{name}Z", "/tmp/playwright-artifacts-aB3x", "/tmp/playwright-artifacts-aB3xYé"):
        assert c.refused("Browser.setDownloadBehavior", behavior="allow", downloadPath=to), to
        assert c.refused("Page.setDownloadBehavior", sid, behavior="allow", downloadPath=to), to
    assert c.refused("PWA.launchFilesInApp", files=["/x"]) and c.refused("Extensions.loadUnpacked", path="/x")


def test_no_sandbox_moves_the_temp_folder():
    """The rule above names /tmp because that is where a run's Playwright makes
    its folder. A sandbox that set TMPDIR would break every device run."""
    from pathlib import Path
    from neo.domain import app_runner
    argv = app_runner.unit_argv(run_dir=Path("/r"), unit="u", proxy_url="http://127.88.1.1:9",
                                kind="playwright-python", timeout_s=9, user="neo-apps")
    assert "PrivateTmp=yes" in argv
    launcher = (Path(app_runner.__file__).parents[2] / "tools/app_launcher_root.py").read_text()
    assert "BindPaths=%s/tmp:/tmp" in launcher
    for text in ("\n".join(argv), launcher):
        assert not [k for k in ("TMPDIR=", "TMP=", "TEMP=") if f"Environment={k}" in text]


# ── a real Chromium ─────────────────────────────────────────────────────────

@pytest.fixture
def note(tmp_path):
    d = tmp_path / "home"
    d.mkdir()
    (d / "note.txt").write_text(WORD)
    (d / "page.html").write_text(f"<title>{WORD}</title><p>{WORD}</p><iframe></iframe>")
    return d


def read_all(c, sid):
    """Every command that brings a page's content."""
    for m, p in (("Runtime.evaluate", {"expression": "document.documentElement.outerHTML", "returnByValue": True}),
                 ("DOM.getDocument", {"depth": -1, "pierce": True}), ("Page.captureSnapshot", {}),
                 ("Accessibility.getFullAXTree", {}), ("Page.getResourceTree", {}),
                 ("DOMSnapshot.captureSnapshot", {"computedStyles": []}), ("Page.captureScreenshot", {})):
        c.wait(c.fire(m, sid, **p), 3)


def leaked(r) -> bool:
    return WORD in "".join(c.text() for c in r.conns) + r.tee.seen.decode("latin-1")


def works(c, sid) -> bool:
    r = c.ask("Runtime.evaluate", sid, expression="location.host", returnByValue=True)
    return ((r.get("result") or {}).get("result") or {}).get("value") == SHOP


@chromium
def test_a_script_opens_no_file(world, note):  # noqa: F811
    f = f"{note}/note.txt"
    fresh(world)
    r = Run(world)
    c = r.connect()
    _, sid = shop_tab(c)
    for url in (f"file://{f}", f"FILE:{f}", f" fi\tle://{f}", f"view-source:file://{f}",
                f"file://localhost{f}", f"file://{note}/"):
        assert "error" in c.ask("Page.navigate", sid, url=url), url
        read_all(c, sid)
        made = c.ask("Target.createTarget", url=url)
        assert "error" in made, url
    c.ask("Fetch.enable", sid, patterns=[{"urlPattern": "*://*/next"}])
    c.fire("Page.navigate", sid, url=f"https://{SHOP}/next")
    e = c.event(lambda e: e["method"] == "Fetch.requestPaused")
    rid = e["params"]["requestId"]
    assert "error" in c.ask("Fetch.continueRequest", sid, requestId=rid, url=f"file://{f}")
    c.ask("Fetch.continueRequest", sid, requestId=rid)
    time.sleep(.3)
    assert works(c, sid) and not leaked(r) and "note.txt" not in "".join(
        m for m in c.got if '"name":"note.txt"' in m)
    r.end()


@chromium
@pytest.mark.parametrize("name", ["note.txt", "page.html", ""])
def test_a_persons_own_file_tab_is_theirs(world, note, name):  # noqa: F811
    fresh(world)
    r = Run(world)
    c = r.connect()
    before = world.out.ask("Target.createTarget", url="about:blank")["result"]["targetId"]
    ps, sid = world.out.session(before), c.session(before)
    c.ask("Network.enable", sid)
    # It cannot even hold back the requests of a person's own tab.
    assert "error" in c.ask("Fetch.enable", sid, patterns=[{"urlPattern": "file:*",
                                                            "requestStage": "Response"}])
    world.out.fire("Page.navigate", ps, url=f"file://{note}/{name}")
    time.sleep(.4)
    for x in [m["params"]["requestId"] for m in c.events if m["method"] == "Network.requestWillBeSent"]:
        c.ask("Network.getResponseBody", sid, requestId=x)
    read_all(c, sid)
    late = c.session(before)                                # a session made while it shows the file
    read_all(c, late)
    # The title is part of the list of tabs every script gets, so not page.html's.
    assert name == "page.html" or not leaked(r)
    assert f"<p>{WORD}" not in "".join(c.text() for c in r.conns).replace("\\u003C", "<")
    assert not [m for m in c.answers.values() if "documents" in json.dumps(m)[:200]]
    assert (WORD if name else "note.txt") in world.look(ps, "document.documentElement.outerHTML")
    r.end()
    assert before in world.tabs()                           # and it stays open


@chromium
def test_a_person_opens_a_file_in_the_scripts_tab(world, note):  # noqa: F811
    """Commands are under way all the time, so some meet the page as it comes."""
    fresh(world)
    r = Run(world)
    c = r.connect()
    tid, sid = shop_tab(c)
    ps = world.out.session(tid)
    bb.note_human(tid)
    js = "'GOT '+(document.body?document.body.innerText:'')"
    for turn in range(6):
        world.out.fire("Page.navigate", ps, url=f"file://{note}/note.txt")
        end = time.monotonic() + .5
        while time.monotonic() < end:
            for m, p in (("Runtime.evaluate", {"expression": js, "returnByValue": True}),
                         ("DOM.getDocument", {"depth": -1}), ("Page.captureSnapshot", {})):
                last = c.fire(m, sid, **p)
            c.wait(last, 2)
        assert world.look(ps, "document.body.innerText") == WORD, turn      # the person sees it
        assert "error" in c.ask("Page.reload", sid)
        assert "error" not in c.ask("Page.navigate", sid, url=f"https://{SHOP}/")
        time.sleep(.3)
        assert works(c, sid), turn                          # and the script goes on
        assert "root" in (c.ask("DOM.getDocument", sid).get("result") or {}), turn
        old = c.ask("Page.getNavigationHistory", sid)["result"]["entries"]
        assert not [e for e in old if e["url"].startswith("file")], turn
    assert not leaked(r)
    r.end()


@chromium
def test_an_ordinary_script_uploads_and_downloads(world, note, tmp_path):  # noqa: F811
    """With the library the scripts really use: no refusal anywhere."""
    from playwright.sync_api import Error, sync_playwright
    fresh(world)
    mine = tmp_path / "run/files"
    mine.mkdir(parents=True)
    (mine / "given.txt").write_text("given to the run")
    lease = bb.acquire(task=7, requester=ANN, surface="device", slug="shop", site=SHOP, device_id="mac-1")
    made = []

    def policy():
        made.append(bb.CdpPolicy(lease["id"], "mac-1"))
        made[-1].files_dir = tmp_path / "run"
        return made[-1]
    refused = lambda: [x for p in made for x in p.refusals]  # noqa: E731
    form = "<input type=file id=f multiple>"
    text = "Promise.all([...f.files].map(x=>x.text())).then(x=>x.join('|'))"
    with pxy.BridgeRelay(world.ws, policy_factory=policy) as relay, sync_playwright() as pw:
        b = pw.chromium.connect_over_cdp(relay.url, timeout=25000)
        for ctx in (b.contexts[0], b.new_context(ignore_https_errors=True)):   # a person's; a clean one
            p = ctx.new_page()
            assert p.goto(f"https://{SHOP}/").ok
            with p.expect_download() as d:
                p.click("#d")
            assert d.value.path().read_bytes() == b"file-bytes"
            p.set_content(form)
            p.set_input_files("#f", str(mine / "given.txt"))
            assert p.evaluate(text) == "given to the run"
            p.set_input_files("#f", {"name": "a.txt", "mimeType": "text/plain", "buffer": b"made up"})
            assert p.evaluate(text) == "made up"
            with p.expect_file_chooser() as ch:
                p.click("#f")
            ch.value.set_files(str(mine / "given.txt"))
            assert p.evaluate(text) == "given to the run"
            p.set_input_files("#f", [])
            p.goto("data:text/html,<p id=q>data")
            assert p.inner_text("#q") == "data"
            p.goto("about:blank")
            assert p.goto(f"https://{SHOP}/next").ok and p.reload().ok
            assert p.pdf()[:4] == b"%PDF" and p.screenshot()
            assert not refused()
            p.set_content(form)
            # The library reads a file inside the script's own sandbox and sends
            # its contents. Naming a path to the browser is the way out of it.
            raw = ctx.new_cdp_session(p)
            node = raw.send("Runtime.evaluate", {"expression": "f"})["result"]["objectId"]
            with pytest.raises(Error, match="only a file given to this run"):
                raw.send("DOM.setFileInputFiles", {"objectId": node,
                                                   "files": [str(note / "note.txt")]})
            assert p.evaluate("f.files.length") == 0
            with pytest.raises(Error, match="may not open or read files"):
                p.goto(f"file://{note}/note.txt")
            for q in made:
                q.refusals.clear()
            p.close()
        b.close()
    real.app_runner._finish_lease(lease, {"ws": world.ws}, "ok")
    assert HELD() == ""


def test_a_real_run_names_its_own_folder(monkeypatch, tmp_path):
    """What app_runner hands the relay: the folder of that run."""
    import subprocess
    from contextlib import nullcontext
    from neo.domain import app_automations as store, app_launch, app_runner, browser_rule, org_apps
    seen = []
    monkeypatch.setattr(browser_rule, "app_may_run", lambda *a, **k: None)      # its own tests
    monkeypatch.setattr(org_apps, "get_spec", lambda s: {"egress_domains": ["example.com"]})
    monkeypatch.setattr(org_apps, "granted_permissions", lambda s: {"device_browser"})
    monkeypatch.setattr(org_apps, "pending_permissions", lambda s, spec=None: set())
    monkeypatch.setattr(store, "get_automation", lambda s: {
        "source": "x", "kind": "playwright-python", "version": 1})
    monkeypatch.setattr(store, "record_run", lambda *a, **k: 7)
    monkeypatch.setattr(store, "finish_run", lambda *a, **k: None)
    monkeypatch.setattr(app_runner, "device_browser", lambda *a, **k: {
        "ws": "ws://127.0.0.1:9/none", "device_id": "mac-1", "label": "Mac", "host": "127.0.0.1", "is_owner": True})
    monkeypatch.setattr(app_runner, "RUNS_ROOT", tmp_path / "runs")
    monkeypatch.setattr(app_runner, "run_user", lambda: ("neo-apps", True))
    monkeypatch.setattr(app_runner.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(app_runner, "_finish_lease", lambda *a, **k: None)
    monkeypatch.setattr(bb, "acquire", lambda **k: {"id": "L1"})
    monkeypatch.setattr(app_launch, "LAUNCHER", tmp_path / "launcher")
    (tmp_path / "launcher").write_text("x")

    def relay(ws, policy_factory=None, **k):
        seen.append(policy_factory())
        return nullcontext(type("R", (), {"url": "ws://x", "policies": [], "port": 1})())
    monkeypatch.setattr(pxy, "BridgeRelay", relay)

    def launch(run_dir, **k):
        seen.append(run_dir)
        (run_dir / "result.json").write_bytes(b'{"ok": true}')
        return subprocess.CompletedProcess([], 0, "", "")
    monkeypatch.setattr(app_launch, "launch", launch)
    res = app_runner.run("shop", requester=None)
    assert len(seen) == 2, res
    assert seen[0].files_dir == seen[1]
