"""`neo vm vault-fill` / `vault-otp`: a vault secret into a home
VM tab, server-side, under the pane's own vault rules.

What these pin:
  * the entry must be the caller's own or shared with them (the pane's
    `_pane_vault_resolve`): someone else's entry is 404 and nothing is
    revealed or typed;
  * the tab's REAL address (read from the VM browser's address bar through
    a nonce'd clipboard) must be on the entry's sites: off-site, a
    look-alike host, an entry with no site, or an unreadable address are
    refused BEFORE the plaintext is revealed;
  * a stale clipboard can never pass for the address (the nonce);
  * the field click never lands in the browser toolbar (a password typed in
    the address bar goes to the search engine);
  * only this thread's tab; a token names only its own task;
  * the response, the logs and the audit row never carry the secret, and the
    CLI sends only ids (nothing secret on argv or in its request).

Hermetic. Paths are relative to this file: the promotion gate runs the suite
in a detached worktree.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import logging
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
for _p in (str(_REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.domain import vm_lease, vm_pool, vm_windows  # noqa: E402

ALEX = "alex@example.com"
HARP = "harp@example.com"
GUEST = "guest@example.com"
DEV = "paired-air"
PW = "S3cr3t-pw-Zq9!"
USER = "alex.login@acme.example"
CODE = "482913"
ACME = "https://login.acme.com/signin"

ENTRIES = {
    "e-alex": {"owner": ALEX, "kind": "login", "url": "https://acme.com",
               "username": USER, "password": PW, "has_totp": True},
    "e-harp": {"owner": HARP, "kind": "login", "url": "https://acme.com",
               "username": "harp", "password": "harp-pw-0000", "has_totp": False},
    "e-bare": {"owner": ALEX, "kind": "login", "url": "",
               "username": USER, "password": PW, "has_totp": False},
    "e-card": {"owner": ALEX, "kind": "card", "url": ""},
}
_SECRET_KEYS = ("username", "password")


@pytest.fixture(autouse=True)
def lease_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_VM_LEASE_DIR", str(tmp_path / "leases"))
    vm_windows._focused.clear()
    vm_pool._healthy.clear()
    return tmp_path / "leases"


class FakeVault:
    def __init__(self):
        self.revealed: list[str] = []

    def is_provisioned(self):
        return True

    def get_entry_safe(self, eid):
        e = ENTRIES.get(eid)
        return {k: v for k, v in e.items() if k not in _SECRET_KEYS} | {"id": eid} if e else None

    def reveal(self, eid):
        self.revealed.append(eid)
        return dict(ENTRIES[eid])

    def totp_now(self, eid):
        self.revealed.append(eid)
        return CODE


class FakeVM:
    """test_vm_core's fake, plus the clipboard, the pointer and an address
    bar: ``ctrl+c`` after ``ctrl+l`` copies the front window's URL."""

    def __init__(self):
        self.device_id, self.requester, self.label = DEV, ALEX, "Air"
        self.log: list[tuple] = []
        self.windows = {"500": "Google Photos"}
        self.profiles = {"500": "default"}
        self.urls = {"500": "https://photos.google.com/"}
        self.front = "500"
        self._next = 900
        self.clip = ""
        self.copy_works = True
        self.pointer = (700, 420)
        self.typed: list[str] = []          # the plaintext, kept OFF self.log

    def refresh_script(self):
        pass

    def _call(self, cmd, timeout):
        lines = [f"WIN:{w}:{1 if w == self.front else 0}:"
                 f"{base64.b64encode(t.encode()).decode()}:{self.profiles.get(w, 'default')}"
                 for w, t in self.windows.items()]
        return 0, "\n".join(lines + ['{"ok":true,"step":"wins","msg":"%d"}' % len(lines)])

    def _step(self, verb, *args, timeout=30):
        self.log.append((verb, *args))
        if verb == "newwin":
            self._next += 1
            wid = str(self._next)
            self.windows[wid] = args[0]
            self.urls[wid] = args[0]
            self.profiles[wid] = args[1] if len(args) > 1 else "default"
            self.front = wid
            return {"ok": True, "step": verb, "msg": wid}
        if verb == "focus":
            self.front = args[0]
        return {"ok": True, "step": verb, "msg": "ok"}

    def status(self):
        return {"msg": "vm=Running xvfb=active chromium=active"}

    def screenshot(self):
        return b"\xff\xd8jpeg"

    def cursor(self):
        return self.pointer

    def click(self, x, y, count=1, button=1, mods=""):
        self.log.append(("click", self.front, x, y))
        self.pointer = (x, y)
        return {"step": "click", "msg": f"{x},{y}"}

    def type(self, text):
        self.typed.append(text)
        self.log.append(("type", self.front, len(text)))
        return {"step": "type", "msg": f"{len(text)} chars"}

    def key(self, *keys):
        self.log.append(("key", self.front, *keys))
        if "ctrl+c" in keys and self.copy_works:
            self.clip = self.urls[self.front]
        return {"step": "key", "msg": "ok"}

    def open(self, url):
        self.urls[self.front] = url
        return {"step": "open", "msg": url}

    def clip_set(self, text):
        self.log.append(("clip_set",))
        self.clip = text
        return {"ok": True}

    def clip_get(self):
        self.log.append(("clip_get",))
        return self.clip


