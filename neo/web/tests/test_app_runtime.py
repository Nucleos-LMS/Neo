"""App Runtime v2: scripts live on the app record and run in a sandbox as the
requester (the super admin). These tests pin the store, the lint, the
sandbox command line, the egress decision and the runner's contract — without
systemd or Playwright, which only exist on prod."""
from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO / "tools"))

ALEX = "alex@example.com"
HARP = "harp@example.com"
GUEST = "guest@example.net"

GOOD = '''
def run(app):
    app.log("hello")
    app.card({"type": "email", "to": "x@y.z", "subject": "s", "body": "b", "draft_id": "d1"})
    return {"rows": 3, "secret_seen": bool(app.secret)}
'''


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("ECHO_APP_RUNS", str(tmp_path / "runs"))
    monkeypatch.setenv("NEO_HOME", str(_REPO))
    import importlib
    from neo.domain import org_apps
    from neo.domain import app_automations
    from neo.domain import app_runner
    from neo.domain import app_egress_proxy
    from neo.core import org_config
    org_config.ensure_table()           # as on every install: no script starts without Neo's settings
    for m in (org_apps, app_automations, app_egress_proxy, app_runner):
        importlib.reload(m)
    # alex is a super admin here; harp and the guest are plain members / guest
    monkeypatch.setattr(org_apps, "_is_super", lambda e: e == ALEX)
    monkeypatch.setattr(org_apps, "_is_org_member", lambda e: e in (ALEX, HARP))
    monkeypatch.setattr(org_apps, "_role_of", lambda e: "guest" if e == GUEST else "member")
    org_apps.add_app({"slug": "acme_expense", "display_name": "Acme", "kind": "browser_session",
                      "identity_mode": "personal", "login_url": "https://app.acme-expense.com/login",
                      "egress_domains": ["sso.acme-id.net"]}, created_by=HARP)
    return SimpleNamespace(org_apps=org_apps, store=app_automations, runner=app_runner,
                           pxy=app_egress_proxy, tmp=tmp_path)


# --- store ---------------------------------------------------------------------

def test_only_the_owner_or_a_super_admin_may_write_a_script(world):
    st = world.store
    with pytest.raises(ValueError, match="owner"):
        st.set_automation("acme_expense", GOOD, actor=GUEST)
    v1 = st.set_automation("acme_expense", GOOD, actor=HARP)             # owner
    v2 = st.set_automation("acme_expense", GOOD + "\n# v2\n", actor=ALEX)  # super admin
    assert (v1["version"], v2["version"]) == (1, 2)
    assert st.get_automation("acme_expense")["version"] == 2
    assert [v["version"] for v in st.list_versions("acme_expense")] == [2, 1]
    assert st.list_versions("acme_expense")[0]["updated_by"] == ALEX


@pytest.mark.parametrize("src,msg", [
    ("import subprocess\ndef run(app): pass", "subprocess"),
    ("import socket\ndef run(app): pass", "socket"),
    ("def run(app):\n    return open('/etc/passwd').read()", "open()"),
    ("def run(app):\n    return eval('1')", "eval()"),
    ("def go(app): pass", "must define"),
    ("def run(app:\n", "syntax error"),
])
def test_the_lint_refuses_the_obviously_hostile_or_broken(src, msg, world):
    errs = world.store.lint_source(src)
    assert errs and any(msg in e for e in errs), errs


def test_egress_domains_is_owner_editable_data_and_validated(world):
    oa = world.org_apps
    spec = oa.update_app("acme_expense", {"egress_domains": ["cdn.acme-expense.com"]}, actor=HARP)
    assert spec["egress_domains"] == ["cdn.acme-expense.com"]
    with pytest.raises(ValueError):
        oa.update_app("acme_expense", {"egress_domains": ["not a domain"]}, actor=HARP)
    with pytest.raises(ValueError):
        oa.update_app("acme_expense", {"egress_domains": ["evil.com"]}, actor=GUEST)


# --- the sandbox ---------------------------------------------------------------

