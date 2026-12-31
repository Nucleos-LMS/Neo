"""Security fixes: one focused test per finding.

- app scripts never run as the service user; secrets and /proc hidden.
- pane vault steps fill only on the entry's own site.
- .html attachments are served sandboxed (opaque origin).
- auto-continue never wakes as the task owner; no requester = no wake.
- vault share / site changes from a turn token need a human tap.
- password set, org settings and app owners are human taps.
- cross-origin cookie writes refused; egress can't reach Neo's own hosts.
- native-start escapes the provider.
- the desktop opens only https/http/mailto externally.
- the OSS default deploy branch is "main".
- bootstrap never turns multi-user on without turn isolation.
- voice and sms listen on loopback by default.

Hermetic. Paths are relative to this file: the promotion gate runs the suite
in a detached worktree.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.usefixtures("settings_there")

_REPO = Path(__file__).resolve().parents[3]
for _p in (str(_REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _read(rel: str) -> str:
    return (_REPO / rel).read_text(encoding="utf-8")


# --- app scripts -------------------------------------------------------------


def test_n1_app_run_refuses_without_dedicated_user(monkeypatch):
    from neo.domain import app_runner as ar

    def _missing(name):
        raise KeyError(name)

    monkeypatch.setattr(ar.pwd, "getpwnam", _missing)
    user, dedicated = ar.run_user()
    assert dedicated is False
    src = _read("neo/domain/app_runner.py")
    # The refusal sits before any launch, and the old run-as-echo fallback is gone.
    body = src.split("def run(slug", 1)[1]
    refuse_at = body.index("if not dedicated:")
    assert refuse_at < body.index("unit_argv(")
    assert "running as %r with the filesystem hidden" not in src


def test_n1_run_user_is_not_dedicated_when_it_is_the_service_user(monkeypatch):
    from neo.domain import app_runner as ar
    monkeypatch.setattr(ar.pwd, "getpwnam", lambda n: SimpleNamespace(pw_name=n))
    monkeypatch.setattr(ar, "RUN_USER", ar.FALLBACK_USER)
    assert ar.run_user()[1] is False
    monkeypatch.setattr(ar, "RUN_USER", "root")
    assert ar.run_user()[1] is False
    monkeypatch.setattr(ar, "RUN_USER", "neo-apps-test")
    assert ar.run_user() == ("neo-apps-test", True)


def test_n1_run_end_to_end_refuses(monkeypatch):
    from neo.domain import app_automations
    from neo.domain import app_runner as ar
    from neo.domain import org_apps
    monkeypatch.setattr(ar, "run_user", lambda: (ar.FALLBACK_USER, False))
    monkeypatch.setattr(org_apps, "get_spec", lambda slug: {"slug": slug})
    monkeypatch.setattr(org_apps, "granted_permissions", lambda slug: [])
    monkeypatch.setattr(org_apps, "pending_permissions", lambda slug, spec: [])
    monkeypatch.setattr(app_automations, "get_automation",
                        lambda slug: {"script": "def run(app): pass", "version": 1})
    launched = []
    res = ar.run("acme", requester=None, launcher=lambda *a, **k: launched.append(a))
    assert launched == []
    assert res.ok is False and res.status == "refused"
    # the refusal names the missing account and how to create it
    assert ar.RUN_USER in (res.error or "") and "install.sh" in (res.error or "")


def test_n1_unit_hides_secrets_and_proc(monkeypatch, tmp_path):
    from neo.domain import app_runner as ar
    argv = ar.unit_argv(run_dir=tmp_path / "run", unit="u", proxy_url="http://127.88.0.5:1",
                        kind="browser_session")
    joined = " ".join(argv)
    for want in ("ProtectProc=invisible", "ProcSubset=pid"):
        assert want in joined, want
    # A deployment outside the OS home dirs gets its env files hidden...
    data = tmp_path / "data"
    monkeypatch.setenv("NEO_DATA", str(data))
    monkeypatch.setenv("NEO_ENV_FILE", str(data / "neo.env"))
    monkeypatch.setattr(ar, "_OS_HOMES", (str(tmp_path / "oshome"),))
    svc = tmp_path / "svc"
    srv = " ".join(ar.secret_hiding_props(svc))
    for env in (svc / ".env", data / "neo.env"):
        assert f"InaccessiblePaths=-{env}" in srv, env
    # ...one under an OS home is already masked by the tmpfs (not named).
    home = tmp_path / "oshome" / "runner" / "neo"
    assert str(home) not in " ".join(ar.secret_hiding_props(home))


def test_n1_engine_delegate_refuses_without_dedicated_user(monkeypatch, tmp_path):
    from neo.core import engines
    from neo.domain import app_runner as ar
    monkeypatch.setattr(ar, "run_user", lambda: (ar.FALLBACK_USER, False))
    eng_name = sorted(engines.ENGINES)[0]
    eng = engines.ENGINES[eng_name]
    monkeypatch.setattr(type(eng), "find_binary", lambda self: "/bin/true", raising=False)
    monkeypatch.setattr(engines, "_engine_auth", lambda *a, **k: ({"k": "v"}, None))
    monkeypatch.setattr(engines, "_store", lambda: None)
    (tmp_path / ".git").mkdir()
    launched = []
    res = engines.delegate(eng_name, "do x", repo=tmp_path, workspace=tmp_path,
                           launcher=lambda argv: launched.append(argv))
    assert launched == []
    assert res.ok is False and res.status == "refused"
    assert ar.RUN_USER in (res.error or "") and "install.sh" in (res.error or ""), res


def test_n1_installers_create_the_app_user():
    inst = _read("neo/install/install.sh").replace("\\\n", " ")
    assert re.search(r'useradd --system[^\n]*"\$APP_USER"', inst)
    assert "NEO_APP_RUN_USER" in inst


# --- vault steps in the pane -------------------------------------------------


class _Frame:
    def __init__(self, url):
        self.url = url


class _Page:
    def __init__(self, url, frames=()):
        self.main_frame = _Frame(url)
        self.frames = [self.main_frame, *[_Frame(u) for u in frames]]
        self.url = url


@pytest.fixture
def bs_vault(monkeypatch):
    from neo.web.routes import browser_session as bs
    from neo.web.routes import vault as vr
    entries = {"login": {"url": "https://login.acme.com/signin"},
               "bare": {}, "card": {}}
    monkeypatch.setattr(vr, "_vault_module",
                        lambda: SimpleNamespace(get_entry_safe=lambda e: entries.get(e)))
    return bs


def test_n2_vault_step_refuses_off_site(bs_vault):
    bs = bs_vault
    assert bs._vault_site_refusal(_Page("https://evil.example/x"), "login",
                                  "vault_fill", human_tap=False) == "site_mismatch"
    assert bs._vault_site_refusal(_Page("https://evil.example/x"), "login",
                                  "vault_fill", human_tap=True) == "site_mismatch"
    # Same eTLD+1, other subdomain: allowed.
    assert bs._vault_site_refusal(_Page("https://www.acme.com/"), "login",
                                  "vault_signin", human_tap=False) is None
    # No site to pin to: only the human's own tap.
    assert bs._vault_site_refusal(_Page("https://x.com"), "bare", "vault_fill",
                                  human_tap=False) == "entry_has_no_site"
    assert bs._vault_site_refusal(_Page("https://x.com"), "card", "vault_card_fill",
                                  human_tap=False) == "needs_human_tap"
    assert bs._vault_site_refusal(_Page("https://x.com"), "card", "vault_card_fill",
                                  human_tap=True) is None


def test_n2_only_matching_frames_are_visible(bs_vault):
    bs = bs_vault
    page = _Page("https://acme.com/login", frames=["https://evil.example/frame",
                                                   "https://pay.acme.com/f"])
    scoped = bs._SiteScopedPage(page, {"acme.com"})
    assert [f.url for f in scoped.frames] == ["https://acme.com/login", "https://pay.acme.com/f"]
    page.main_frame.url = "https://evil.example/"
    assert scoped.frames == []
    with pytest.raises(PermissionError):
        scoped.main_frame  # noqa: B018


def test_n2_pane_step_refuses_before_reveal(bs_vault, monkeypatch):
    bs = bs_vault
    from neo.web.routes import vault as vr
    revealed = []
    v = SimpleNamespace(get_entry_safe=lambda e: {"url": "https://acme.com"},
                        reveal=lambda e: revealed.append(e) or {})
    monkeypatch.setattr(vr, "_vault_module", lambda: v)
    page = _Page("https://evil.example/login")
    out = asyncio.run(bs._pane_vault_step(lambda: page, lambda: None, "vault_fill",
                                          "login", {}))
    assert out["ok"] is False and out["error"] == "site_mismatch"
    assert revealed == []


# --- html attachments --------------------------------------------------------

ALEX = "alex@example.com"


class _FakeOAuthClient:
    def __init__(self, email):
        self.email = email

    async def authorize_access_token(self, request):
        return {"userinfo": {"email": self.email, "name": "T"}}


class _FakeOAuth:
    def __init__(self, email):
        self.email = email

    def create_client(self, name):
        return _FakeOAuthClient(self.email)


@pytest.fixture
def web_env(monkeypatch, tmp_path):
    pytest.importorskip("authlib")
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "delta.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ALEX)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://testserver")
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    return tmp_path


@pytest.fixture
def web_app(web_env):
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


def _signed_in(app, email=ALEX):
    from fastapi.testclient import TestClient
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth(email)
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return c


@pytest.fixture
def html_task(web_app, web_env, monkeypatch):
    import neo.web.routes.api as api_mod
    import neo.web.routes.tasks as tasks_mod
    ws = lambda t: web_env / f"task-{t['task_number']}"  # noqa: E731
    monkeypatch.setattr(api_mod, "_resolve_workspace", ws)
    monkeypatch.setattr(tasks_mod, "_resolve_workspace", ws)
    now = int(time.time())
    n, _ = web_app.state.store.get_or_create_task(
        thread_ts=f"thr-{now}", session_uuid="s", conversation_id="c",
        local_task_id="1", user_message="files", now=now,
        task_kind="dm_claude", owner_email=ALEX)
    d = web_env / f"task-{n}" / "attachments"
    d.mkdir(parents=True)
    (d / "page.html").write_text('<script>fetch("/api/me")</script><img src="logo.png">')
    (d / "old.htm").write_text("<p>x</p>")
    (d / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return n


@pytest.mark.parametrize("name", ["page.html", "old.htm"])
def test_n3_html_attachment_is_sandboxed(web_app, html_task, name):
    c = _signed_in(web_app)
    r = c.get(f"/api/tasks/{html_task}/attachments/{name}")
    assert r.status_code == 200, r.text
    assert "/attachments/~v/" in str(r.url)
    csp = r.headers.get("content-security-policy", "")
    assert csp.split(";")[0].split()[:1] == ["sandbox"], csp
    assert "allow-same-origin" not in csp
    # A sibling resolves under the same capability path, without a cookie.
    sib = str(r.url).rsplit("/", 1)[0] + "/logo.png"
    from fastapi.testclient import TestClient
    anon = TestClient(web_app, base_url="https://testserver")
    assert anon.get(sib).status_code == 200


def test_n3_html_download_still_works(web_app, html_task):
    c = _signed_in(web_app)
    r = c.get(f"/api/tasks/{html_task}/attachments/page.html?download=1",
              follow_redirects=False)
    assert r.status_code == 200, r.text
    assert "attachment" in r.headers.get("content-disposition", "")
    assert b"fetch" in r.content


def test_n3_view_token_is_bound_to_the_task(web_app, html_task):
    c = _signed_in(web_app)
    r = c.get(f"/api/tasks/{html_task}/attachments/page.html", follow_redirects=False)
    assert r.status_code == 302
    loc = r.headers["location"]
    other = loc.replace(f"/tasks/{html_task}/", f"/tasks/{html_task + 1}/")
    from fastapi.testclient import TestClient
    anon = TestClient(web_app, base_url="https://testserver")
    assert anon.get(other).status_code in (403, 404)
    assert anon.get(loc.replace("/~v/", "/~v/x")).status_code in (403, 404)


# --- auto-continue -----------------------------------------------------------


def test_n4_schedule_without_requester_never_wakes(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "ac.db"))
    from neo.core import auto_continue as ac
    res = ac.schedule(5, reason="r", user_email=None)
    assert res["status"] == ac.FAILED
    assert "requester" in res["error"]
    src = _read("neo/core/auto_continue.py")
    assert "owner_email" not in src.split("def schedule(", 1)[1].split("\ndef ", 1)[0]


def test_n4_epilogue_passes_the_requester():
    src = _read("neo/core/turn_epilogue.py")
    assert src.count("user_email=requester") >= 2
    assert "requester=requester" in _read("neo/core/runner.py")


# --- human-tap writes --------------------------------------------------------

OWNER = "alex@example.com"
LOOP = ("127.0.0.1", 51000)


@pytest.fixture
def vault_app(monkeypatch, tmp_path):
    pytest.importorskip("authlib")
    pytest.importorskip("cryptography")
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "vault.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{OWNER},jordan@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", OWNER)
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    monkeypatch.delenv("NEO_TURN_API_AUTH", raising=False)
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    from cryptography.fernet import Fernet
    (creds / "vault_master.key").write_bytes(Fernet.generate_key())
    (creds / "vault_enabled.flag").write_text("")
    from neo.web import turn_auth
    turn_auth._AUDITED.clear()
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    base = getattr(a.state.store, "_base", None) or a.state.store
    for email, role in ((OWNER, "super_admin"), ("jordan@example.com", "member")):
        base.add_invited_user(email, role=role)
        base.set_user_role(email, role)
    tn, _ = base.get_or_create_task(
        thread_ts="web-o", session_uuid="u-o", conversation_id=None,
        local_task_id="web-o", user_message="vault", now=1000,
        task_kind="dm_claude", owner_email=OWNER)
    from neo.core import vault
    eid = vault.add_entry("Acme", "login", url="https://acme.example",
                          username="ops", password="pw-x", owner=OWNER)["id"]
    a.state._t = {"tn": tn, "eid": eid}
    return a


def _turn_client(app):
    from fastapi.testclient import TestClient
    from neo.core import turn_principal as tp
    c = TestClient(app, base_url="http://127.0.0.1:8443", client=LOOP)
    return c, {"accept": "application/json", tp.HEADER: tp.mint(app.state._t["tn"], OWNER)}


def test_n5_turn_cannot_share_or_move_sites(vault_app):
    eid = vault_app.state._t["eid"]
    c, hdr = _turn_client(vault_app)
    assert c.post(f"/api/vault/{eid}/share", headers=hdr,
                  json={"email": "jordan@example.com"}).status_code == 403
    assert c.post(f"/api/vault/{eid}/sites", headers=hdr,
                  json={"url": "https://evil.example"}).status_code == 403
    assert c.patch(f"/api/vault/{eid}", headers=hdr,
                   json={"url": "https://evil.example"}).status_code == 403
    from neo.core import vault
    assert "evil" not in json.dumps(vault.get_entry_safe(eid))


def test_n5_turn_cannot_rename_a_login_either(vault_app):
    """The name is what the person reads when they are asked to let it be used."""
    eid = vault_app.state._t["eid"]
    c, hdr = _turn_client(vault_app)
    r = c.patch(f"/api/vault/{eid}", headers=hdr, json={"label": "Acme 2"})
    assert r.status_code == 403, r.text


def test_n5_route_level_refusal_without_the_tap_list(monkeypatch):
    # Defence in depth: the vault routes refuse a turn even if the
    # HUMAN_TAP_ROUTES entry were removed.
    from neo.web.routes import vault as vr
    req = SimpleNamespace(session={"user": {"provider": "turn-token"}},
                          url=SimpleNamespace(path="/api/vault/1/share"))
    assert vr._tap_only(req, "share").status_code == 403
    src = _read("neo/web/routes/vault.py")
    for fn in ("api_vault_share", "api_vault_add_site"):
        body = src.split(f"async def {fn}(", 1)[1].split("\nasync def ", 1)[0]
        assert "_tap_only(request" in body, fn


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/org/users/someone@example.com/password"),
    ("DELETE", "/api/org/users/someone@example.com/password"),
    ("PATCH", "/api/org/settings"),
    ("PUT", "/api/org/home-template"),
    ("PATCH", "/api/org/teams-channels"),
    ("POST", "/api/org/apps/acme/owners"),
    ("DELETE", "/api/org/apps/acme/owners/x@example.com"),
    ("POST", "/api/vault/7/share"),
    ("POST", "/api/vault/7/sites"),
])
def test_n6_new_admin_writes_are_human_taps(method, path):
    from neo.web import turn_auth
    assert turn_auth.is_human_tap(method, path)


def test_n6_reads_stay_open():
    from neo.web import turn_auth
    assert not turn_auth.is_human_tap("GET", "/api/org/settings")
    assert not turn_auth.is_human_tap("GET", "/api/vault/7/shares")


# --- cross-origin writes and egress ------------------------------------------


def _hdrs(**kw):
    return {k.replace("_", "-"): v for k, v in kw.items()}


def test_n7_origin_ok(monkeypatch):
    from neo.web import origin_guard as og
    monkeypatch.delenv("NEO_ALLOWED_ORIGINS", raising=False)
    h = "neo.example.org"
    assert og.origin_ok(_hdrs(host=h))
    assert og.origin_ok(_hdrs(host=h, origin=f"https://{h}"))
    assert og.origin_ok(_hdrs(host="127.0.0.1:8443", x_forwarded_host=h, origin=f"https://{h}"))
    assert not og.origin_ok(_hdrs(host=h, origin="https://evil.example"))
    assert not og.origin_ok(_hdrs(host=h, origin=f"https://acme.apps.{h}"))
    assert not og.origin_ok(_hdrs(host=h, origin="null"))
    monkeypatch.setenv("NEO_ALLOWED_ORIGINS", "http://localhost:5173")
    assert og.origin_ok(_hdrs(host=h, origin="http://localhost:5173"))


def test_n7_middleware_refuses_cookie_cross_origin_writes():
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from neo.web.origin_guard import OriginGuardMiddleware

    async def ok(request):
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/w", ok, methods=["GET", "POST"])])
    app.add_middleware(OriginGuardMiddleware)
    c = TestClient(app, base_url="https://neo.example.org")
    ck = {"cookie": "vulcan_session=abc"}
    evil = {"origin": "https://x.apps.neo.example.org"}
    assert c.post("/w", headers={**ck, **evil}).status_code == 403
    assert c.post("/w", headers={**ck, "origin": "https://neo.example.org"}).status_code == 200
    assert c.post("/w", headers=ck).status_code == 200           # no Origin: non-browser
    assert c.post("/w", headers=evil).status_code == 200         # no cookie: nothing to ride
    assert c.get("/w", headers={**ck, **evil}).status_code == 200  # reads pass


def test_n7_app_wires_the_guard_and_the_browser_ws_checks_origin():
    assert "OriginGuardMiddleware" in _read("neo/web/app.py")
    src = _read("neo/web/routes/browser_session.py")
    body = src.split("async def browser_session_ws(", 1)[1].split("\nasync def ", 1)[0]
    assert body.index("_origin_ok(ws.headers)") < body.index("if not user:")


def test_n7_browser_session_ws_refuses_foreign_origin(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.middleware.sessions import SessionMiddleware
    from neo.web.routes import browser_session as bs
    monkeypatch.setattr(bs, "_social_browser", lambda: SimpleNamespace(PLATFORMS={}))
    app = FastAPI()
    app.include_router(bs.router)
    app.add_middleware(SessionMiddleware, secret_key="t")
    c = TestClient(app, base_url="http://neo.example.org")
    with c.websocket_connect("/ws/browser-session/acme",
                             headers={"origin": "https://a.apps.neo.example.org"}) as ws:
        msg = json.loads(ws.receive_text())
    assert msg["t"] == "error" and "can't open" in msg["msg"]


def test_n7_egress_domains_cannot_cover_neo(monkeypatch):
    from neo.core import public_urls
    from neo.domain import app_egress_proxy as pxy
    from neo.domain import org_apps
    monkeypatch.setattr(public_urls, "host", lambda: "neo.example.org")
    monkeypatch.setattr(public_urls, "legacy_hosts", lambda: [])
    monkeypatch.setattr(public_urls, "feed_host", lambda: "")
    monkeypatch.setattr(public_urls, "apps_base_domain", lambda: "")
    monkeypatch.setattr(public_urls, "apps_host_template", lambda: "{slug}.apps.neo.example.org")
    for d in ("example.org", "neo.example.org", "apps.neo.example.org", "x.apps.neo.example.org"):
        assert org_apps._covers_neo_host(d), d
    assert not org_apps._covers_neo_host("acme.com")
    # The proxy refuses a protected host even if a stored record names it.
    assert pxy.allowed("acme.com", {"acme.com"})
    assert not pxy.allowed("x.apps.neo.example.org", {"example.org"})
    assert not pxy.allowed("neo.example.org", {"example.org"})
    assert pxy.allowed("www.example.org", {"example.org"})   # same parent, not Neo


# --- native-start ------------------------------------------------------------


def test_n9_native_start_escapes_provider():
    from neo.web.routes import auth
    r = auth.native_auth_start(SimpleNamespace(session={}), "<script>x</script>", n="")
    assert r.status_code == 404
    assert b"<script>" not in r.body and b"&lt;script&gt;" in r.body


# --- external links ----------------------------------------------------------


def test_n10_desktop_open_external_allowlist():
    main = _read("desktop/main.js")
    rules = _read("desktop/window_rules.js")
    # One way out, which every window's rules use; neither file goes around it.
    assert "shell.openExternal" not in main and "shell" not in rules
    assert main.count("openExternal: (url) => openExternalSafe(shell, url)") == 1
    assert main.count("openExternalSafe") == 2  # the import and that one use
    pkg = json.loads(_read("desktop/package.json"))
    assert "external_url.js" in pkg["build"]["files"]
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    js = ("const m=require(process.argv[1]);"
          "console.log(JSON.stringify(['https://a.b','http://a.b','mailto:x@y',"
          "'file:///etc/passwd','smb://h/s','javascript:alert(1)','ms-settings:',"
          "'not a url'].map(m.isSafeExternal)))")
    out = subprocess.run([node, "-e", js, str(_REPO / "desktop" / "external_url.js")],
                         capture_output=True, text=True, timeout=30)
    assert json.loads(out.stdout) == [True, True, True, False, False, False, False, False]


# --- default deploy branch ---------------------------------------------------


def test_o2_default_deploy_branch_is_main(monkeypatch, tmp_path):
    from neo.core import config
    monkeypatch.delenv("NEO_DEPLOY_BRANCH", raising=False)
    monkeypatch.delenv("ECHO_DEPLOY_BRANCH", raising=False)
    monkeypatch.delenv("NEO_DEPLOY_BRANCHES", raising=False)
    monkeypatch.delenv("ECHO_DEPLOY_BRANCHES", raising=False)
    assert config.deploy_branch(str(tmp_path)) == "main"
    assert config.deploy_branches(str(tmp_path)) == ("main",)
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "DEPLOY_BRANCH").write_text("trunk/x\n")
    assert config.deploy_branch(str(tmp_path)) == "trunk/x"
    assert config.deploy_branches(str(tmp_path)) == ("trunk/x", "main")
    (tmp_path / "deploy" / "DEPLOY_BRANCH").write_text("../evil\n")
    assert config.deploy_branch(str(tmp_path)) == "main"
    monkeypatch.setenv("NEO_DEPLOY_BRANCH", "envbranch")
    assert config.deploy_branch(str(tmp_path)) == "envbranch"


def test_o2_stdlib_copies_agree(monkeypatch, tmp_path):
    monkeypatch.delenv("NEO_DEPLOY_BRANCH", raising=False)
    monkeypatch.delenv("ECHO_DEPLOY_BRANCH", raising=False)
    sys.path.insert(0, str(_REPO / "tools"))
    try:
        import tree_drift
    finally:
        sys.path.remove(str(_REPO / "tools"))
    assert tree_drift._deploy_branch_default(tmp_path) == "main"
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "DEPLOY_BRANCH").write_text("trunk/x\n")
    assert tree_drift._deploy_branch_default(tmp_path) == "trunk/x"
    np_src = _read("tools/neo_promote.py")
    # An installed Neo ships from its own "local" branch; a checkout, as here,
    # still takes the default from the tree.
    assert re.search(r"^DEPLOY_BRANCH = .*\b_deploy_branch_default\(REPO\)$", np_src, re.M)


def test_o2_shell_default_is_main(tmp_path):
    script = ('REPO="$1"; DEPLOY_BRANCH=' +
              re.search(r'^DEPLOY_BRANCH=(".*")$', _read("tools/selfmod_worktree.sh"),
                        re.M).group(1) +
              '; DEPLOY_BRANCH="${DEPLOY_BRANCH:-main}"; echo "$DEPLOY_BRANCH"')
    env = {"PATH": "/usr/bin:/bin"}
    out = subprocess.run(["bash", "-c", script, "x", str(tmp_path)], env=env,
                         capture_output=True, text=True).stdout.strip()
    assert out == "main"
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "DEPLOY_BRANCH").write_text("trunk/x\n")
    out = subprocess.run(["bash", "-c", script, "x", str(tmp_path)], env=env,
                         capture_output=True, text=True).stdout.strip()
    assert out == "trunk/x"


# --- bootstrap multi-user ----------------------------------------------------


def test_o4_bootstrap_multi_user_only_with_turn_isolation():
    src = _read("neo/install/install.sh")
    env_fn = src.split("step_env()", 1)[1].split("\n}\n", 1)[0]
    assert "VULCAN_MULTI_USER 1" not in env_fn, "step_env must not turn multi-user on unconditionally"
    pool_fn = src.split("step_turn_pool()", 1)[1].split("\n}\n", 1)[0]
    on = pool_fn.index("VULCAN_MULTI_USER 1")
    gate = pool_fn.rfind("TURN_POOL_OK", 0, on)
    assert gate != -1, "multi-user must sit behind the turn-pool check"
    assert "NEO_TURN_USERS 1" in pool_fn and "VULCAN_MULTI_USER 0" in pool_fn
    assert "turn_users_provision.sh" in src


# --- voice and sms bind address ----------------------------------------------


def test_o5_listeners_default_to_loopback(monkeypatch):
    for v in ("NEO_VOICE_HOST", "ECHO_VOICE_HOST", "VOICE_HOST", "NEO_SMS_HOST", "SMS_HOST"):
        monkeypatch.delenv(v, raising=False)
    for rel in ("neo/channels/voice/server.py", "neo/channels/sms_handler.py"):
        assert 'host="0.0.0.0"' not in _read(rel), rel
    sms = _read("neo/channels/sms_handler.py")
    ns: dict = {"_env": lambda n, d="": __import__("os").environ.get(n, d).strip()}
    exec(re.search(r"def listen_host\(\) -> str:\n(?:    .*\n)+", sms).group(0), ns)  # noqa: S102
    assert ns["listen_host"]() == "127.0.0.1"
    monkeypatch.setenv("NEO_SMS_HOST", "0.0.0.0")
    assert ns["listen_host"]() == "0.0.0.0"
    voice = _read("neo/channels/voice/server.py")
    vns: dict = {"os": __import__("os")}
    exec(re.search(r"def listen_host\(\) -> str:\n(?:    .*\n)+", voice).group(0), vns)  # noqa: S102
    assert vns["listen_host"]() == "127.0.0.1"
    monkeypatch.setenv("NEO_VOICE_HOST", "0.0.0.0")
    assert vns["listen_host"]() == "0.0.0.0"
