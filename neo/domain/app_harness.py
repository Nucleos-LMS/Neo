#!/usr/bin/env python3
"""What runs INSIDE the sandbox: load the app's script, give it a browser and
an identity, call `run(app)`, write result.json. Stdlib + playwright only —
this file is bind-mounted read-only into a unit that can see nothing else of
Neo (no repo, no DB, no env, no other user's files).

The contract a script writes to::

    def run(app):
        app.page.goto(app.spec["login_url"])         # egress: app domains only
        rows = app.page.locator("table tr").all()
        app.log(f"{len(rows)} rows")
        app.card({"type": "email", ...})            # PROPOSED; a human taps Send
        return {"rows": len(rows)}

`app.page` / `app.context` are pre-built by the harness with the REQUESTER's
saved session (never the device owner's) and the run's egress proxy; the
script never launches browsers or opens sockets itself. With the
`device_browser` entitlement the page is a tab in the Chrome on the
requester's OWN machine, reached over the device tunnel — the only way to
read a site that refuses servers. `app.secret` is the requester's API
key when the app is api_key-kind. `app.scratch` is the only writable
directory. Anything that changes the world goes out as a card.

With the `files` entitlement the run is handed files a human approved, and
`app.file("name")` returns a path to feed to any file input::

    app.page.set_input_files("input[type=file]", app.file("receipt.pdf"))

That is the generic shape on purpose: uploading a receipt to one finance
portal and a build to a developer portal are the same primitive, so neither
needs a line of code of its own.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
import types
from pathlib import Path


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

RUN_DIR = Path(_env_get("NEO_APP_RUN_DIR", "."))
FILES_DIR = RUN_DIR / "files"


class App:
    def __init__(self, spec: dict, params: dict, identity: dict, scratch: Path,
                 page=None, context=None, files: list[str] | None = None):
        self.spec, self.params, self.scratch = spec, params, scratch
        self.page, self.context = page, context
        self.files = list(files or [])
        self.secret = identity.get("secret")
        self.requester = identity.get("requester")
        self._log: list[str] = []
        self._cards: list[dict] = []
        self.vm = None          # VM, with the home_vm entitlement
        self._reads = None      # the read door's address, with `connections`

    # Reads the record declares (``reads``) and the owner allowed. Neo makes the
    # call with the owner's own sign-in; no key is ever in here.
    def _ask(self, verb: str, **body):
        import urllib.error
        import urllib.request
        if not self._reads:
            raise RuntimeError(
                "this app cannot read connected services in this run: its owner has not "
                "switched that on for this version of the app, or the run is for "
                "someone other than the person who did")
        # No proxy: the door is on this run's own loopback address.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"{self._reads}/{verb}", method="POST",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with opener.open(req, timeout=180) as r:
                return json.loads(r.read()).get("value")
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read() or b"{}").get("error")
            except ValueError:
                msg = None
            raise RuntimeError(f"{verb}: {msg or e}") from None

    def fetch(self, name: str, path: str, params: dict | None = None, **more):
        """The parsed answer to a GET the record names."""
        return self._ask("fetch", name=name, path=path, params={**(params or {}), **more})

    def query(self, name: str, database, sql: str):
        """The rows of one read-only query."""
        return self._ask("query", name=name, database=database, sql=sql)

    def saved(self, key: str):
        """What this app stored earlier under ``key``, or None."""
        return self._ask("saved", key=key)

    def usage(self, name: str, since: int, until: int | None = None) -> list:
        return self._ask("usage", name=name, since=since, until=until)

    def notify(self, name: str, title: str, body: str = "") -> int:
        """Push a notification to the people the record names."""
        return self._ask("notify", name=name, title=title, body=body)

    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {str(msg)[:2000]}"
        self._log.append(line)
        print(line, flush=True)

    def card(self, meta: dict) -> None:
        """Propose an effect. The runner turns these into thread cards; a human's
        tap performs them. A script cannot send, post or upload directly."""
        if not isinstance(meta, dict) or not meta.get("type"):
            raise ValueError("card() needs a dict with a 'type'")
        self._cards.append(meta)

    def file(self, name: str) -> str:
        """Path to one of the files approved for THIS run.

        Raises rather than returning a missing path, so a script that assumes
        a file it was never given fails loudly at the line that assumed it,
        instead of uploading nothing and reporting success.
        """
        want = Path(name).name
        path = FILES_DIR / want
        if want not in self.files or not path.is_file():
            raise FileNotFoundError(
                f"{want!r} was not approved for this run — files given: "
                f"{self.files or 'none'}")
        return str(path)

    def read(self, name: str) -> str:
        return (self.scratch / Path(name).name).read_text()

    def write(self, name: str, data: str | bytes) -> str:
        p = self.scratch / Path(name).name
        p.write_bytes(data if isinstance(data, bytes) else data.encode())
        return str(p)


def _storage_state_from(identity: dict) -> dict | None:
    cookies = identity.get("cookies")
    if not isinstance(cookies, list) or not cookies:
        return None
    out = []
    for c in cookies:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        d = {"name": c["name"], "value": str(c.get("value", "")),
             "domain": c.get("domain", ""), "path": c.get("path", "/"),
             "expires": float(c.get("expires", -1) or -1), "httpOnly": bool(c.get("httpOnly")),
             "secure": bool(c.get("secure", True)), "sameSite": c.get("sameSite", "Lax")}
        if d["sameSite"] not in ("Strict", "Lax", "None"):
            d["sameSite"] = "Lax"
        out.append(d)
    return {"cookies": out, "origins": []}


def _new_page_own_window(context, browser, fallback):
    """A new page that forces Chrome to open a BRAND NEW OS window for the
    tab, instead of landing it in whatever window CDP picks by default (the
    window already in front — the one a person is actively using). Mirrors
    social_browser._new_page_own_window — duplicated because the sandbox has
    no repo to import from. ``fallback`` must be the UN-wrapped
    ``context.new_page``, never ``context.new_page`` itself once reassigned."""
    try:
        bcdp = browser.new_browser_cdp_session()
    except Exception:  # noqa: BLE001
        return fallback()
    try:
        with context.expect_page(timeout=10_000) as pinfo:
            # background: never steal the OS focus from the window a person
            # is typing in. The page is shown in the thread's pane instead
            # (the broker registers it); it is NEVER minimized.
            bcdp.send("Target.createTarget",
                     {"url": "about:blank", "newWindow": True, "background": True})
        return pinfo.value
    except Exception:  # noqa: BLE001
        return fallback()
    finally:
        try:
            bcdp.detach()
        except Exception:  # noqa: BLE001
            pass


def _major(version) -> str:
    """Major version out of whatever Playwright reports — "149.0.7827.55" or
    "HeadlessChrome/149.0.7827.55". Mirrors browser_stealth.major_of; a
    one-release-stale UA is survivable, a crashed run is not."""
    m = re.search(r"(\d+)", str(version or ""))
    return m.group(1) if m else "149"


def _arm_stealth(context, stealth: dict, version: str | None) -> None:
    """Make the SERVER browser report the values a desktop Chrome reports.

    The overrides themselves are NOT duplicated here — they arrive as data in
    run.json from neo/domain/browser_stealth.py, which is the one place they are
    written, because this file is the only part of the repo the sandbox can
    see. What lives here is the plumbing, and two gotchas measured,
    both of which silently leave a browser that still announces
    HeadlessChrome:

      * the CDP session must STAY ATTACHED — detaching reverts the override;
      * it must be applied to the page BEFORE the script navigates, which is
        why this runs inline rather than off a `page` event.
    """
    context.add_init_script(stealth["init_js"])
    ua = stealth["ua_template"].format(major=_major(version))
    sessions: list = []
    context._echo_stealth_sessions = sessions

    def _override(page) -> None:
        try:
            cdp = context.new_cdp_session(page)
            cdp.send("Emulation.setUserAgentOverride",
                     {"userAgent": ua, "acceptLanguage": "en-US,en;q=0.9",
                      "platform": "Linux x86_64",
                      "userAgentMetadata": stealth["ua_metadata"]})
            sessions.append(cdp)
        except Exception:  # noqa: BLE001 — never fail a run over an override
            pass

    original_new_page = context.new_page

    def new_page(*a, **kw):
        page = original_new_page(*a, **kw)
        _override(page)
        return page

    context.new_page = new_page
    for page in context.pages:
        _override(page)


class VM:
    """``app.vm`` — the browser in the home VM on the requester's own Mac
    (``home_vm`` entitlement). Every call is one step over the run's
    loopback relay; the relay holds the device, the terminal and the model
    key, this side holds none of them. Coordinates are VM screen pixels
    (1440x900)::

        app.vm.open("https://photos.google.com/")
        jpeg = app.vm.screenshot()                 # bytes
        app.vm.click(720, 450); app.vm.type("receipts"); app.vm.key("Return")
        out = app.vm.pilot("Open the album named Receipts and report how "
                           "many items it holds")  # Claude drives, server side
        app.vm.session("needs_signin", "no Google session cookie")  # then return

    The VM is shared with the requester's live threads, which go first: a
    step may wait while a person uses it (your run resumes on its own).
    """

    def __init__(self, url: str, label: str | None = None):
        import urllib.request
        self.url, self.label = url.rstrip("/"), label
        # NO proxy: the relay is on this run's own loopback address, and the
        # unit's HTTP(S)_PROXY would send the call to the egress proxy instead.
        self._open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open

    BUSY_WAIT_SECS = 1800   # how long a step keeps waiting for its turn back

    def _call(self, verb: str, timeout: float = 180, **body) -> dict:
        import time as _time
        import urllib.error
        import urllib.request
        deadline = _time.time() + self.BUSY_WAIT_SECS
        while True:
            req = urllib.request.Request(f"{self.url}/{verb}", method="POST",
                                         data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                with self._open(req, timeout=timeout) as r:
                    return json.loads(r.read() or b"{}")
            except urllib.error.HTTPError as e:
                try:
                    msg = json.loads(e.read() or b"{}").get("error")
                except ValueError:
                    msg = None
                # 423: the VM went to a live session at this step boundary
                # and has not come back yet; our place in its queue holds.
                if e.code == 423 and _time.time() < deadline:
                    _time.sleep(2)
                    continue
                raise RuntimeError(f"vm.{verb}: {msg or e}") from None

    def session(self, state: str, detail: str = "") -> dict:
        """Report this connection's sign-in on the VM: ``"ok"`` or
        ``"needs_signin"`` (say what you saw, e.g. "no Google session
        cookie"). needs_signin surfaces a one-tap sign-in card on the run
        instead of a silent wait — report it and return, don't poll."""
        return self._call("session", state=state, detail=detail)

    def status(self) -> dict:
        return self._call("status")

    def screenshot(self, path: str | None = None) -> bytes:
        import base64
        data = base64.b64decode(self._call("screenshot")["jpeg_b64"])
        if path:
            Path(path).write_bytes(data)
        return data

    def click(self, x: int, y: int, count: int = 1, button: int = 1, mods: str = "") -> dict:
        return self._call("click", x=x, y=y, count=count, button=button, mods=mods)

    def double_click(self, x: int, y: int) -> dict:
        return self.click(x, y, 2)

    def right_click(self, x: int, y: int) -> dict:
        return self.click(x, y, 1, 3)

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> dict:
        return self._call("drag", x1=x1, y1=y1, x2=x2, y2=y2)

    def move(self, x: int, y: int) -> dict:
        return self._call("move", x=x, y=y)

    def type(self, text: str) -> dict:
        return self._call("type", text=text)

    def key(self, *keys: str) -> dict:
        return self._call("key", keys=list(keys))

    def scroll(self, direction: str = "down", amount: int = 3) -> dict:
        return self._call("scroll", direction=direction, amount=amount)

    def open(self, url: str) -> dict:
        return self._call("open", url=url)

    def pilot(self, goal: str, max_steps: int = 30) -> dict:
        """Hand the screen to Claude for one goal. Returns {ok, text, steps,
        needs_human}; needs_human means a password/code/consent is on screen."""
        return self._call("pilot", timeout=max_steps * 40 + 120,
                          goal=goal, max_steps=max_steps)


def main() -> int:
    meta = json.loads((RUN_DIR / "run.json").read_text())
    spec, params = meta.get("spec") or {}, meta.get("params") or {}
    identity = {}
    ip = RUN_DIR / "identity.json"
    if ip.exists():
        identity = json.loads(ip.read_text())
        try:
            ip.unlink()                       # not left lying around after we read it
        except OSError:
            pass
    scratch = RUN_DIR / "scratch"
    scratch.mkdir(exist_ok=True)
    source = (RUN_DIR / "script.py").read_text()
    result: dict = {"ok": False, "log": [], "cards": [], "result": None}
    # A real module, listed like any other: @dataclass in a script that has
    # `from __future__ import annotations` looks its own module up by name.
    module = types.ModuleType("app_script")
    sys.modules["app_script"] = module
    ns = module.__dict__
    try:
        code = compile(source, "<app-script>", "exec")
        exec(code, ns)                        # the sandbox is the boundary, not this line
        # An app ACTION names another function of the same script.
        entry = str(meta.get("entry") or "run")
        if not entry.isidentifier() or entry.startswith("__"):
            raise RuntimeError(f"bad entry {entry!r}")
        run = ns.get(entry)
        if not callable(run):
            raise RuntimeError(f"script defines no {entry}(app)")
    except Exception:
        result["error"] = traceback.format_exc()[-3000:]
        (RUN_DIR / "result.json").write_text(json.dumps(result))
        return 2

    proxy = meta.get("proxy")
    bridge = meta.get("bridge") or None
    want_browser = meta.get("kind", "playwright-python") == "playwright-python"
    app = App(spec, params, identity, scratch, files=meta.get("files") or [])
    vm = meta.get("vm") or None
    app.vm = VM(vm["url"], vm.get("label")) if vm and vm.get("url") else None
    app._reads = (meta.get("reads") or {}).get("url") or None
    pw = browser = None
    theirs = False          # the context is a human's own: close only our tabs
    opened: list = []       # every page this run opened (popups included)
    try:
        if want_browser:
            from playwright.sync_api import sync_playwright
            pw = sync_playwright().start()
            if bridge:
                # The site refuses this server (some answer it
                # with a Cloudflare 403), so the run drives the Chrome on
                # the requester's OWN machine over the tunnel. Mirrors
                # social_browser.open_bridge: the owner's profile IS their
                # session; a borrowed device gets an isolated context holding
                # only the requester's own saved cookies.
                browser = pw.chromium.connect_over_cdp(
                    bridge["ws"], timeout=int(bridge.get("timeout_ms") or 25000))
                if bridge.get("is_owner"):
                    ctxs = browser.contexts
                    app.context = ctxs[0] if ctxs else browser.new_context()
                    theirs = bool(ctxs)
                else:
                    ctx_kw: dict = {}
                    ss = _storage_state_from(identity)
                    if ss:
                        ctx_kw["storage_state"] = ss
                    app.context = browser.new_context(**ctx_kw)
                app.log(f"driving {bridge.get('label') or 'the paired device'} over the bridge")
            else:
                # Only the SERVER browser gets these overrides: a bridge run
                # is the person's own Chrome and already reports them.
                stealth = meta.get("stealth") or None
                launch: dict = {"headless": True, "chromium_sandbox": False,
                                "args": ["--disable-dev-shm-usage",
                                         *((stealth or {}).get("args") or [])]}
                if proxy:
                    launch["proxy"] = {"server": proxy}
                browser = pw.chromium.launch(**launch)
                ctx_kw = {"viewport": {"width": 1280, "height": 900}, "locale": "en-US"}
                if stealth:
                    ctx_kw["user_agent"] = stealth["ua_template"].format(
                        major=_major(browser.version))
                ss = _storage_state_from(identity)
                if ss:
                    ctx_kw["storage_state"] = ss
                app.context = browser.new_context(**ctx_kw)
                if stealth:
                    _arm_stealth(app.context, stealth, browser.version)
                    app.log("stealth: server browser presenting as Chrome "
                            f"{_major(browser.version)}")
            if theirs:
                app.page = _new_page_own_window(
                    app.context, browser, app.context.new_page)
            else:
                app.page = app.context.new_page()
            # Every page this run opens (its own tab and each popup) is
            # tracked so ALL of them close at the end, not just app.page:
            # a popup must not outlive the run that opened it.
            try:
                app.context.on("page", lambda p: opened.append(p))
            except AttributeError:   # a context without events (test doubles)
                pass
            app.page.set_default_timeout(int(params.get("_timeout_ms", 30000)))
        out = run(app)
        result.update({"ok": True, "result": out})
    except Exception:
        result["error"] = traceback.format_exc()[-3000:]
    finally:
        result["log"], result["cards"] = app._log, app._cards
        try:
            if app.page is not None and want_browser:
                app.page.screenshot(path=str(scratch / "final.png"), full_page=False)
        except Exception:
            pass
        try:
            # A DEVICE browser is a human's live Chrome: close the tab we
            # opened (and an isolated context we created), never their
            # window. browser.close() on a CDP connection disconnects.
            if bridge and app.context is not None:
                if theirs:
                    for pg in [app.page, *opened]:
                        try:
                            closed = getattr(pg, "is_closed", None)
                            if pg is not None and not (callable(closed) and closed()):
                                pg.close()
                        except Exception:
                            pass
                else:
                    app.context.close()
        except Exception:
            pass
        for closer in (browser, pw):
            try:
                if closer is not None:
                    (closer.close() if closer is browser else closer.stop())
            except Exception:
                pass
        (RUN_DIR / "result.json").write_text(json.dumps(result, default=str))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