def test_the_unit_hides_everything_and_binds_back_only_what_the_harness_needs(world, tmp_path):
    rn = world.runner
    argv = rn.unit_argv(run_dir=tmp_path / "run", unit="neo-app-x", proxy_url="http://127.88.4.5:5",
                        kind="playwright-python", user="neo-apps", py=Path("/v/bin/python"),
                        harness=Path("/repo/neo/domain/app_harness.py"), browsers=Path("/b/ms-playwright"))
    props = [argv[i + 1] for i, a in enumerate(argv) if a == "-p"]
    assert argv[0] == "systemd-run" and "--uid=neo-apps" in argv and "--wait" in argv
    for must in ("TemporaryFileSystem=/root", "TemporaryFileSystem=/home",  # install-path-ok: sandbox hardening hides the host's /root and /home
                 "ProtectSystem=strict", "PrivateTmp=yes", "PrivateDevices=yes",
                 "NoNewPrivileges=yes", "CapabilityBoundingSet=", "IPAddressDeny=any",
                 "IPAddressAllow=127.88.4.5/32", "SystemCallFilter=@system-service",
                 "MemoryMax=2G", f"BindPaths={tmp_path / 'run'}", "BindReadOnlyPaths=/v",
                 f"BindReadOnlyPaths=/repo/neo/domain/app_harness.py:{rn.IN_APP}/harness.py",
                 "BindReadOnlyPaths=/b/ms-playwright", "Environment=HTTPS_PROXY=http://127.88.4.5:5"):
        assert must in props, must
    # The run reaches its own proxy's /32 and nothing else on loopback.
    assert [p for p in props if p.startswith("IPAddressAllow=")] == ["IPAddressAllow=127.88.4.5/32"]
    assert any(p.startswith("RuntimeMaxSec=") for p in props)
    assert argv[-2:] == ["/v/bin/python", f"{rn.IN_APP}/harness.py"]
    # never our environment
    assert not any(p.startswith("Environment=SLACK") for p in props)
    # the state db is only ever named to be HIDDEN, never bound in
    assert all(p.startswith("InaccessiblePaths=") for p in props if "state.db" in p)


def test_egress_is_the_records_domains_plus_an_approved_host(world):
    rn, oa = world.runner, world.org_apps
    spec = oa.get_spec("acme_expense")
    assert rn.egress_domains(spec) == {"acme-expense.com", "acme-id.net"}
    assert rn.egress_domains(spec, ["printer.made-up-home.com"]) == {"acme-expense.com", "acme-id.net", "made-up-home.com"}


def test_the_proxy_refuses_hosts_off_the_list_before_connecting(world):
    pxy = world.pxy
    assert pxy.allowed("app.acme-expense.com", {"acme-expense.com"})
    assert pxy.allowed("acme-expense.com:443", {"acme-expense.com"})
    assert not pxy.allowed("evil.com", {"acme-expense.com"})
    assert not pxy.allowed("acme-expense.com.evil.com", {"acme-expense.com"})
    with pxy.EgressProxy({"acme-expense.com"}) as p:
        host, port = p.url.replace("http://", "").split(":")
        s = socket.create_connection((host, int(port)), timeout=5)
        s.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
        head = s.recv(4096).decode(errors="replace")
        s.close()
        assert head.startswith("HTTP/1.1 403"), head
        assert p.denied == ["example.com"]


# --- the runner's contract (systemd stubbed) ------------------------------------

def _fake_launcher_writing(result: dict):
    def launch(argv):
        run_dir = Path([a for a in argv if a.startswith("BindPaths=")][0].split("=", 1)[1])
        (run_dir / "result.json").write_text(json.dumps(result))
        return SimpleNamespace(returncode=0 if result.get("ok") else 1, stderr="")
    return launch


def test_a_run_ships_the_script_the_identity_and_the_allow_list_into_the_sandbox(world, monkeypatch, tmp_path):
    rn, st = world.runner, world.store
    st.set_automation("acme_expense", GOOD, actor=HARP)
    tok = tmp_path / "harp-acme.json"; tok.write_text(json.dumps([{"name": "sid", "value": "c", "domain": ".acme-expense.com"}]))
    from neo.core import connections
    monkeypatch.setattr(connections, "credentials_for",
                        lambda person, app, **kw: SimpleNamespace(available=True, token_path=tok, deny_reason=None))
    seen = {}

    def launch(argv):
        run_dir = Path([a for a in argv if a.startswith("BindPaths=")][0].split("=", 1)[1])
        seen["script"] = (run_dir / "script.py").read_text()
        seen["identity"] = json.loads((run_dir / "identity.json").read_text())
        seen["identity_mode"] = stat.S_IMODE((run_dir / "identity.json").stat().st_mode)
        seen["run"] = json.loads((run_dir / "run.json").read_text())
        (run_dir / "result.json").write_text(json.dumps({"ok": True, "result": {"rows": 3},
                                                          "cards": [{"type": "email", "draft_id": "d1"}],
                                                          "log": ["hello"]}))
        return SimpleNamespace(returncode=0, stderr="")

    res = rn.run("acme_expense", requester=HARP, task_number=7, params={"q": "1"}, launcher=launch)
    assert res.ok and res.status == "ok" and res.result == {"rows": 3}
    assert res.cards == [{"type": "email", "draft_id": "d1"}] and res.log == ["hello"]
    assert "def run(app)" in seen["script"]
    assert seen["identity"]["requester"] == HARP and seen["identity"]["cookies"][0]["name"] == "sid"
    assert seen["identity_mode"] == 0o600
    assert seen["run"]["domains"] == ["acme-expense.com", "acme-id.net"] and seen["run"]["proxy"].startswith("http://127.88.")
    assert "rules" not in seen["run"]["spec"]
    assert not (Path(res.run_dir) / "identity.json").exists(), "the credential copy is removed after the run"
    runs = st.recent_runs("acme_expense")
    assert runs[0]["status"] == "ok" and runs[0]["requester"] == HARP and runs[0]["task_number"] == 7 and runs[0]["version"] == 1