@pytest.fixture()
def env(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from neo.web.routes import vault as vr
    from neo.web.routes import vm as routes

    vm = FakeVM()
    vault = FakeVault()
    monkeypatch.setattr(vm_pool, "devices",
                        lambda who: [{"device_id": DEV, "label": "Air"}] if who == ALEX else [])
    monkeypatch.setattr(vm_pool, "owned_vm",
                        lambda who, dev: (vm, None) if who == ALEX else (None, "not yours"))
    monkeypatch.setattr(vr, "_vault_module", lambda: vault)

    def visible(v, eid, email):   # owner-only here; sharing is vault.py's own suite
        e = v.get_entry_safe(eid)
        return e if e and e["owner"] == email else None
    monkeypatch.setattr(vr, "_visible_entry", visible)
    from neo.domain import browser_rule   # the person's yes: test_browser_rule.py
    monkeypatch.setattr(browser_rule, "may_act", lambda *a: None)
    user: dict = {}
    audit: list[tuple] = []

    class Store:
        def get_task(self, n):
            return {"task_number": n, "owner_email": ALEX} if n in (1, 2) else None

        def get_user(self, email):
            return {"email": email, "role": "guest" if email == GUEST else "member"}

        def log_turn_audit(self, event, *, task_number=None, requester=None, detail="",
                           now=None):
            audit.append((event, task_number, requester, detail))

    app = FastAPI()
    app.state.store = Store()

    @app.middleware("http")
    async def session(request, call_next):
        request.scope["session"] = {"user": dict(user)} if user else {}
        return await call_next(request)
    routes.register_router(app)
    c = TestClient(app)
    c.user, c.vm, c.vault, c.audit = user, vm, vault, audit
    c.user.update(email=ALEX, _turn_token=1)
    return c


def _tab(c, url=ACME, task=1):
    r = c.post(f"/api/vm/{task}/tabs", json={"url": url})
    assert r.status_code == 200, r.text
    return r.json()["tab"]


def _fill(c, entry="e-alex", field="both", task=1, **kw):
    return c.post(f"/api/vm/{task}/vault", json={"entry_id": entry, "field": field, **kw})


def _no_secret(*blobs):
    for b in blobs:
        for s in (PW, USER, CODE, "harp-pw-0000"):
            assert s not in b, f"secret leaked: {s!r}"


# --- the fill ------------------------------------------------------------------

def test_fill_both_types_username_tab_password_server_side(env, caplog):
    caplog.set_level(logging.DEBUG)
    tab = _tab(env)
    r = _fill(env)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "filled": ["username", "password"], "tab": tab}
    assert env.vm.typed == [USER, PW]
    log = env.vm.log
    # nonce first, then the address-bar copy, then the field click, then typing
    i_clip = log.index(("clip_set",))
    i_copy = next(i for i, x in enumerate(log) if x[0] == "key" and "ctrl+c" in x)
    i_click = next(i for i, x in enumerate(log) if x[0] == "click")
    i_type = next(i for i, x in enumerate(log) if x[0] == "type")
    assert i_clip < i_copy < i_click < i_type
    assert log[i_click] == ("click", tab, 700, 420)        # where the pointer was
    assert ("key", tab, "Tab") in log                      # both = user, Tab, password
    _no_secret(r.text, caplog.text, json.dumps(env.audit), repr(log))
    ev = [a for a in env.audit if a[0] == "vm_vault_use"]
    assert ev and "entry=e-alex" in ev[-1][3] and "result=ok:username+password" in ev[-1][3]