def test_a_run_needs_a_script_and_a_share(world):
    rn, st, oa = world.runner, world.store, world.org_apps
    r = rn.run("acme_expense", requester=HARP, launcher=_fake_launcher_writing({"ok": True}))
    assert not r.ok and r.status == "refused" and "no script" in r.error
    st.set_automation("acme_expense", GOOD, actor=HARP)
    r = rn.run("acme_expense", requester=GUEST, launcher=_fake_launcher_writing({"ok": True}))
    assert not r.ok and "not shared with" in r.error, "a private app runs only for its owner / people it is shared with"
    r = rn.run("nope", requester=HARP, launcher=_fake_launcher_writing({"ok": True}))
    assert r.status == "refused"


def test_a_script_error_and_a_timeout_are_recorded_as_such(world, monkeypatch):
    rn, st = world.runner, world.store
    st.set_automation("acme_expense", GOOD, actor=HARP)
    from neo.core import connections
    monkeypatch.setattr(connections, "credentials_for",
                        lambda *a, **k: SimpleNamespace(available=False, token_path=None, deny_reason="none"))
    r = rn.run("acme_expense", requester=HARP, launcher=_fake_launcher_writing({"ok": False, "error": "Traceback: boom", "log": [], "cards": []}))
    assert r.status == "script_error" and "boom" in r.error

    def slow(argv):
        raise subprocess.TimeoutExpired(argv, 1)
    # A failed script blocks the next script on its site for an
    # hour; the human's "Allow another try" tap lifts it.
    r = rn.run("acme_expense", requester=HARP, launcher=slow)
    assert r.status == "refused" and "refused for" in r.error
    from neo.domain import browser_broker as bb
    for b in list(bb.snapshot()["script_blocks"].values()):
        assert bb.clear_script_block(HARP, b["site"])
    r = rn.run("acme_expense", requester=HARP, launcher=slow)
    assert r.status == "timeout"
    assert [x["status"] for x in st.recent_runs("acme_expense")][:2] == ["timeout", "script_error"]


# --- the harness (inside the sandbox), without a browser -------------------------

def test_the_harness_runs_a_backend_script_and_writes_the_contract(tmp_path):
    (tmp_path / "script.py").write_text(GOOD)
    (tmp_path / "run.json").write_text(json.dumps({"spec": {"slug": "acme_expense"}, "params": {},
                                                   "kind": "python", "proxy": None}))
    (tmp_path / "identity.json").write_text(json.dumps({"requester": HARP, "secret": "k-123"}))
    env = {**os.environ, "ECHO_APP_RUN_DIR": str(tmp_path)}
    r = subprocess.run([sys.executable, str(_REPO / "neo" / "domain" / "app_harness.py")], env=env,
                       capture_output=True, text=True, timeout=60)
    out = json.loads((tmp_path / "result.json").read_text())
    assert r.returncode == 0, r.stderr
    assert out["ok"] and out["result"] == {"rows": 3, "secret_seen": True}
    assert out["cards"][0]["type"] == "email" and any("hello" in l for l in out["log"])
    assert not (tmp_path / "identity.json").exists(), "the harness deletes the identity once read"


def test_the_harness_reports_a_crashing_script_instead_of_dying(tmp_path):
    (tmp_path / "script.py").write_text("def run(app):\n    app.log('x')\n    raise RuntimeError('kaboom')\n")
    (tmp_path / "run.json").write_text(json.dumps({"spec": {}, "params": {}, "kind": "python"}))
    r = subprocess.run([sys.executable, str(_REPO / "neo" / "domain" / "app_harness.py")],
                       env={**os.environ, "ECHO_APP_RUN_DIR": str(tmp_path)}, capture_output=True, text=True, timeout=60)
    out = json.loads((tmp_path / "result.json").read_text())
    assert r.returncode == 1 and not out["ok"] and "kaboom" in out["error"] and out["log"]


def test_the_routes_and_cli_exist_and_never_let_the_caller_pick_the_requester():
    src = (_REPO / "neo" / "web" / "routes" / "apps_run.py").read_text()
    assert '@router.post("/internal/apps/run")' in src
    assert "turn_requester(" not in src, "the newest message author must never pick the credential"
    assert "_is_local(request)" in src
    assert "def register_router" in src and "register_apps_run_router" in (_REPO / "neo" / "web" / "app.py").read_text()
    cli = (_REPO / "tools" / "app_run.py").read_text()
    assert "/internal/apps/run" in cli and "requester" not in json.dumps(
        [l for l in cli.splitlines() if "data=json.dumps" in l]), "the CLI sends no requester"


# --- entitlements -------------------------------------------------
# Alex: "if an iOS app gets installed it doesn't require a software update."
# An app DECLARES what it needs on its record; a human GRANTS it once; the
# sandbox enforces exactly that set. Both halves, or the capability is absent.

def test_a_record_declares_what_it_needs_and_nothing_it_cannot(world):
    oa = world.org_apps
    spec = oa.update_app("acme_expense", {"permissions": ["device_browser"]}, actor=HARP)
    assert spec["permissions"] == ["device_browser"]
    assert oa.declared_permissions("acme_expense") == ["device_browser"]
    with pytest.raises(ValueError, match="unknown permission"):
        oa.update_app("acme_expense", {"permissions": ["root"]}, actor=HARP)
    # a capability with no browser to place it in
    errs = oa.validate_spec({"slug": "k", "display_name": "K", "kind": "api_key",
                             "identity_mode": "org", "permissions": ["device_browser"]})
    assert any("browser_session" in e for e in errs), errs


def test_declaring_is_not_granting_and_only_the_owner_grants(world):
    oa = world.org_apps
    oa.update_app("acme_expense", {"permissions": ["device_browser"]}, actor=HARP)
    assert oa.granted_permissions("acme_expense") == set()
    assert oa.pending_permissions("acme_expense") == ["device_browser"]
    assert oa.has_permission("acme_expense", "device_browser") is False
    with pytest.raises(PermissionError):
        oa.grant_permission("acme_expense", "device_browser", actor=GUEST)
    oa.grant_permission("acme_expense", "device_browser", actor=HARP)
    assert oa.has_permission("acme_expense", "device_browser") is True
    assert oa.pending_permissions("acme_expense") == []
    state = oa.permission_state("acme_expense")
    assert state[0]["granted"] and state[0]["granted_by"] == HARP
    assert state[0]["description"]                      # a human sentence to read


def test_a_grant_cannot_outlive_the_declaration_it_was_given_for(world):
    oa = world.org_apps
    # you cannot approve what the app never asked for
    with pytest.raises(ValueError, match="does not ask for"):
        oa.grant_permission("acme_expense", "files", actor=HARP)
    oa.update_app("acme_expense", {"permissions": ["files"]}, actor=HARP)
    oa.grant_permission("acme_expense", "files", actor=HARP)
    # dropping it from the record drops the yes: re-adding needs a fresh one
    oa.update_app("acme_expense", {"permissions": []}, actor=HARP)
    assert oa.granted_permissions("acme_expense") == set()
    oa.update_app("acme_expense", {"permissions": ["files"]}, actor=HARP)
    assert oa.has_permission("acme_expense", "files") is False
    # and a re-registered slug starts with nothing
    oa.update_app("acme_expense", {"permissions": ["files"]}, actor=HARP)
    oa.grant_permission("acme_expense", "files", actor=HARP)
    oa.remove_app("acme_expense")
    oa.add_app({"slug": "acme_expense", "display_name": "Acme", "kind": "browser_session",
                "identity_mode": "personal", "login_url": "https://app.acme-expense.com/login",
                "permissions": ["files"]}, created_by=HARP)
    assert oa.granted_permissions("acme_expense") == set()


# --- running in the requester's OWN browser ------------------------------------
# Some sites do not serve a server's network address,
# so an app whose script runs on a sandbox-launched Chromium can never read it.
# The `device_browser` entitlement places the run on the requester's machine.