def test_fill_single_fields_and_explicit_point(env):
    _tab(env)
    assert _fill(env, field="password", x=640, y=500).json()["filled"] == ["password"]
    assert env.vm.typed == [PW] and env.vm.log[-1][0] == "type"
    assert ("click", env.vm.front, 640, 500) in env.vm.log
    assert _fill(env, field="username").json()["filled"] == ["username"]
    assert env.vm.typed == [PW, USER]
    assert _fill(env, field="bogus").status_code == 400
    assert _fill(env, x=5).status_code == 400              # x without y


def test_otp_types_the_code_and_never_returns_it(env, caplog):
    caplog.set_level(logging.DEBUG)
    _tab(env)
    r = _fill(env, field="otp")
    assert r.status_code == 200 and r.json()["filled"] == ["otp"]
    assert env.vm.typed == [CODE]
    _no_secret(r.text, caplog.text, json.dumps(env.audit))
    # an entry without TOTP is refused by the pane's own resolver
    env.user.clear()
    env.user.update(email=ALEX, _turn_token=1)
    ENTRIES["e-alex"]["has_totp"] = False
    try:
        assert _fill(env, field="otp").json()["error"] == "no_totp"
    finally:
        ENTRIES["e-alex"]["has_totp"] = True


# --- ownership -------------------------------------------------------------------

def test_someone_elses_entry_is_refused_before_anything_happens(env, caplog):
    caplog.set_level(logging.DEBUG)
    _tab(env)
    n = len(env.vm.log)
    r = _fill(env, entry="e-harp")
    assert r.status_code == 404 and r.json()["error"] == "no_entry"
    assert env.vault.revealed == [] and env.vm.typed == []
    assert env.vm.log[n:] == []                            # not even the address read
    assert any("result=refused:entry" in a[3] for a in env.audit)
    _no_secret(r.text, caplog.text)
    assert _fill(env, entry="nope").status_code == 404


def test_guests_have_no_vault_and_cards_are_not_logins(env):
    _tab(env)
    assert _fill(env, entry="e-card").json()["error"] == "not_a_login"
    env.user.clear()
    env.user.update(email=GUEST, _turn_token=1)
    r = _fill(env)
    assert r.status_code == 403 and r.json()["error"] == "guest_no_vault"
    assert env.vm.typed == [] and env.vault.revealed == []


def test_token_bound_to_its_task_and_only_this_threads_tab(env):
    other = _tab(env, task=1)
    assert _fill(env, task=2).status_code == 403            # token is task 1's
    env.user.clear()
    env.user.update(email=ALEX, _turn_token=2)
    r = _fill(env, task=2, tab=other)                       # task 1's tab
    assert r.status_code == 403 and "belongs to task 1" in r.json()["error"]
    assert env.vm.typed == [] and env.vault.revealed == []


# --- the site ------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["https://evil.example/login",
                                 "https://login.acme.com.evil.example/signin",
                                 "https://acme.co/signin"])
def test_off_site_tab_is_refused_before_reveal(env, url, caplog):
    caplog.set_level(logging.DEBUG)
    _tab(env, url=url)
    r = _fill(env)
    assert r.status_code == 403 and r.json()["error"] == "site_mismatch"
    assert env.vault.revealed == [] and env.vm.typed == []
    assert not any(x[0] == "click" for x in env.vm.log)
    assert any("refused:site_mismatch" in a[3] for a in env.audit)
    _no_secret(r.text, caplog.text)


def test_navigating_away_after_opening_is_caught(env):
    """The address is read at fill time, not remembered from new-tab."""
    tab = _tab(env)
    env.vm.urls[tab] = "https://evil.example/phish"       # a click went elsewhere
    assert _fill(env).json()["error"] == "site_mismatch"
    assert env.vm.typed == []