FAKE_PW = '''
import json, os
from pathlib import Path
TRACE = Path(os.environ["FAKE_PW_TRACE"])
_events = []


def _ev(name, **kw):
    _events.append({"event": name, **kw})
    TRACE.write_text(json.dumps(_events))


class Page:
    def set_default_timeout(self, ms): _ev("timeout", ms=ms)
    def goto(self, url, **kw): _ev("goto", url=url)
    def set_input_files(self, sel, path): _ev("set_input_files", sel=sel, path=path)
    def screenshot(self, **kw): _ev("screenshot")
    def close(self): _ev("page.close")


class Context:
    def __init__(self, label): self.label = label
    def new_page(self): _ev("new_page", context=self.label); return Page()
    def close(self): _ev("context.close", context=self.label)


class Browser:
    def __init__(self): self.contexts = [Context("owner-profile")] if os.environ.get("FAKE_PW_HAS_CONTEXT") else []
    def new_context(self, **kw): _ev("new_context", kw=sorted(kw)); return Context("fresh")
    def close(self): _ev("browser.close")


class _Chromium:
    def launch(self, **kw): _ev("launch"); return Browser()
    def connect_over_cdp(self, url, timeout=None):
        _ev("connect_over_cdp", url=url, timeout=timeout)
        return Browser()


class _PW:
    chromium = _Chromium()
    def stop(self): _ev("stop")


def sync_playwright():
    class _S:
        def start(self): return _PW()
    return _S()
'''

WALKER = '''
def run(app):
    app.page.goto("https://app.acme-expense.com/transactions")
    return {"walked": True}
'''

UPLOADER = '''
def run(app):
    app.page.set_input_files("input[type=file]", app.file("receipt.pdf"))
    try:
        app.file("payroll.csv")
    except FileNotFoundError as e:
        return {"uploaded": True, "refused": str(e)[:60]}
    return {"uploaded": True, "refused": None}
'''


def _harness_with_fake_playwright(tmp_path, *, bridge, identity, has_context=True,
                                  script=WALKER, files=None):
    """Run the real harness against a stand-in playwright and return its trace."""
    fake = tmp_path / "fakepw" / "playwright"
    fake.mkdir(parents=True)
    (fake / "__init__.py").write_text("")
    (fake / "sync_api.py").write_text(FAKE_PW)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "script.py").write_text(script)
    if files:
        (run_dir / "files").mkdir()
        for n in files:
            (run_dir / "files" / n).write_bytes(b"%PDF-1.4\n")
    (run_dir / "run.json").write_text(json.dumps({
        "spec": {"slug": "acme_expense"}, "params": {}, "kind": "playwright-python",
        "proxy": "http://127.0.0.1:9", "bridge": bridge, "files": list(files or [])}))
    (run_dir / "identity.json").write_text(json.dumps(identity))
    trace = tmp_path / "trace.json"
    env = {**os.environ, "ECHO_APP_RUN_DIR": str(run_dir), "FAKE_PW_TRACE": str(trace),
           "PYTHONPATH": str(tmp_path / "fakepw")}
    if has_context:
        env["FAKE_PW_HAS_CONTEXT"] = "1"
    else:
        env.pop("FAKE_PW_HAS_CONTEXT", None)
    r = subprocess.run([sys.executable, str(_REPO / "neo" / "domain" / "app_harness.py")],
                       env=env, capture_output=True, text=True, timeout=60)
    out = json.loads((run_dir / "result.json").read_text())
    assert out["ok"], (out.get("error"), r.stderr)
    return [e["event"] for e in json.loads(trace.read_text())], json.loads(trace.read_text()), out


def _grant(world, *perms):
    world.org_apps.update_app("acme_expense", {"permissions": list(perms)}, actor=HARP)
    for p in perms:
        world.org_apps.grant_permission("acme_expense", p, actor=HARP)


def test_a_device_run_hands_the_sandbox_the_relay_and_never_the_tunnel(world, monkeypatch, tmp_path):
    rn, st = world.runner, world.store
    _grant(world, "device_browser")
    st.set_automation("acme_expense", GOOD, actor=HARP)
    from neo.core import connections
    from neo.core import devices
    from neo.domain import social_browser
    monkeypatch.setattr(connections, "credentials_for",
                        lambda *a, **k: SimpleNamespace(available=False, token_path=None, deny_reason=None))
    monkeypatch.setattr(devices, "runtime_for", lambda who, device_id=None: {
        "device_id": "paired-1", "label": "Devons-MacBook", "owner_email": HARP,
        "requester": HARP, "is_owner": True,
        "cdp_url": "https://example-rand-om.trycloudflare.com"})
    monkeypatch.setattr(social_browser, "_bridge_ws_endpoint",
                        lambda url: "wss://example-rand-om.trycloudflare.com/devtools/browser/abc")
    seen = {}

    def launch(argv):
        run_dir = Path([a for a in argv if a.startswith("BindPaths=")][0].split("=", 1)[1])
        seen["run"] = json.loads((run_dir / "run.json").read_text())
        (run_dir / "result.json").write_text(json.dumps({"ok": True, "result": {}, "log": [], "cards": []}))
        return SimpleNamespace(returncode=0, stderr="")

    # No script drives a person's own browser before they said yes to its text.
    res = rn.run("acme_expense", requester=HARP, task_number=11, launcher=launch)
    assert not res.ok and "yes to use their browser" in res.error and not seen
    from neo.domain import browser_rule
    monkeypatch.setattr(browser_rule, "app_may_run", lambda *a, **k: None)
    res = rn.run("acme_expense", requester=HARP, task_number=11, launcher=launch)
    assert res.ok, res.error
    b = seen["run"]["bridge"]
    # The sandbox is handed the LOOPBACK relay, never the tunnel itself:
    # Playwright's CDP websocket ignores HTTP_PROXY, so a wss:// endpoint is
    # blackholed by IPAddressDeny and hangs to its timeout.
    assert b["ws"].startswith("ws://127.88."), b["ws"]
    # ...on the SAME per-run address as the proxy, the only one the unit may reach.
    from urllib.parse import urlsplit
    assert urlsplit(b["ws"]).hostname == urlsplit(seen["run"]["proxy"]).hostname
    assert b["ws"].endswith("/devtools/browser/abc") and b["is_owner"] is True
    assert b["label"] == "Devons-MacBook"
    # The run may reach the app's own sites and nothing new: not the tunnel. That
    # the script is refused there while its leased browser still works is proven
    # end to end in test_script_off_device_tunnel.py.
    assert set(seen["run"]["domains"]) == {"acme-expense.com", "acme-id.net"}
    assert st.recent_runs("acme_expense")[0]["device"] == "Devons-MacBook"


def test_an_ungranted_device_permission_stops_the_run_before_it_starts(world, monkeypatch):
    rn, st, oa = world.runner, world.store, world.org_apps
    oa.update_app("acme_expense", {"permissions": ["device_browser"]}, actor=HARP)
    st.set_automation("acme_expense", GOOD, actor=HARP)
    called = []
    r = rn.run("acme_expense", requester=HARP, launcher=lambda a: called.append(a))
    assert not r.ok and r.status == "refused" and not called
    assert "has not been approved" in r.error and "grant_permission" in r.error


def test_a_device_run_is_refused_when_no_device_is_publishing_a_browser(world, monkeypatch):
    rn, st = world.runner, world.store
    _grant(world, "device_browser")
    st.set_automation("acme_expense", GOOD, actor=HARP)
    from neo.core import devices
    monkeypatch.setattr(devices, "runtime_for", lambda who, device_id=None: None)
    called = []
    r = rn.run("acme_expense", requester=HARP, launcher=lambda a: called.append(a))
    assert not r.ok and r.status == "refused"
    assert "start the bridge" in r.error and not called, "never scrape from the wrong IP instead"


def test_the_harness_drives_the_owners_real_chrome_and_closes_only_its_own_tab(tmp_path):
    events, _, _ = _harness_with_fake_playwright(
        tmp_path,
        bridge={"ws": "wss://t.trycloudflare.com/devtools/browser/abc", "is_owner": True,
                "label": "Owners-MacBook-Air"},
        identity={"requester": ALEX})
    assert "connect_over_cdp" in events and "launch" not in events
    assert "new_context" not in events, "the owner's own profile IS their session"
    assert "page.close" in events and "context.close" not in events, \
        "a human's live Chrome keeps its windows"
    assert events[-1] in ("stop", "browser.close") and "browser.close" in events


def test_a_borrowed_device_gets_an_isolated_context_with_only_the_requesters_session(tmp_path):
    events, detail, _ = _harness_with_fake_playwright(
        tmp_path,
        bridge={"ws": "wss://t.trycloudflare.com/devtools/browser/abc", "is_owner": False,
                "label": "Owners-MacBook-Air"},
        identity={"requester": HARP, "cookies": [{"name": "sid", "value": "c",
                                                  "domain": ".acme-expense.com"}]})
    assert "connect_over_cdp" in events and "launch" not in events
    ctx = next(e for e in detail if e["event"] == "new_context")
    assert ctx["kw"] == ["storage_state"], "seeded with the requester's own cookies, nothing else"
    assert "context.close" in events, "an isolated context we created is ours to close"


# --- the `files` entitlement: one primitive for every upload -------------------
# Attaching a receipt to a finance portal and a build to a developer portal are
# the same act. The OS gives a script an approved file; the script feeds it to
# whatever file input the site has. No app gets a verb of its own.