def test_entry_without_a_site_is_refused(env):
    _tab(env)
    r = _fill(env, entry="e-bare")
    assert r.status_code == 403 and r.json()["error"] == "entry_has_no_site"
    assert env.vault.revealed == [] and env.vm.typed == []


def test_stale_clipboard_never_passes_for_the_address(env):
    """The copy fails (the address bar never took it): the clipboard still
    holds what was there, here the entry's own site. The nonce makes that
    "unreadable", never "on site"."""
    _tab(env, url="https://evil.example/")
    env.vm.clip = ACME
    env.vm.copy_works = False
    r = _fill(env)
    assert r.status_code == 409 and r.json()["refused"] == "url_unreadable"
    assert env.vault.revealed == [] and env.vm.typed == []


def test_field_click_never_lands_in_the_toolbar(env):
    _tab(env)
    env.vm.pointer = (300, 40)                              # the address bar
    r = _fill(env)
    assert r.status_code == 400 and "toolbar" in r.json()["error"]
    assert _fill(env, x=300, y=60).status_code == 400
    assert env.vm.typed == [] and env.vault.revealed == []


def test_vm_failure_mid_fill_answers_generically(env, monkeypatch, caplog):
    from neo.domain.home_vm import HomeVMError
    caplog.set_level(logging.DEBUG)
    _tab(env)

    def boom(text):
        raise HomeVMError(f"type on Air: echoed {text}")   # worst case: a device echo
    monkeypatch.setattr(env.vm, "type", boom)
    r = _fill(env)
    assert r.status_code == 502 and r.json() == {"ok": False,
                                                 "error": "vault fill failed on the VM"}
    _no_secret(r.text, caplog.text, json.dumps(env.audit))


# --- the CLI ---------------------------------------------------------------------------

def _load(name):
    spec = importlib.util.spec_from_file_location("_t_" + name, _REPO / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_cli_sends_ids_only_and_takes_no_secret(monkeypatch, capsys):
    cli = _load("neo_vm")
    calls = []

    def fake(method, path, payload=None, *, timeout):
        calls.append((method, path, payload, timeout))
        return {"ok": True, "filled": ["username", "password"], "tab": "901"}
    monkeypatch.setattr(cli, "_call", fake)
    monkeypatch.setattr(cli, "scrub", lambda o: o)
    assert cli.main(["vault-fill", "e-alex", "--task", "5", "--tab", "901"]) == 0
    m, path, body, timeout = calls[-1]
    assert (m, path) == ("POST", "/api/vm/5/vault") and timeout <= 40
    assert body == {"entry_id": "e-alex", "field": "both", "tab": "901"}
    assert cli.main(["vault-fill", "e-alex", "--field", "password", "--x", "5",
                     "--y", "300", "--task", "5"]) == 0
    assert calls[-1][2] == {"entry_id": "e-alex", "field": "password", "tab": None,
                            "x": 5, "y": 300}
    assert cli.main(["vault-otp", "e-alex", "--task", "5"]) == 0
    assert calls[-1][2]["field"] == "otp"
    # No way to hand it a secret: no positional beyond ENTRY, no value flag.
    with pytest.raises(SystemExit):
        cli.main(["vault-fill", "e-alex", PW, "--task", "5"])
    with pytest.raises(SystemExit):
        cli.main(["vault-fill", "e-alex", "--password", PW, "--task", "5"])
    assert len(calls) == 3
    _no_secret(capsys.readouterr().out, json.dumps(calls))


def test_documented_in_help_card_and_hint():
    cli = _load("neo_vm")
    h = cli.parser().format_help()
    assert "vault-fill ENTRY" in h and "vault-otp ENTRY" in h and "site_mismatch" in h
    card = (_REPO / "neo/core/cards/pane.md").read_text()
    assert "neo vm vault-fill" in card and "neo vm vault-otp" in card
    nxt = _load("neo_pane").wall_hint({"text": "Verify you are human"})["next"]
    assert "neo vm vault-fill" in nxt
    from neo.core import foreground_budget as fb
    assert {"vault-fill", "vault-otp"} <= fb._VM_STEP_OPS