def test_a_script_is_handed_only_the_files_approved_for_that_run(tmp_path):
    events, detail, out = _harness_with_fake_playwright(
        tmp_path,
        bridge=None, identity={"requester": ALEX},
        script=UPLOADER, files=["receipt.pdf"])
    up = next(e for e in detail if e["event"] == "set_input_files")
    assert up["path"].endswith("/files/receipt.pdf")
    assert "not approved for this run" in (out["result"]["refused"] or ""), \
        "a file nobody approved fails loudly, it does not silently upload nothing"


def test_files_need_the_entitlement_and_are_staged_into_the_run(world, monkeypatch, tmp_path):
    rn, st = world.runner, world.store
    st.set_automation("acme_expense", GOOD, actor=HARP)
    src = tmp_path / "receipt.pdf"
    src.write_bytes(b"%PDF-1.4\n")
    called = []
    r = rn.run("acme_expense", requester=HARP, files=[str(src)],
               launcher=lambda a: called.append(a))
    assert not r.ok and r.status == "refused" and not called
    assert "'files' permission" in r.error

    _grant(world, "files")
    seen = {}

    def launch(argv):
        run_dir = Path([a for a in argv if a.startswith("BindPaths=")][0].split("=", 1)[1])
        seen["run"] = json.loads((run_dir / "run.json").read_text())
        seen["staged"] = sorted(p.name for p in (run_dir / "files").iterdir())
        (run_dir / "result.json").write_text(json.dumps({"ok": True, "result": {}, "log": [], "cards": []}))
        return SimpleNamespace(returncode=0, stderr="")

    r = rn.run("acme_expense", requester=HARP, files=[str(src)], launcher=launch)
    assert r.ok, r.error
    assert seen["staged"] == ["receipt.pdf"] and seen["run"]["files"] == ["receipt.pdf"]


def test_a_run_can_only_be_given_files_the_human_can_already_see(tmp_path, monkeypatch):
    """The route resolves NAMES against the task's own attachments. A turn that
    could name a path would be handing a sandbox a credential to upload."""
    from neo.web.routes import apps_run
    ws = tmp_path / "thread-abc"
    (ws / "attachments").mkdir(parents=True)
    (ws / "attachments" / "receipt.pdf").write_bytes(b"%PDF")
    (tmp_path / "secret.json").write_text("{}")
    monkeypatch.setattr("neo.web.routes.tasks._resolve_workspace", lambda t: ws)
    task = {"task_number": 1, "thread_ts": "abc"}
    assert apps_run._approved_files(task, ["receipt.pdf"]) == [str(ws / "attachments" / "receipt.pdf")]
    for bad in ("../../secret.json", str(tmp_path / "secret.json"), "/etc/passwd", "nope.pdf"):
        with pytest.raises(ValueError):
            apps_run._approved_files(task, [bad])
    assert apps_run._approved_files(task, []) == []


# --- the loopback relay to a paired device's browser -------------------------
#
# Playwright's CDP websocket is the one path in the library that never reads
# the environment's proxy (WebSocketTransport hard-codes its agent), so inside
# the sandbox a wss:// tunnel is blackholed by IPAddressDeny rather than
# proxied or refused. The relay is the loopback door that makes it reachable.

def _fake_tunnel(seen: list):
    """A loopback stand-in for the device's tunnel: records the request head
    it was given and completes the upgrade."""
    import socketserver

    class H(socketserver.BaseRequestHandler):
        def handle(self):
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = self.request.recv(4096)
                if not chunk:
                    return
                head += chunk
            seen.append(head.decode())
            self.request.sendall(b"HTTP/1.1 101 Switching Protocols\r\n"
                                 b"Upgrade: websocket\r\n\r\n")
            self.request.sendall(b"HELLO-FROM-DEVICE")

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_the_relay_carries_the_upgrade_out_and_renames_the_host(world):
    pxy = world.pxy
    seen: list = []
    up = _fake_tunnel(seen)
    try:
        host, port = up.server_address
        with pxy.BridgeRelay(f"ws://{host}:{port}/devtools/browser/abc") as relay:
            assert relay.url.startswith("ws://127.0.0.1:")
            assert relay.url.endswith("/devtools/browser/abc")
            rhost, rport = relay.url.split("//")[1].split("/")[0].split(":")
            s = socket.create_connection((rhost, int(rport)), timeout=5)
            s.sendall(b"GET /devtools/browser/abc HTTP/1.1\r\n"
                      b"Host: " + f"{rhost}:{rport}".encode() + b"\r\n"
                      b"Upgrade: websocket\r\nSec-WebSocket-Key: k\r\n\r\n")
            # The 101 and the device's first bytes are two writes upstream, so
            # they arrive as two segments often enough (~1 run in 4) that a
            # single recv() sees only the handshake. That flake refuses a
            # promotion — the gate cannot tell it from a real break — so read
            # until the payload is here rather than once.
            got = b""
            deadline = time.monotonic() + 5
            while b"HELLO-FROM-DEVICE" not in got and time.monotonic() < deadline:
                chunk = s.recv(4096)
                if not chunk:
                    break
                got += chunk
            s.close()
    finally:
        up.shutdown()
    assert got.startswith(b"HTTP/1.1 101"), got
    assert b"HELLO-FROM-DEVICE" in got          # bytes flow after the upgrade
    head = seen[0]
    # the tunnel is addressed by ITS name, not by the loopback we listened on
    assert f"Host: {host}" in head, head
    assert "127.0.0.1:" not in head.split("\r\n")[1], head
    # and the client's own handshake rode through untouched
    assert head.startswith("GET /devtools/browser/abc HTTP/1.1")
    assert "Sec-WebSocket-Key: k" in head


def test_the_relay_is_a_door_to_one_browser_not_a_tunnel_anywhere(world):
    pxy = world.pxy
    seen: list = []
    up = _fake_tunnel(seen)
    try:
        host, port = up.server_address
        with pxy.BridgeRelay(f"ws://{host}:{port}/devtools/browser/abc") as relay:
            rhost, rport = relay.url.split("//")[1].split("/")[0].split(":")
            s = socket.create_connection((rhost, int(rport)), timeout=5)
            s.sendall(b"GET /json/new?url=file:///etc/passwd HTTP/1.1\r\n"
                      b"Host: x\r\n\r\n")
            got = s.recv(4096)
            s.close()
    finally:
        up.shutdown()
    assert got.startswith(b"HTTP/1.1 403"), got
    assert seen == []                            # never dialled upstream at all


def test_no_device_means_no_relay(world):
    with world.pxy.BridgeRelay(None) as relay:
        assert relay.url == ""


def test_ensure_workspace_owned_never_follows_symlinks(tmp_path, monkeypatch):
    """os.chown/os.chmod follow symlinks, so the ownership walk must skip
    them: a workspace venv's bin/python3 -> /usr/bin/python3 once got its
    TARGET chmod 0o644'd on every reaper retry, stripping the execute bit
    off the box's only interpreter."""
    from neo.web.routes import tasks as tasks_mod

    ws = tmp_path / "ws"
    (ws / "bin").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    interp = outside / "python3.12"
    interp.write_bytes(b"#!/bin/sh\n")
    interp.chmod(0o755)
    (ws / "bin" / "python3").symlink_to(interp)
    (ws / "real.txt").write_text("x")

    monkeypatch.setattr(tasks_mod, "_resolve_workspace", lambda t: ws)
    import pwd
    # the hand-off chowns to the service user; on a test box that is whoever
    # runs the suite (the walk's chown is a no-op then)
    monkeypatch.setenv("NEO_USER", pwd.getpwuid(os.getuid()).pw_name)
    tasks_mod._ensure_workspace_owned({"task_number": 999999})

    # the symlink's target keeps its execute bit; real files still relaxed
    assert (interp.stat().st_mode & 0o777) == 0o755
    assert ((ws / "real.txt").stat().st_mode & 0o777) == 0o644


def test_a_run_is_listed_for_the_pane_only_while_its_sandbox_is_up(world):
    """The pane's "All browsers" index lists an app run while it
    runs (a server run: the sandbox's own browser), and a launcher that
    times out still ends it — never a ghost 'running' row."""
    from neo.domain import app_live_runs as live
    live.clear()
    rn, st = world.runner, world.store
    st.set_automation("acme_expense", GOOD, actor=HARP)
    seen = []

    def launch(argv):
        seen.append([(r["slug"], r["kind"], r["state"], r["task"]) for r in live.runs_for(HARP)])
        raise subprocess.TimeoutExpired(argv, 1)
    rn.run("acme_expense", requester=HARP, task_number=3913, launcher=launch)
    assert seen == [[("acme_expense", "server", "running", 3913)]]
    assert [r["state"] for r in live.runs_for(HARP)] == ["ended"]
    assert live.runs_for(ALEX) == []
    live.clear()


# App runs need the dedicated sandbox user; CI has none.
pytestmark = pytest.mark.usefixtures("sandbox_user")
