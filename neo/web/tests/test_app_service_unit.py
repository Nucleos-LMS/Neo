"""kind="service" apps: the generated systemd units, the release export and
the health probe.

Installing a unit needs a box, so none of this touches systemd — the unit
text is rendered by a pure function and every property that matters is
asserted on the string. The three things worth engineering against, and
therefore worth pinning:

* the sandbox is app_runner's HARDENING verbatim, never a second copy that
  drifts;
* ``IPAddressDeny=any`` is on the app and OFF its egress sidecar, which is
  the whole reason the sidecar is a separate unit (the filter is applied to
  the cgroup, so a proxy inside the app's own unit would be blocked exactly
  as hard as the app);
* a service is "up" when it ANSWERS, not when systemd says active —
  ``Restart=always`` fires on process exit and this codebase's prod failures
  have been hangs.
"""
from __future__ import annotations

import http.server
import json
import importlib
import os
import socket
import shutil
import subprocess
import sys
from neo.web.tests._modswap import modswap as _modswap  # noqa: E402
import threading
import types
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("settings_there")

_ROOT = Path(__file__).resolve().parents[3]
_BOOT_DIR = _ROOT / "neo" / "domain" / "app_bootstrap"
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

OWNER = "alex@example.com"
SLUG = "hello_service"
SPEC = {"slug": SLUG, "display_name": "Hello Service", "kind": "service",
        "identity_mode": "org", "category": "Internal",
        "start_command": "node server.mjs", "health_path": "/healthz",
        "db": "sqlite", "api_base_url": "https://api.clickup.com/api/v2",
        "egress_domains": ["example.com"]}
SERVER = b"console.log('hi')\n"


@pytest.fixture()
def mods(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "svc.db"))
    monkeypatch.setenv("ECHO_APP_SERVICE_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("ECHO_APP_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("NEO_HOME", str(_ROOT))
    from neo.domain import org_apps
    from neo.domain import app_ui
    from neo.domain import app_runner
    from neo.domain import app_service
    for m in (org_apps, app_ui, app_runner, app_service):
        importlib.reload(m)
    # The ports of the machine the tests run on are not theirs to depend on.
    monkeypatch.setattr(app_service.app_ports, "in_use", set)
    org_apps.add_app(dict(SPEC), created_by=OWNER)
    app_ui.put_file(SLUG, "server.mjs", SERVER, actor=OWNER)
    return org_apps, app_ui, app_service


def _unit(mods, **kw) -> str:
    org_apps, _, app_service = mods
    port = org_apps.assign_service_port(SLUG)
    return app_service.unit_text(SLUG, org_apps.get_spec(SLUG), port=port, **kw)


def _egress(mods, **kw) -> str:
    org_apps, _, app_service = mods
    port = org_apps.assign_service_port(SLUG)
    return app_service.egress_unit_text(SLUG, org_apps.get_spec(SLUG), port=port, **kw)


# ------------------------------------------------------------ the unit ----

def test_unit_is_long_lived_not_a_run(mods):
    u = _unit(mods)
    assert "Type=simple" in u
    assert "Restart=always" in u
    # app_runner caps a run; this kind is supposed to still be here tomorrow.
    assert "RuntimeMaxSec" not in u


def test_unit_reuses_app_runner_hardening_verbatim(mods):
    """A second copy of the sandbox policy is a second thing to forget."""
    from neo.domain import app_runner
    u = _unit(mods)
    # The ONE deliberate difference : loopback is narrowed to
    # the app's own address, never left at 127.0.0.0/8.
    missing = [p for p in app_runner.HARDENING
               if p not in u and not p.startswith("IPAddressAllow=")]
    assert missing == [], f"service unit dropped hardening: {missing}"
    assert "IPAddressAllow=127.0.0.0/8 ::1" not in u


def test_unit_runs_as_a_uid_of_its_own_not_a_shared_one(mods):
    """The measurement behind this: under one shared uid for every service
    app, app A read app B's 0600 sqlite file. Mode bits cannot
    separate two processes running as the same person."""
    _, _, app_service = mods
    u = _unit(mods)
    assert "DynamicUser=yes" in u
    assert f"User={app_service.unit_user(SLUG)}" in u
    from neo.core import paths
    assert f"User={paths.apps_user()}" not in u


def test_the_app_and_its_proxy_are_different_people(mods):
    """The sidecar holds the app's allow-list, not its data."""
    _, _, app_service = mods
    assert app_service.unit_user(SLUG) != app_service.unit_user(SLUG, egress=True)
    assert f"User={app_service.unit_user(SLUG, egress=True)}" in _egress(mods)


def test_a_long_slug_still_produces_a_name_systemd_will_accept(mods):
    """32 characters fails the unit outright ("Failed to spawn 'start' task:
    Invalid argument"), and a slug may be 41 — measured on this box."""
    _, _, app_service = mods
    long_a = "a" * 41
    long_b = "a" * 40 + "b"
    for slug in (long_a, long_b):
        for egress in (False, True):
            assert len(app_service.unit_user(slug, egress=egress)) <= 31
    # Two long slugs sharing a prefix must not collapse onto one identity —
    # that is the shared-uid hole again, reached by truncation.
    assert app_service.unit_user(long_a) != app_service.unit_user(long_b)


def test_namespaces_are_restricted_for_a_service_but_not_for_the_runner(mods):
    """A service is a server. The runner tier drives Chromium, whose sandbox
    needs CLONE_NEWUSER, so this directive belongs on one tier only."""
    from neo.domain import app_runner
    assert "RestrictNamespaces=yes" in _unit(mods)
    assert "RestrictNamespaces=yes" in _egress(mods)
    assert not [p for p in app_runner.HARDENING if p.startswith("RestrictNamespaces")]


def test_unit_hides_echo_and_binds_back_only_the_app(mods):
    _, _, app_service = mods
    u = _unit(mods)
    assert "TemporaryFileSystem=/root" in u and "TemporaryFileSystem=/home" in u  # install-path-ok: sandbox hardening hides the host's /root and /home
    binds = [ln.split("=", 1)[1] for ln in u.splitlines()
             if ln.startswith("BindReadOnlyPaths=")]
    # the CURRENT release only — not the releases root. An app has no
    # business reading the tree it is about to be rolled back to.
    assert f"{app_service.current_dir(SLUG)}:{app_service.IN_RELEASE}" in binds
    assert str(app_service.releases_root(SLUG)) not in binds
    assert "BindPaths=" not in u, "nothing writable is bound in by hand"


def test_the_writable_dir_is_systemds_not_one_echo_made(mods):
    """Neo runs as the service user, each app as its own DynamicUser. A directory created
    here would be owned by the wrong user, and the fixes for that are a
    chown Neo has no sudo for or a world-writable mode. StateDirectory is
    created by systemd as root and chowned to User=."""
    _, _, app_service = mods
    u = _unit(mods)
    assert f"StateDirectory=neo-app-{SLUG}" in u
    assert "StateDirectoryMode=0700" in u
    assert "ReadWritePaths=" not in u
    # and Neo never pre-creates it
    app_service.export_files(SLUG)
    assert not app_service.state_dir(SLUG).exists()


def test_execstart_execs_so_the_shell_is_replaced(mods):
    """Without `exec`, systemd watches /bin/sh: SIGTERM stops the wrapper and
    the real server is orphaned."""
    u = _unit(mods)
    line = next(ln for ln in u.splitlines() if ln.startswith("ExecStart="))
    assert line == "ExecStart=/bin/sh -c 'exec node server.mjs'"


def test_port_comes_from_echo_not_the_record(mods):
    org_apps, _, app_service = mods
    port = org_apps.assign_service_port(SLUG)
    lo, hi = org_apps.SERVICE_PORT_RANGE
    assert lo <= port <= hi
    assert f"Environment=PORT={port}" in app_service.unit_text(
        SLUG, org_apps.get_spec(SLUG), port=port)


def test_start_command_with_a_newline_cannot_smuggle_unit_directives(mods):
    """The unit file is INI: a newline in a record field would otherwise add
    directives (ExecStartPost=, User=root) to a file Neo writes as root."""
    org_apps, _, app_service = mods
    spec = dict(org_apps.get_spec(SLUG))
    spec["start_command"] = "node server.mjs\nExecStartPost=/bin/sh -c 'id > /tmp/pwn'"
    with pytest.raises(ValueError):
        app_service.unit_text(SLUG, spec, port=18500)


# ----------------------------------------------------------- the egress ---

def test_app_is_ip_denied_and_its_proxy_is_not(mods):
    """The one intentional difference between the two units."""
    app, egress = _unit(mods), _egress(mods)
    assert "IPAddressDeny=any" in app
    addr = mods[2].service_addr(mods[0].assign_service_port(SLUG))
    assert f"IPAddressAllow={addr}/32 127.0.0.53/32" in app
    assert "IPAddressDeny" not in egress


def test_egress_unit_keeps_every_other_hardening_line(mods):
    from neo.domain import app_runner
    egress = _egress(mods)
    expected = [p for p in app_runner.HARDENING if not p.startswith("IPAddress")]
    assert [p for p in expected if p not in egress] == []


def test_app_points_at_its_own_proxy_on_a_derived_port(mods):
    org_apps, _, app_service = mods
    port = org_apps.assign_service_port(SLUG)
    u = app_service.unit_text(SLUG, org_apps.get_spec(SLUG), port=port)
    addr = app_service.service_addr(port)
    assert f"Environment=HTTPS_PROXY=http://{addr}:{port + 100}" in u
    assert f"Environment=NO_PROXY={addr}" in u
    # derived, so the proxy range cannot overlap the service range
    lo, hi = org_apps.SERVICE_PORT_RANGE
    assert app_service.egress_port(hi) > hi and app_service.egress_port(lo) > hi


def test_node_gets_the_proxy_preload_because_core_ignores_http_proxy(mods):
    u = _unit(mods)
    # QUOTED. The unquoted form is what systemd splits on the space, and
    # this assertion used to pin the broken string: the test passed while
    # the preload never loaded.
    _, _, app_service = mods
    assert ('Environment="NODE_OPTIONS=--require '
            f'{app_service.IN_BOOTSTRAP}"') in u
    assert f"app_bootstrap/app_proxy_bootstrap.cjs:{app_service.IN_BOOTSTRAP}" in u


def test_egress_allow_list_is_the_records_own_domains(mods):
    e = _egress(mods)
    line = next(ln for ln in e.splitlines() if ln.startswith("Environment=ECHO_EGRESS_DOMAINS="))
    domains = line.split("=", 2)[2].split(",")
    assert domains == sorted(domains), "sorted, so the unit text is stable"
    assert set(domains) == {"clickup.com", "example.com"}


def test_the_app_requires_its_proxy(mods):
    """A service that outlives its allow-list has no egress and no error."""
    u = _unit(mods)
    assert f"Requires=neo-app-{SLUG}-egress.service" in u
    assert f"After=neo-app-{SLUG}-egress.service" in u


def test_the_two_unit_names_cannot_collide(mods):
    """A slug may not contain '-' (org_apps._SLUG_RE), so no slug can name
    another app's egress unit — the sudo globs are broad, the NAMES are not."""
    org_apps, _, app_service = mods
    assert app_service.egress_unit_name(SLUG) == f"neo-app-{SLUG}-egress.service"
    for bad in ("../../etc/passwd", "foo.service", "a@b", "foo/bar", "", "Foo", "a-b"):
        with pytest.raises(ValueError):
            app_service.egress_unit_name(bad)


# ----------------------------------------------------------- the export ---

def test_export_materialises_the_record_and_swaps_current(mods):
    _, app_ui, app_service = mods
    rel = app_service.export_files(SLUG)
    assert (rel / "server.mjs").read_bytes() == SERVER
    cur = app_service.current_dir(SLUG)
    assert cur.is_symlink() and cur.resolve() == rel.resolve()
    assert (cur / "server.mjs").read_bytes() == SERVER


def test_a_second_export_is_a_new_tree_not_an_edit_in_place(mods):
    """A running process keeps the inode it started with; nothing is ever
    rewritten underneath a live service."""
    _, app_ui, app_service = mods
    first = app_service.export_files(SLUG)
    app_ui.put_file(SLUG, "server.mjs", b"console.log('v2')\n", actor=OWNER)
    second = app_service.export_files(SLUG)
    assert first != second
    assert (first / "server.mjs").read_bytes() == SERVER      # untouched
    assert (second / "server.mjs").read_bytes() == b"console.log('v2')\n"
    assert app_service.current_dir(SLUG).resolve() == second.resolve()


def test_export_leaves_no_partial_tree_under_current(mods):
    _, _, app_service = mods
    app_service.export_files(SLUG)
    leftovers = list(app_service.releases_root(SLUG).glob("*.partial"))
    assert leftovers == []


def test_export_refuses_an_app_with_no_files(mods):
    _, app_ui, app_service = mods
    app_ui.delete_file(SLUG, "server.mjs", actor=OWNER)
    with pytest.raises(ValueError):
        app_service.export_files(SLUG)


def test_state_lives_outside_every_release_tree(mods):
    """A swap replaces the code; it must not be able to touch the sqlite
    file, so the writable dir cannot sit under the thing being swapped."""
    _, app_ui, app_service = mods
    first = app_service.export_files(SLUG)
    app_ui.put_file(SLUG, "server.mjs", b"console.log('v2')\n", actor=OWNER)
    second = app_service.export_files(SLUG)
    state = app_service.state_dir(SLUG)
    for tree in (first, second, app_service.releases_root(SLUG), app_service.app_root(SLUG)):
        assert tree not in state.parents and state != tree


def test_a_native_addon_is_exported_into_the_release_tree(mods):
    """The other half of allowing ``.node`` for service apps: the web refuses
    it (test_app_ui_surfaces) but the app's own process must find it on disk.
    0444 is enough — dlopen needs the file readable, not executable."""
    _, app_ui, app_service = mods
    addon = b"\x7fELF\x02\x01\x01" + b"addon" * 16
    app_ui.put_file(SLUG, "better_sqlite3.node", addon, actor=OWNER)
    rel = app_service.export_files(SLUG)
    exported = rel / "better_sqlite3.node"
    assert exported.read_bytes() == addon
    assert oct(exported.stat().st_mode)[-3:] == "444"


def test_release_tree_is_readable_by_the_other_user_and_no_more(mods):
    """The service runs as the app's own uid and the export is written by the service user."""
    _, _, app_service = mods
    rel = app_service.export_files(SLUG)
    assert oct(rel.stat().st_mode)[-3:] == "755"
    assert oct((rel / "server.mjs").stat().st_mode)[-3:] == "444"


# ----------------------------------------------------------- the health ---

class _Quiet(http.server.BaseHTTPRequestHandler):
    code = 200

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(self.code)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


@pytest.fixture()
def live_port():
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Quiet)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


@pytest.fixture()
def live_service_port(mods, monkeypatch):
    """A server on the port's OWN derived address, where a plain service
    listens."""
    app_service = mods[2]
    # The server below runs as the test's own user: so does "the unit".
    monkeypatch.setattr(app_service, "_unit_facts", lambda unit: {
        "ActiveState": "active", "UID": str(os.getuid())})
    import random
    for _ in range(50):
        p = random.randint(20000, 60000)
        try:
            srv = http.server.HTTPServer((app_service.service_addr(p), p), _Quiet)
        except OSError:
            continue
        break
    else:
        pytest.skip("no free port on a 127.89 address")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield p
    srv.shutdown()


def _dead_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_probe_says_ok_when_the_service_answers(mods, live_service_port):
    _, _, app_service = mods
    r = app_service.probe(SLUG, SPEC, port=live_service_port)
    assert r["ok"] and r["status"] == 200 and r["url"].endswith("/healthz")


def test_probe_never_raises_on_a_dead_port(mods):
    """A probe that throws is a probe the caller wraps and then gets wrong."""
    _, _, app_service = mods
    r = app_service.probe(SLUG, SPEC, port=_dead_port(), timeout=1)
    assert r["ok"] is False and r["error"] and r["url"]


def test_health_failure_is_not_a_5xx_only_rule(mods, live_service_port):
    _, _, app_service = mods
    _Quiet.code = 503
    try:
        r = app_service.probe(SLUG, SPEC, port=live_service_port)
        assert r["ok"] is False and "503" in r["error"]
    finally:
        _Quiet.code = 200


def test_wait_healthy_gives_up_and_says_how_long(mods):
    _, _, app_service = mods
    r = app_service.wait_healthy(SLUG, SPEC, port=_dead_port(), timeout_s=1)
    assert r["ok"] is False and "gave up after 1s" in r["error"]


# --------------------------------------------- the Node proxy preload ----

NODE = shutil.which("node") or "/usr/bin/node"
needs_node = pytest.mark.skipif(not Path(NODE).exists(), reason="no node on this box")


@needs_node
def test_preload_installs_a_tunnelling_agent_for_node_https():
    """Nothing in Node core honours HTTP_PROXY — not node:https, not fetch.
    The preload is what makes the proxy real for the http(s) path."""
    boot = _BOOT_DIR / "app_proxy_bootstrap.cjs"
    r = subprocess.run(
        [NODE, "--require", str(boot), "-e",
         "const h=require('node:https');console.log(h.globalAgent.constructor.name)"],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "HTTPS_PROXY": "http://127.0.0.1:18600", "NO_PROXY": "127.0.0.1"})
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "TunnelAgent"


@needs_node
def test_preload_makes_unproxyable_fetch_loud_instead_of_hanging():
    """Node 20 compiles undici in and userland cannot reach it, so a global
    fetch() is NOT proxied — under IPAddressDeny it would hang to its own
    timeout. Silent-and-slow is the worst failure; this makes it immediate."""
    boot = _BOOT_DIR / "app_proxy_bootstrap.cjs"
    r = subprocess.run(
        [NODE, "--require", str(boot), "-e",
         "fetch('https://example.com/').then(()=>console.log('NOT CAUGHT'),"
         "e=>console.log('REJECTED', e.message.slice(0,40)))"],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "HTTPS_PROXY": "http://127.0.0.1:18600", "NO_PROXY": "127.0.0.1"})
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("REJECTED"), r.stdout


@needs_node
def test_preload_finds_undici_in_the_release_tree_and_routes_fetch(tmp_path):
    """The hook has to resolve from the APP's tree, not from beside itself.

    The preload is bind-mounted at app_service.IN_BOOTSTRAP, so a
    bare require('undici') searches that dir's node_modules and upwards
    and finds nothing no matter what the app ships — the branch was dead on
    arrival until it resolved against ECHO_APP_RELEASE.
    """
    rel = tmp_path / "release"
    pkg = rel / "node_modules" / "undici"
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text('{"name":"undici","main":"index.js"}')
    (pkg / "index.js").write_text(
        "let seen=null;\n"
        "class ProxyAgent{constructor(u){seen=u;}}\n"
        "module.exports={ProxyAgent,setGlobalDispatcher(d){"
        "  globalThis.__ECHO_DISPATCHED__=seen;}};\n"
    )
    boot = _BOOT_DIR / "app_proxy_bootstrap.cjs"
    r = subprocess.run(
        [NODE, "--require", str(boot), "-e",
         "console.log(process.env.ECHO_EGRESS_READY,"
         "globalThis.__ECHO_DISPATCHED__)"],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "HTTPS_PROXY": "http://127.0.0.1:18600",
             "NO_PROXY": "127.0.0.1", "ECHO_APP_RELEASE": str(rel)})
    assert r.returncode == 0, r.stderr
    # The app's own ProxyAgent was constructed with the proxy URL, and fetch
    # was left alone rather than wrapped in the loud rejector.
    assert r.stdout.strip() == "agents+undici http://127.0.0.1:18600", r.stdout


def test_the_release_path_the_preload_searches_is_the_one_the_unit_binds():
    """Two files have to agree on app_service.IN_RELEASE or the hook silently
    stops firing. Pin them to each other rather than to a literal."""
    boot = (_BOOT_DIR / "app_proxy_bootstrap.cjs").read_text()
    from neo.domain import app_service as app_service_mod
    assert f"'{app_service_mod.IN_RELEASE}'" in boot
    assert "ECHO_APP_RELEASE" in boot


@needs_node
def test_preload_leaves_loopback_alone(mods, live_port):
    """NO_PROXY has to work, or a service cannot talk to its own sidecars."""
    boot = _BOOT_DIR / "app_proxy_bootstrap.cjs"
    r = subprocess.run(
        [NODE, "--require", str(boot), "-e",
         f"require('node:http').get('http://127.0.0.1:{live_port}/healthz',"
         "r=>console.log('GOT',r.statusCode)).on('error',e=>console.log('ERR',e.message))"],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "HTTPS_PROXY": "http://127.0.0.1:18600",
             "NO_PROXY": "127.0.0.1,localhost"})
    assert r.stdout.strip() == "GOT 200", r.stdout + r.stderr


# ------------------------------------------------ the lifecycle verbs ----
#
# systemd is not here, so these record what the verbs ASK sudo for. That is
# the whole contract: every one of the three bugs below was a call that was
# never made, which no amount of asserting on unit text would have caught.

class _Recorder:
    """Stands in for app_service._sudo. Succeeds at everything, remembers
    the argv, and lets one unit be made to fail."""

    def __init__(self, fail_on: str | None = None):
        self.calls: list[list[str]] = []
        self.stdins: list[str | None] = []
        self.fail_on = fail_on

    def __call__(self, argv, *, stdin=None):
        self.calls.append(list(argv))
        self.stdins.append(stdin)
        rc = 1 if (self.fail_on and self.fail_on in " ".join(argv)) else 0
        return subprocess.CompletedProcess(argv, rc, stdout="", stderr="nope" if rc else "")

    # _sudo() prepends "sudo -n" itself, so argv[0] is the real binary.
    def systemctl(self) -> list[str]:
        return [" ".join(c) for c in self.calls if c[0].endswith("systemctl")]

    def written(self) -> list[str]:
        return [c[1] for c in self.calls if c[0].endswith("tee")]

    def bodies(self, path: str) -> list[str]:
        """Every body tee'd at `path`, in order."""
        return [b or "" for c, b in zip(self.calls, self.stdins)
                if c[0].endswith("tee") and len(c) > 1 and c[1] == path]


@pytest.fixture()
def rec(mods, monkeypatch):
    _, _, app_service = mods
    r = _Recorder()
    monkeypatch.setattr(app_service, "_sudo", r)
    monkeypatch.setattr(app_service, "journal", lambda *a, **k: "")
    # There is no systemd to ask either: every unit reads as stopped.
    monkeypatch.setattr(app_service, "_unit_facts", lambda unit: {"ActiveState": "inactive", "UnitFileState": "disabled", "UID": "[not set]"})
    return r


def test_install_enables_both_units_so_a_reboot_brings_them_back(mods, rec):
    """Restart=always covers a crash. Only `systemctl enable` covers a
    reboot — writing a unit with an [Install] section does not realise it."""
    _, _, app_service = mods
    out = app_service.install(SLUG)
    enabled = [c for c in rec.systemctl() if c.startswith("/usr/bin/systemctl enable")]
    assert f"/usr/bin/systemctl enable neo-app-{SLUG}.service" in enabled
    assert f"/usr/bin/systemctl enable neo-app-{SLUG}-egress.service" in enabled
    assert out["enabled"] == {f"neo-app-{SLUG}-egress.service": True,
                              f"neo-app-{SLUG}.service": True}


def test_install_writes_the_sidecar_before_the_app_and_reloads(mods, rec):
    _, _, app_service = mods
    app_service.install(SLUG)
    assert rec.written() == [f"/etc/systemd/system/neo-app-{SLUG}-egress.service",
                             f"/etc/systemd/system/neo-app-{SLUG}.service"]
    assert "/usr/bin/systemctl daemon-reload" in rec.systemctl()


def test_restart_restarts_the_sidecar_too(mods, rec):
    """Requires= starts an INACTIVE dependency and never restarts a running
    one, so a changed egress_domains would leave the proxy on the old
    allow-list while the unit file on disk says otherwise."""
    org_apps, _, app_service = mods
    app_service.install(SLUG)
    rec.calls.clear()
    org_apps.update_app(SLUG, {"egress_domains": ["example.com", "newhost.io"]}, actor=OWNER)
    app_service.restart(SLUG, wait=False)
    restarts = [c for c in rec.systemctl() if " restart " in c]
    assert restarts == [f"/usr/bin/systemctl restart neo-app-{SLUG}-egress.service",
                        f"/usr/bin/systemctl restart neo-app-{SLUG}.service"], restarts
    # and the rewritten sidecar unit carries the new host
    spec = org_apps.get_spec(SLUG)
    text = app_service.egress_unit_text(SLUG, spec, port=org_apps.service_port(SLUG))
    assert "newhost.io" in text


def test_restart_stops_at_the_sidecar_if_it_will_not_come_up(mods, monkeypatch):
    """The app must not be restarted onto a proxy that just failed — its own
    journal would say only "dependency failed"."""
    _, _, app_service = mods
    # THIS test is how real units reached /etc/systemd/system on prod
    # (neo-app-hello_service-egress): install() ran before the
    # sudo stub was in place. The stub goes first, always.
    monkeypatch.setattr(app_service, "_sudo", _Recorder())
    app_service.install(SLUG)
    r = _Recorder(fail_on=f"restart neo-app-{SLUG}-egress")
    monkeypatch.setattr(app_service, "_sudo", r)
    monkeypatch.setattr(app_service, "journal", lambda *a, **k: "boom")
    out = app_service.restart(SLUG, wait=False)
    assert out["ok"] is False and out["stage"] == "egress"
    assert not any(f"restart neo-app-{SLUG}.service" in c for c in r.systemctl())


def test_remove_hands_the_port_back(mods, rec):
    """A removed app that keeps its number shrinks a 100-port range forever."""
    org_apps, _, app_service = mods
    port = app_service.install(SLUG)["port"]
    out = app_service.remove(SLUG)
    assert out["port_released"] == port
    assert org_apps.service_port(SLUG) is None
    # and the number is free for the next service app
    org_apps.add_app({"slug": "other_service", "display_name": "Other", "kind": "service",
                      "identity_mode": "org", "start_command": "node s.mjs"},
                     created_by=OWNER)
    assert org_apps.assign_service_port("other_service") == port


def test_remove_disables_but_leaves_the_unit_file(mods, rec):
    """Neo's sudo has tee and systemctl and no rm, by design. A stopped and
    disabled unit is as far as this can honestly go — so it reports that."""
    _, _, app_service = mods
    app_service.install(SLUG)
    rec.calls.clear()
    out = app_service.remove(SLUG)
    assert f"/usr/bin/systemctl disable neo-app-{SLUG}.service" in rec.systemctl()
    assert f"/usr/bin/systemctl disable neo-app-{SLUG}-egress.service" in rec.systemctl()
    assert out["unit_file_left"].endswith(f"neo-app-{SLUG}.service")
    assert out["state_kept"].endswith(f"neo-app-{SLUG}")


def test_remove_keeps_the_state_but_drops_the_releases(mods, rec):
    _, _, app_service = mods
    app_service.install(SLUG)
    assert app_service.releases_root(SLUG).exists()
    app_service.remove(SLUG)
    assert not app_service.releases_root(SLUG).exists()
    assert not app_service.current_dir(SLUG).is_symlink()


# ----------------------------------------------------------- the nginx ----
#
# These pin the GENERATED TEXT, because the end-to-end behaviour of that text
# was proven against a real nginx on loopback (15/15) and cannot
# be re-proven in a unit test: there is no nginx in CI. What a unit test CAN
# do is notice the day somebody changes the text away from the shape that was
# proven. Each assertion below names the behaviour it stands in for.

HOST = "hello-service.apps.echo.test"


@pytest.fixture()
def hosted(mods, monkeypatch):
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", "{slug}.apps.echo.test")
    return mods


def _block(mods, **over) -> str:
    org_apps, _, app_service = mods
    if over:
        org_apps.update_app(SLUG, over, actor=OWNER)
    port = org_apps.assign_service_port(SLUG)
    return app_service.nginx_server_block(
        SLUG, org_apps.get_spec(SLUG), port=port, host=HOST)


def test_the_app_host_is_derived_the_same_way_vulcan_derives_it(hosted):
    """app_service re-derives the host instead of importing the web app (the domain layer
    is the lower layer). That duplication is only safe while the two agree,
    so this is the anti-drift guard: change either side and this fails."""
    _, _, app_service = hosted
    import neo.web.routes.app_ui as ui
    for slug in ("hello_service", "tracker_dashboard", "a_b_c", "plain"):
        assert app_service.service_host(slug) == ui.app_host(slug)


def test_no_host_template_means_no_host_rather_than_a_guess(mods, monkeypatch):
    monkeypatch.delenv("ECHO_APPS_HOST_TEMPLATE", raising=False)
    _, _, app_service = mods
    assert app_service.service_host(SLUG) is None
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", "no-slug-here.example.com")
    assert app_service.service_host(SLUG) is None


def test_the_reserved_namespace_is_matched_before_the_catch_all(hosted):
    """nginx takes the FIRST matching regex location. If the service's
    location came first it would swallow /t/<token>/_echo/* and an app could
    answer for Neo's own identity endpoint."""
    body = _block(hosted)
    assert body.index("/_echo/") < body.index("auth_request")


def test_identity_headers_are_set_unconditionally(hosted):
    """proxy_set_header runs whether or not the client sent the header, so a
    browser-supplied X-Echo-Viewer is overwritten rather than passed on."""
    body = _block(hosted)
    for h, var in (("X-Echo-Viewer", "$echo_viewer"),
                   ("X-Echo-Can-Manage", "$echo_manage"),
                   ("X-Echo-Slug", "$echo_slug")):
        assert f"proxy_set_header {h}" in body
        assert var in body


def test_an_unauthorised_request_redirects_from_nginx_not_from_authz(hosted):
    """auth_request turns anything that is not 2xx/401/403 into a 500, so the
    subrequest must answer 401 and the redirect has to live here."""
    body = _block(hosted)
    assert "error_page 401 = @echo_login;" in body
    assert "location @echo_login {" in body
    assert f"/app/apps/{SLUG}" in body.replace("%2F", "/")


def test_the_token_prefix_is_stripped_before_the_service_sees_it(hosted):
    """proxy_pass with no URI part forwards the URI verbatim, so without the
    rewrite the service receives /t/<token>/api/x and 404s every route."""
    body = _block(hosted)
    assert "rewrite ^/t/[^/]+/?(.*)$ /$1 break;" in body


@pytest.mark.parametrize("prefix", ["api", None])
def test_the_token_nginx_asks_about_is_a_token_and_nothing_more(hosted, prefix):
    """nginx decodes the path before it matches, and sends the token on undecoded in the
    question to the web app: "<token>%252F_echo%252Fme%3F" asked /_echo/me, which says yes
    to a link that may only look."""
    import re
    org_apps, _, _ = hosted
    org_apps.update_app(SLUG, {"api_prefix": prefix}, actor=OWNER)
    text = _block(hosted, api_prefix=prefix)
    example = (Path(__file__).parents[3] / "tools" / "neo-app-service.nginx.conf.example").read_text()
    from neo.web.routes import app_ui
    token = app_ui.mint_token(SLUG, OWNER)
    for body in (text, example):
        found = re.findall(r"location ~ (\S+) \{", body)
        assert len(found) >= 2
        for loc in found:
            ask = re.compile(loc.replace("(?<", "(?P<"))
            tail = "/_echo/me" if "/_echo/" in loc else "/api/send"
            assert ask.search(f"/t/{token}{tail}").group(1) == token
            for more in ("%2F_echo%2Fme?", "%2f..", "?x", "#x", ";x", " x", "\r\nHost: x", "\\x"):
                assert not ask.search(f"/t/{token}{more}{tail}"), (loc, more)


def test_an_api_prefix_leaves_the_bundle_with_app_ui(hosted):
    """The bundle keeps its versioning and restore_version only while app_ui
    is still the thing serving it."""
    org_apps, _, app_service = hosted
    body = _block(hosted, api_prefix="api")
    assert "location ~ ^/t/(?<echo_token>[A-Za-z0-9_.-]+)/api/ {" in body
    assert f"location / {{\n        proxy_pass {app_service.VULCAN_UPSTREAM};" in body


def test_without_an_api_prefix_the_service_owns_the_whole_host(hosted):
    org_apps, _, _ = hosted
    org_apps.update_app(SLUG, {"api_prefix": None}, actor=OWNER)
    body = _block(hosted)
    assert "location ~ ^/t/(?<echo_token>[A-Za-z0-9_.-]+)(/|$) {" in body
    assert "location / {" not in body


def test_the_certificate_is_the_wildcard_parent_not_a_new_one(hosted):
    """A service app needs no new DNS record and no new certificate — that is
    what the wildcard host template buys."""
    body = _block(hosted)
    assert "/etc/letsencrypt/live/apps.echo.test/fullchain.pem" in body


@pytest.mark.parametrize("bad", [
    {"slug": "has-a-hyphen"}, {"slug": "../../etc/nginx"}, {"slug": "a b"},
])
def test_a_slug_that_could_smuggle_directives_is_refused(hosted, bad):
    """A bad conf takes down every site on this box, so this re-checks what
    org_apps already validated rather than trusting the row."""
    org_apps, _, app_service = hosted
    with pytest.raises(ValueError):
        app_service.nginx_server_block(bad["slug"], {}, port=18500, host=HOST)


def test_a_hostile_api_prefix_is_refused_at_generation_too(hosted):
    org_apps, _, app_service = hosted
    spec = dict(org_apps.get_spec(SLUG))
    spec["api_prefix"] = "api/ } location / { proxy_pass http://evil;"
    with pytest.raises(ValueError):
        app_service.nginx_server_block(SLUG, spec, port=18500, host=HOST)


def test_a_port_outside_the_service_range_is_refused(hosted):
    """The generated block proxies to 127.0.0.1:<port>. Outside the assigned
    range that is somebody else's daemon — the web app's own, at the worst."""
    org_apps, _, app_service = hosted
    with pytest.raises(ValueError):
        app_service.nginx_server_block(SLUG, org_apps.get_spec(SLUG),
                                       port=8443, host=HOST)


def test_a_host_that_is_not_a_hostname_is_refused(hosted):
    org_apps, _, app_service = hosted
    with pytest.raises(ValueError):
        app_service.nginx_server_block(SLUG, org_apps.get_spec(SLUG),
                                       port=18500, host="localhost; }")


# -------------------------------------------- the splice into the conf ----

PREAMBLE = "server {\n  server_name ~^(?<slug>.+)\\.apps\\.echo\\.test$;\n}\n"
TRAILER = "\n# every other app depends on the block above\n"


def test_the_splice_preserves_every_byte_outside_the_markers(mods):
    """The file is hand-maintained outside the region and holds the wildcard
    block every non-service app is served by. Losing it to a regeneration
    would be a far worse outage than this feature is worth."""
    _, _, app_service = mods
    before = PREAMBLE + TRAILER
    after = app_service.render_managed_conf(before, "server { server_name x; }")
    assert after.startswith(PREAMBLE)
    assert TRAILER.strip() in after
    again = app_service.render_managed_conf(after, "server { server_name y; }")
    assert again.startswith(PREAMBLE)
    assert TRAILER.strip() in again
    assert "server_name x" not in again        # replaced, not appended


def test_the_splice_is_idempotent(mods):
    _, _, app_service = mods
    one = app_service.render_managed_conf(PREAMBLE, "server { server_name x; }")
    two = app_service.render_managed_conf(one, "server { server_name x; }")
    assert one == two


def test_an_empty_region_leaves_the_markers_and_nothing_else(mods):
    """Removing the last service app must take its server block with it, or
    nginx keeps proxying a host at a port nothing listens on."""
    _, _, app_service = mods
    one = app_service.render_managed_conf(PREAMBLE, "server { server_name x; }")
    none = app_service.render_managed_conf(one, "")
    assert "server_name x" not in none
    assert app_service.REGION_BEGIN in none and app_service.REGION_END in none


def test_a_truncated_region_is_refused_rather_than_guessed(mods):
    """A begin marker with no end means somebody hand-edited the file mid-
    region. Guessing where it ended could delete the wildcard block."""
    _, _, app_service = mods
    with pytest.raises(ValueError):
        app_service.render_managed_conf(PREAMBLE + app_service.REGION_BEGIN + "\n", "x")


# -------------------------------------------------------- apply_nginx ----


@pytest.fixture()
def conf(mods, monkeypatch, tmp_path):
    _, _, app_service = mods
    path = tmp_path / "echo-managed.conf"
    path.write_text(PREAMBLE + TRAILER)
    monkeypatch.setattr(app_service, "NGINX_CONF", str(path))
    return path


def test_apply_writes_a_block_per_installed_service_app(hosted, conf, rec):
    org_apps, _, app_service = hosted
    org_apps.assign_service_port(SLUG)
    out = app_service.apply_nginx()
    assert out["ok"] and out["changed"] and out["apps"] == [SLUG]
    body = rec.bodies(str(conf))[-1]
    assert f"server_name {HOST};" in body
    assert "/usr/bin/systemctl reload nginx" in rec.systemctl()


def test_an_app_with_no_assigned_port_is_not_in_the_conf(hosted, conf, rec):
    """A record exists from the moment it is created; the port arrives at
    install. Proxying to a port nobody listens on is a 502 per request."""
    _, _, app_service = hosted
    out = app_service.apply_nginx()
    assert out["apps"] == [] and out["changed"] is True


def test_an_app_with_no_host_is_left_out_rather_than_written_invalid(mods, conf, rec,
                                                                    monkeypatch):
    """With ECHO_APPS_HOST_TEMPLATE unset there is no hostname to serve on.
    Inventing one would put a server_name in the conf that no certificate
    covers and no DNS resolves."""
    org_apps, _, app_service = mods
    monkeypatch.delenv("ECHO_APPS_HOST_TEMPLATE", raising=False)
    org_apps.assign_service_port(SLUG)
    out = app_service.apply_nginx()
    assert out["apps"] == []
    assert HOST not in rec.bodies(str(conf))[-1]


def test_a_config_nginx_refuses_is_rolled_back_and_never_reloaded(hosted, conf,
                                                                  monkeypatch):
    """`nginx -t` validates the whole config, so this fails closed on a
    pre-existing error elsewhere too — which is the right trade, because
    reloading something we cannot prove good takes the whole box down."""
    org_apps, _, app_service = hosted
    org_apps.assign_service_port(SLUG)

    class Nginx(_Recorder):
        """`nginx -t` here answers about the bytes last written, the way the
        real one does. A stub that just always fails could not tell a rollback
        that worked from one that left nginx broken."""

        def __call__(self, argv, *, stdin=None):
            out = super().__call__(argv, stdin=stdin)
            if argv[0].endswith("nginx") and "-t" in argv:
                bad = app_service.REGION_BEGIN in (self.bodies(str(conf)) or [""])[-1]
                return subprocess.CompletedProcess(
                    argv, 1 if bad else 0, stdout="",
                    stderr="unknown directive\n" if bad else "")
            return out

    r = Nginx()
    monkeypatch.setattr(app_service, "_sudo", r)
    before = conf.read_text()
    out = app_service.apply_nginx()
    assert out["ok"] is False and out["restored"] is True and out["restore_ok"] is True
    assert r.bodies(str(conf))[-1] == before          # the old bytes, exactly
    assert out["reason"].startswith("unknown directive")
    assert not [c for c in r.systemctl() if "reload" in c]


def test_apply_is_a_no_op_when_nothing_changed(hosted, conf, rec):
    """A reload drops nothing on nginx, but it is still a write to a file
    every site on the box depends on. Not writing is strictly safer."""
    org_apps, _, app_service = hosted
    org_apps.assign_service_port(SLUG)
    app_service.apply_nginx()
    conf.write_text(rec.bodies(str(conf))[-1])        # the writer is mocked out
    rec.calls.clear(); rec.stdins.clear()
    out = app_service.apply_nginx()
    assert out["changed"] is False
    assert rec.written() == [] and rec.systemctl() == []


# --- 2d: the health sweep --------------------------------------------------
#
# The sweep exists for the failure systemd cannot see: a process that is
# running and not answering. Every case below is staged through the injected
# hooks, because a real hang cannot be produced against real systemd in a
# test — and a sweep that could only be tested on a box would never be tested.

def _entry(org_apps, port=18500):
    return [(SLUG, org_apps.get_spec(SLUG), port)]


def test_a_healthy_service_is_never_restarted(mods):
    """The sweep runs every 15 minutes against live traffic. Bouncing a
    service that answered is an outage the monitor caused."""
    org_apps, _, app_service = mods
    bounced = []
    rows = app_service.sweep(
        entries=_entry(org_apps),
        enabled_fn=lambda unit: True,
        probe_fn=lambda s, sp, p: {"ok": True, "ms": 4},
        bounce_fn=lambda s, sp, p: bounced.append(s) or {"ok": True},
    )
    assert rows == [{"slug": SLUG, "port": 18500, "state": "healthy", "ms": 4}]
    assert bounced == []
    assert app_service.sweep_findings(rows) == []


def test_a_deaf_service_is_restarted_and_the_recovery_is_still_reported(mods):
    """A service that needs a restart every 15 minutes is healthy at every
    single probe and broken all day. Silent self-healing hides that."""
    org_apps, _, app_service = mods
    rows = app_service.sweep(
        entries=_entry(org_apps),
        enabled_fn=lambda unit: True,
        probe_fn=lambda s, sp, p: {"ok": False, "error": "timed out"},
        bounce_fn=lambda s, sp, p: {"ok": True, "ms": 12},
    )
    assert rows[0]["state"] == "recovered"
    kinds = [k for k, _ in app_service.sweep_findings(rows)]
    assert kinds == ["service_restarted"]


def test_a_service_a_restart_cannot_fix_reports_down_with_the_journal(mods):
    org_apps, _, app_service = mods
    rows = app_service.sweep(
        entries=_entry(org_apps),
        enabled_fn=lambda unit: True,
        probe_fn=lambda s, sp, p: {"ok": False, "error": "connection refused"},
        bounce_fn=lambda s, sp, p: {"ok": False, "error": "still refused"},
        journal_fn=lambda s: "Error: listen EADDRINUSE",
    )
    assert rows[0]["state"] == "down"
    kind, line = app_service.sweep_findings(rows)[0]
    assert kind == "service_down"
    assert SLUG in line and "connection refused" in line
    assert "EADDRINUSE" in line                      # the WHY, not just the what


def test_a_disabled_service_is_skipped_not_alerted(mods):
    """`remove()` stops and disables on purpose and leaves the unit file
    behind. Paging on those forever is how a monitor teaches people to
    ignore it."""
    org_apps, _, app_service = mods
    probed = []
    rows = app_service.sweep(
        entries=_entry(org_apps),
        enabled_fn=lambda unit: False,
        probe_fn=lambda s, sp, p: probed.append(s) or {"ok": False},
    )
    assert rows[0]["state"] == "skipped"
    assert probed == []                               # not even probed
    assert app_service.sweep_findings(rows) == []


def test_an_unreadable_enabled_state_skips_rather_than_restarts(mods, monkeypatch):
    """Fail closed: a unit the sweep cannot reason about is one it must not
    bounce."""
    _, _, app_service = mods
    def boom(argv, **kw):
        raise OSError("systemctl missing")
    monkeypatch.setattr(app_service.subprocess, "run", boom)
    assert app_service._is_enabled("neo-app-whatever.service") is False


def test_sweep_reports_every_app_even_after_one_is_down(mods):
    """One broken service must not end the sweep — the second app's outage
    would then be invisible until the first was fixed."""
    org_apps, _, app_service = mods
    spec = org_apps.get_spec(SLUG)
    entries = [("a_svc", spec, 18500), ("b_svc", spec, 18501)]
    rows = app_service.sweep(
        entries=entries,
        enabled_fn=lambda unit: True,
        probe_fn=lambda s, sp, p: {"ok": s != "a_svc", "error": "timed out", "ms": 3},
        bounce_fn=lambda s, sp, p: {"ok": False, "error": "no"},
        journal_fn=lambda s: "",
    )
    assert [r["state"] for r in rows] == ["down", "healthy"]


def test_bounce_restarts_in_place_and_does_not_re_export(mods, rec, monkeypatch):
    """A hang is cured by a new process, not new bytes. Re-exporting mid-
    sweep could bind a half-written release."""
    org_apps, _, app_service = mods
    from neo.domain import app_leftovers
    app_leftovers.claim_data(SLUG)                  # as its install did
    org_apps.assign_service_port(SLUG)
    exported = []
    monkeypatch.setattr(app_service, "export_files", lambda s: exported.append(s))
    monkeypatch.setattr(app_service, "wait_healthy",
                        lambda *a, **k: {"ok": True, "ms": 7})
    out = app_service._bounce(SLUG, org_apps.get_spec(SLUG), port=18500)
    assert out["ok"] and exported == []
    assert rec.systemctl() == [f"/usr/bin/systemctl restart neo-app-{SLUG}.service"]


# --- 2e: secrets reach the app without ever being in the unit --------------
#
# `Environment=SECRET=...` is printed by `systemctl show` to anyone who can
# run it. LoadCredential is read by systemd AS ROOT at start and copied into
# a 0400 tmpfs dir owned by User=, so the value is in no file Neo writes.

def test_a_credential_is_loaded_and_never_written_into_the_unit(mods):
    _, _, app_service = mods
    unit = _unit(mods, credential="/mnt/org/credentials/tracker.json")
    # root follows links, so it is never given the path in Neo's own folder
    assert f"LoadCredential=app:/run/neo-app-{SLUG}-cred/app" in unit
    assert "/mnt/org" not in unit
    assert "Environment=ECHO_APP_SECRETS=%d/app" in unit
    # the VALUE is nowhere; only the path systemd reads as root
    assert "Environment=DATABASE_URL" not in unit
    assert "EnvironmentFile=" not in unit


def test_no_credential_means_no_directive_at_all(mods):
    unit = _unit(mods)
    assert "LoadCredential" not in unit and "ECHO_APP_SECRETS" not in unit


def test_the_secrets_preload_runs_before_the_proxy_preload(mods):
    """Both the proxy preload and the app's own module-level config read
    process.env as they load. A secret that arrives after them is a secret
    the app never saw."""
    unit = _unit(mods, credential="/tmp/cred.json")
    line = [l for l in unit.splitlines()
            if l.startswith('Environment="NODE_OPTIONS=')][0]
    assert line.index("secrets-bootstrap.cjs") < line.index("proxy-bootstrap.cjs")


@pytest.mark.parametrize("bad", [
    "relative/path.json",                 # not absolute
    "/etc/creds:extra",                   # ':' ends the LoadCredential ID
    "/etc/%h/creds.json",                 # systemd expands % specifiers
    "/etc/creds with space.json",
])
def test_a_credential_path_that_would_write_a_different_directive_is_refused(mods, bad):
    """LoadCredential's syntax is ID:PATH and systemd expands `%`. Escaping
    these would be guessing at a parser; refusing is exact."""
    _, _, app_service = mods
    with pytest.raises(ValueError, match="credential path"):
        app_service._cred_unit_text(SLUG, bad)


def test_credential_path_asks_the_choke_point_for_the_OWNER(mods, monkeypatch):
    """A service answers everyone who can view it; it must not run on
    whichever viewer happened to wake it."""
    org_apps, _, app_service = mods
    seen = {}

    class Grant:
        available, token_path, deny_reason = True, Path("/creds/tracker.json"), None

    fake = types.SimpleNamespace(
        credentials_for=lambda person, slug, **kw: seen.update(
            person=person, slug=slug, action=kw.get("action")) or Grant())
    _modswap(monkeypatch, "connections", fake)
    assert app_service.credential_path(SLUG) == "/creds/tracker.json"
    assert seen == {"person": OWNER, "slug": SLUG, "action": "app_service"}


def test_an_unusable_grant_yields_no_credential_rather_than_a_guess(mods, monkeypatch):
    _, _, app_service = mods

    class Denied:
        available, token_path = False, None
        deny_reason = "org credential needs the owner's approval"

    _modswap(monkeypatch, "connections",
                        types.SimpleNamespace(credentials_for=lambda *a, **k: Denied()))
    assert app_service.credential_path(SLUG) is None


def test_install_resolves_the_credential_instead_of_hardcoding_a_path(mods, rec, monkeypatch):
    org_apps, _, app_service = mods
    monkeypatch.setattr(app_service, "credential_path", lambda s, o="default": "/creds/x.json")
    from neo.domain import app_service_keys
    monkeypatch.setattr(app_service_keys, "granted", lambda s: "/creds/x.json")
    app_service.install(SLUG)
    unit = [b for b in rec.stdins if b and "Description=Echo service app" in b][-1]
    assert f"LoadCredential=app:/run/neo-app-{SLUG}-cred/app" in unit
    copy = [b for b in rec.stdins if b and "Description=Stored credential" in b][-1]
    link = app_service_keys.link_path(SLUG)     # taken away when the app may not have it
    assert f'Environment="CREDENTIAL={link}"' in copy and os.readlink(link) == "/creds/x.json"


@pytest.mark.parametrize("act", ["install", "restart"])
def test_a_key_connected_during_the_build_does_not_reach_unapproved_files(mods, rec, monkeypatch, act):
    org_apps, _, app_service = mods
    from neo.domain import app_leftovers
    app_leftovers.claim_data(SLUG)
    org_apps.assign_service_port(SLUG)
    conn = org_apps._conn()
    conn.execute("INSERT INTO app_unapproved (slug, what, since) VALUES (?, 'files', 1)", (SLUG,))
    conn.commit()
    conn.close()
    asked = []                          # no key at the export, one afterwards
    monkeypatch.setattr(app_service, "credential_path",
                        lambda s, o="default": asked.append(s) or (None if len(asked) == 1 else "/creds/x.json"))
    with pytest.raises(org_apps.Unapproved):
        getattr(app_service, act)(SLUG)
    assert not [b for b in rec.stdins if b and "CREDENTIAL=" in b]


@pytest.mark.parametrize("act", ["install", "restart"])
def test_a_yes_for_other_files_does_not_cover_the_exported_ones(mods, rec, monkeypatch, act):
    """F1 is exported, F2 replaces it during the build and gets the yes."""
    org_apps, app_ui, app_service = mods
    from neo.domain import app_leftovers
    app_leftovers.claim_data(SLUG)
    org_apps.assign_service_port(SLUG)
    path = app_ui.list_files(SLUG)[0]["path"]
    monkeypatch.setattr(app_service, "ensure_image", lambda *a, **k: app_ui.put_file(
        SLUG, path, b"// other text", actor=org_apps._owner_of(SLUG)) and None)
    asked = []
    monkeypatch.setattr(app_service, "credential_path",
                        lambda s, o="default": asked.append(s) or (None if len(asked) == 1 else "/creds/x.json"))
    with pytest.raises(RuntimeError, match="changed while"):
        getattr(app_service, act)(SLUG)
    assert not [b for b in rec.stdins if b and "CREDENTIAL=" in b]


def test_a_unit_with_a_key_on_disk_keeps_unapproved_files_out(mods, rec, monkeypatch, tmp_path):
    org_apps, _, app_service = mods
    from neo.domain import app_cred_unit
    monkeypatch.setattr(app_service, "UNIT_DIR", tmp_path)
    monkeypatch.setattr(app_service, "credential_path", lambda s, o="default": None)
    conn = org_apps._conn()
    conn.execute("INSERT INTO app_unapproved (slug, what, since) VALUES (?, 'files', 1)", (SLUG,))
    conn.commit()
    conn.close()
    app_service.export_files(SLUG)                  # no key anywhere: free
    before = app_service.current_dir(SLUG).resolve()
    (tmp_path / app_cred_unit.unit_name(org_apps.service_unit_name(SLUG))).write_text("x")
    with pytest.raises(org_apps.Unapproved):
        app_service.export_files(SLUG)
    assert app_service.current_dir(SLUG).resolve() == before


def test_restart_re_resolves_the_credential_so_a_rotation_lands(mods, rec, monkeypatch):
    """systemd copies the credential at START. Nothing short of a restart
    picks up a new value — the same silent-stale shape as the sidecar's
    allow-list."""
    org_apps, _, app_service = mods
    from neo.domain import app_leftovers
    app_leftovers.claim_data(SLUG)                  # as its install did
    org_apps.assign_service_port(SLUG)
    monkeypatch.setattr(app_service, "export_files", lambda s: None)
    monkeypatch.setattr(app_service, "wait_healthy", lambda *a, **k: {"ok": True, "ms": 1})
    monkeypatch.setattr(app_service, "credential_path", lambda s, o="default": "/creds/new.json")
    from neo.domain import app_service_keys
    monkeypatch.setattr(app_service_keys, "granted", lambda s: "/creds/new.json")
    app_service.restart(SLUG)
    unit = [b for b in rec.stdins if b and "Description=Echo service app" in b][-1]
    assert f"LoadCredential=app:/run/neo-app-{SLUG}-cred/app" in unit
    copy = [b for b in rec.stdins if b and "Description=Stored credential" in b][-1]
    link = app_service_keys.link_path(SLUG)     # taken away when the app may not have it
    assert f'Environment="CREDENTIAL={link}"' in copy and os.readlink(link) == "/creds/new.json"


# ---- the splat, in a real Node ----

def _node_env(tmp_path, body: str, extra: dict | None = None):
    cred = tmp_path / "cred.json"
    cred.write_text(body)
    boot = _BOOT_DIR / "app_secrets_bootstrap.cjs"
    return subprocess.run(
        [NODE, "--require", str(boot), "-e",
         "console.log(JSON.stringify({d:process.env.DATABASE_URL,"
         "n:process.env.NODE_OPTIONS,p:process.env.PORT,"
         "l:process.env.ECHO_APP_SECRETS_LOADED}))"],
        capture_output=True, text=True, timeout=30,
        env={"PATH": os.environ.get("PATH", ""), "ECHO_APP_SECRETS": str(cred),
             "NODE_OPTIONS": "", **(extra or {})})


@needs_node
def test_the_credential_becomes_env_the_app_can_read(tmp_path):
    r = _node_env(tmp_path, '{"DATABASE_URL":"postgres://real"}')
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["d"] == "postgres://real" and out["l"] == "DATABASE_URL"


@needs_node
def test_key_equals_value_files_work_too(tmp_path):
    r = _node_env(tmp_path, '# comment\nDATABASE_URL="postgres://quoted"\n')
    assert json.loads(r.stdout)["d"] == "postgres://quoted"


@needs_node
def test_a_credential_cannot_rewrite_its_own_sandbox(tmp_path):
    """A secret file that could set NODE_OPTIONS or the proxy vars would be
    a credential that edits the cage it runs in."""
    r = _node_env(tmp_path,
                  '{"NODE_OPTIONS":"--require /tmp/pwn.js","DATABASE_URL":"ok"}')
    out = json.loads(r.stdout)
    assert out["n"] == ""                       # the unit's value, untouched
    assert out["d"] == "ok"                     # the real secret still landed
    assert "reserved" in r.stderr.lower()


@needs_node
def test_the_unit_wins_over_the_credential(tmp_path):
    """The unit is the operator's statement; the credential is data."""
    r = _node_env(tmp_path, '{"PORT":"9999","DATABASE_URL":"ok"}',
                  extra={"PORT": "18500"})
    assert json.loads(r.stdout)["p"] == "18500"


@needs_node
def test_a_malformed_credential_refuses_to_boot(tmp_path):
    """Starting with the previous deploy's connection string is worse than
    not starting."""
    r = _node_env(tmp_path, '{"DATABASE_URL": oops')
    assert r.returncode != 0
    assert "json" in r.stderr.lower()


@needs_node
def test_values_never_reach_the_journal(tmp_path):
    """The preload logs key NAMES. A secret printed at boot is a secret in
    the journal forever."""
    r = _node_env(tmp_path, '{"DATABASE_URL":"postgres://s3cr3t-do-not-log"}')
    assert "s3cr3t" not in (r.stderr + r.stdout.replace('"d":"postgres://s3cr3t-do-not-log"', ""))


def test_an_ownerless_record_gets_no_credential_instead_of_the_primary_users(mods, monkeypatch):
    """The choke point still fails OPEN for an unresolvable person, so asking
    it with owner=None would hand this service whatever the primary user has."""
    org_apps, _, app_service = mods
    asked = []
    monkeypatch.setattr(org_apps, "_owner_of", lambda slug: None)
    _modswap(monkeypatch, "connections", types.SimpleNamespace(
        credentials_for=lambda *a, **k: asked.append(a) or None))
    assert app_service.credential_path(SLUG) is None
    assert asked == []                          # never even asked


def test_the_release_is_bound_somewhere_the_apps_uid_can_actually_reach(mods):
    """Its own path is NOT reachable. TemporaryFileSystem=/home recreates the
    mount-point path with the SOURCE's ownership, so the service home appears
    0750 to its owner inside the namespace and any other uid dies 200/CHDIR before
    the app runs a line (measured with a live unit — the unit
    text had looked right for a week). Binding to a fixed /opt path also
    stops the app learning where Neo keeps its trees."""
    _, _, app_service = mods
    u = _unit(mods)
    assert f"WorkingDirectory={app_service.IN_RELEASE}" in u
    assert f"Environment=ECHO_APP_RELEASE={app_service.IN_RELEASE}" in u
    assert not app_service.IN_RELEASE.startswith(("/home", "/root"))  # install-path-ok: sandbox hardening hides the host's /root and /home
    assert f"WorkingDirectory={app_service.current_dir(SLUG)}" not in u


def test_an_environment_value_with_a_space_is_quoted(mods):
    """systemd splits an unquoted Environment= line on whitespace: the bare
    form set NODE_OPTIONS=--require and dropped the path, so NEITHER preload
    loaded — no proxy agent, no secrets — and the only evidence was one
    journal line, "Invalid environment assignment, ignoring:"."""
    for line in _unit(mods).splitlines():
        if not line.startswith("Environment="):
            continue
        value = line.split("=", 1)[1]
        if " " in value:
            assert value.startswith('"') and value.endswith('"'), line


# ------------------------------------------------------------- two regressions --

def test_the_egress_sidecar_binds_a_module_that_runs_as_a_script(mods):
    """B9 regression: the old app_egress_proxy.py location became a
    10-line re-export shim, and a shim cannot run as __main__ inside the
    sandbox (the neo package is not mounted there) — every egress sidecar
    exited 1 under Restart=always, tracker_portal's for 13 hours. The unit must
    bind the real module, and this reads the bound file to prove it."""
    import pathlib
    import re
    u = _egress(mods)
    _, _, app_service = mods
    m = re.search(r"BindReadOnlyPaths=(\S+?):" + re.escape(app_service.IN_EGRESS_MOD), u)
    assert m, u
    src = pathlib.Path(m.group(1)).read_text()
    assert 'if __name__ == "__main__"' in src, m.group(1)
    assert "_sys.modules[__name__]" not in src, "that is the shim, not the proxy"


def test_sudo_refuses_to_run_under_pytest(mods, monkeypatch):
    """A test that reaches the real sudo has escaped its fixture. Once
    /etc/systemd/system held thirteen pytest-minted units; the
    enabled pair crash-looped every 2s for two days and survived reboots."""
    _, _, app_service = mods
    monkeypatch.delenv("ECHO_TESTS_MAY_SUDO", raising=False)
    with pytest.raises(RuntimeError, match="under pytest"):
        app_service._sudo(["/usr/bin/true"])
    monkeypatch.setenv("ECHO_TESTS_MAY_SUDO", "1")
    calls = []
    monkeypatch.setattr(app_service.subprocess, "run",
                        lambda argv, **k: calls.append(argv) or None)
    app_service._sudo(["/usr/bin/true"])
    assert calls and calls[0][:3] == ["sudo", "-n", "/usr/bin/true"]


# ------------------------------------------- runtime_image ----
#
# A service app may bring its OWN userspace (neo/domain/app_image.py): the
# unit gains RootDirectory= and nothing else about the sandbox changes. The
# load-bearing promise is the converse — an app WITHOUT runtime_image renders
# exactly the bytes it rendered before images existed.

# sha256 of unit_text() at the commit before runtime_image, for a
# fixed spec/env/port. Recompute ONLY for a deliberate change to every unit.
# Re-pinned for loopback narrowing. The pre-narrowing render
# (_plain_unit_text) still hashes to the old goldens 9384dcbb.../7638d340...;
# unit_text differs from it in exactly 7 lines: HOST, the four *_PROXY,
# NO_PROXY and IPAddressAllow, all moved to the app's own 127.89 address.
# Re-pinned for the legacy-layout purge: the render
# differs from the previous pin ONLY in names -- unit/user/StateDirectory
# neo-app-<slug> (was the old account prefix), the in-sandbox mount root
# /opt/neo-app, and the two bootstrap .cjs files bound from  # install-path-ok: in-sandbox mount root
# $NEO_HOME/neo/domain/app_bootstrap/. Old boxes regenerate their app units
# during the fresh-install cutover.
_GOLDEN_PLAIN = "5768c7f1593f5192eef620fe6ad3cdd869755901a82ae6d2985e077214337068"
_GOLDEN_CRED = "333155031d544ef88b136c6064ebc2898b329b452b9818b1bd28202de5f48ea0"
IMG = {"id": "c85055c4b3446b65cdc34925293217611b893aa0534d659a9a3c2f4cfdee601f",
       "rootfs": "/fixed/neo-data/apps/hello_service/images/"
                 "c85055c4b3446b65cdc34925293217611b893aa0534d659a9a3c2f4cfdee601f/rootfs"}
RI = {"distro": "ubuntu", "suite": "noble", "packages": ["jq", "curl"]}
IMAGE_ONLY = [f"Environment=ECHO_APP_RUNTIME_IMAGE={IMG['id']}",
              f"RootDirectory={IMG['rootfs']}",
              "MountAPIVFS=yes",
              "BindReadOnlyPaths=-/etc/resolv.conf:/etc/resolv.conf"]


def test_a_unit_without_an_image_is_byte_identical_to_before():
    """Rendered in a clean subprocess so module-level paths come from a
    FIXED env, not from whatever this test session's fixtures set."""
    code = (
        "import sys, hashlib\n"
        f"sys.path[:0] = [{str(_ROOT)!r}]\n"
        "from neo.domain import app_service as m\n"
        "spec = {'slug': 'hello_service', 'start_command': 'node server.mjs',\n"
        "        'health_path': '/healthz', 'api_base_url': 'https://api.clickup.com/api/v2',\n"
        "        'egress_domains': ['example.com']}\n"
        "for kw in ({}, {'credential': '/fixed/neo-data/credentials/app.json'}):\n"
        "    print(hashlib.sha256(m.unit_text('hello_service', spec, port=7101, **kw)"
        ".encode()).hexdigest())\n")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/tmp",
           "NEO_HOME": "/fixed/neo-home", "NEO_DATA": "/fixed/neo-data",
           "NEO_APPS_ROOT": "/fixed/neo-data/apps",
           "NEO_APP_SERVICE_ROOT": "/fixed/neo-data/apps", "NEO_APP_STATE_ROOT": "/var/lib",
           "VULCAN_ENV": "dev",
           "NEO_STATE_DB": "/nonexistent/never-opened.db"}
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                       text=True, timeout=60, cwd="/")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == [_GOLDEN_PLAIN, _GOLDEN_CRED]


def test_an_image_unit_is_the_plain_unit_plus_four_lines(mods):
    """Every hardening line survives; the image adds exactly its own lines."""
    org_apps, _, app_service = mods
    org_apps.update_app(SLUG, {"runtime_image": RI}, actor=OWNER)
    spec = org_apps.get_spec(SLUG)
    port = org_apps.assign_service_port(SLUG)
    bare = {k: v for k, v in spec.items() if k != "runtime_image"}
    plain = app_service.unit_text(SLUG, bare, port=port).splitlines()
    img = app_service.unit_text(SLUG, spec, port=port, image=IMG).splitlines()
    added = list(img)
    for ln in plain:
        added.remove(ln)
    assert added == IMAGE_ONLY
    # order is preserved: the plain unit is a subsequence of the image unit
    it = iter(img)
    assert all(ln in it for ln in plain)
    from neo.domain import app_runner
    for ln in app_runner.HARDENING:
        if ln.startswith("IPAddressAllow="):   # narrowed
            continue
        assert ln in img, ln
    for must in ("IPAddressDeny=any", "DynamicUser=yes", "CapabilityBoundingSet=",
                 "ProtectSystem=strict", "NoNewPrivileges=yes",
                 "TemporaryFileSystem=/root", "TemporaryFileSystem=/home"):  # install-path-ok: sandbox hardening hides the host's /root and /home
        assert must in img, must


def test_rootdirectory_comes_before_the_mounts_it_reroots(mods):
    """Readability, not semantics (systemd applies the root regardless of
    line order) — but a reviewer must see the chroot next to the sandbox."""
    org_apps, _, app_service = mods
    org_apps.update_app(SLUG, {"runtime_image": RI}, actor=OWNER)
    u = _unit(mods, image=IMG).splitlines()
    i = u.index(f"RootDirectory={IMG['rootfs']}")
    assert i < u.index("TemporaryFileSystem=/root")  # install-path-ok: sandbox hardening hides the host's /root and /home
    assert any(ln.startswith("StateDirectory=") for ln in u[i:])


def test_a_declared_image_without_a_built_one_is_refused(mods):
    """Never fall back to the host's userspace: the app would start without
    the binaries it exists to run."""
    org_apps, _, _ = mods
    org_apps.update_app(SLUG, {"runtime_image": RI}, actor=OWNER)
    with pytest.raises(ValueError, match="runtime_image"):
        _unit(mods)


@pytest.mark.parametrize("bad", [
    {"id": "abc", "rootfs": "/x/rootfs"},
    {"id": "Z" * 64, "rootfs": "/x/rootfs"},
    {"id": IMG["id"], "rootfs": "relative/rootfs"},
    {"id": IMG["id"], "rootfs": "/x/root fs"},
    {"id": IMG["id"], "rootfs": "/x/rootfs\nExecStartPre=/bin/evil"},
    {"id": IMG["id"], "rootfs": "/x/%n/rootfs"},
    {"id": IMG["id"] + "\nUser=root", "rootfs": "/x/rootfs"},
])
def test_a_hostile_image_cannot_smuggle_directives(mods, bad):
    org_apps, _, _ = mods
    org_apps.update_app(SLUG, {"runtime_image": RI}, actor=OWNER)
    with pytest.raises(ValueError):
        _unit(mods, image=bad)


def test_the_image_has_a_mountpoint_for_everything_the_unit_binds():
    """systemd will not create a bind DESTINATION inside a read-only root,
    so app_image must pre-create every one the unit names."""
    sys.path.insert(0, str(_ROOT))
    from neo.domain import app_image, app_service
    dirs = {"/" + d for d in app_image.MOUNT_DIRS}
    files = {"/" + f for f in app_image.MOUNT_FILES}
    assert app_service.IN_RELEASE in dirs
    assert {app_service.IN_BOOTSTRAP, app_service.IN_SECRETS, "/etc/resolv.conf"} <= files
    for d in ("/root", "/home", "/tmp", "/var/tmp", "/var/lib", "/run"):  # install-path-ok: sandbox hardening hides the host's /root and /home
        assert d in dirs, d


# ---- the record ----

def test_runtime_image_round_trips_on_a_service_record(mods):
    org_apps, _, _ = mods
    org_apps.update_app(SLUG, {"runtime_image": RI}, actor=OWNER)
    assert org_apps.get_spec(SLUG)["runtime_image"] == RI


@pytest.mark.parametrize("bad,why", [
    ("jq", "object"),
    ({"distro": "debian", "suite": "noble", "packages": ["a"]}, "distro"),
    ({"distro": "ubuntu", "suite": "jammy", "packages": ["a"]}, "suite"),
    ({"distro": "ubuntu", "suite": "noble", "packages": []}, "packages"),
    ({"distro": "ubuntu", "suite": "noble", "packages": "jq"}, "packages"),
    ({"distro": "ubuntu", "suite": "noble", "packages": [f"p{i}" for i in range(41)]}, "packages"),
    ({"distro": "ubuntu", "suite": "noble", "packages": ["jq; rm -rf /"]}, "Debian package"),
    ({"distro": "ubuntu", "suite": "noble", "packages": ["../../etc/passwd"]}, "Debian package"),
    ({"distro": "ubuntu", "suite": "noble", "packages": ["Upper"]}, "Debian package"),
    ({"distro": "ubuntu", "suite": "noble", "packages": ["a"],
      "mirror": "http://evil.example/ubuntu"}, "unknown"),
    ({"distro": "ubuntu", "suite": "noble", "packages": ["a"], "script": "curl|sh"}, "unknown"),
])
def test_a_bad_runtime_image_is_refused(mods, bad, why):
    org_apps, _, _ = mods
    with pytest.raises(ValueError, match=why):
        org_apps.update_app(SLUG, {"runtime_image": bad}, actor=OWNER)
    assert "runtime_image" not in (org_apps.get_spec(SLUG) or {})


def test_runtime_image_only_means_something_on_a_service(mods):
    org_apps, _, _ = mods
    errs = org_apps.validate_spec({"slug": "plain_key", "display_name": "K", "kind": "api_key",
                                   "identity_mode": "org", "category": "Internal",
                                   "runtime_image": RI})
    assert any("runtime_image" in e and "service" in e for e in errs), errs


def test_the_two_validators_agree():
    """org_apps (the record) and app_image (the builder) each check the
    spec; a value one accepts and the other refuses is a bug in waiting."""
    sys.path.insert(0, str(_ROOT))
    from neo.domain import app_image, org_apps as oa
    cases = [RI, {**RI, "packages": ["a"] * 1}, {**RI, "suite": "jammy"},
             {**RI, "packages": []}, {**RI, "packages": ["Bad"]}, {**RI, "x": 1},
             {**RI, "packages": [f"p{i}" for i in range(40)]},
             {**RI, "packages": [f"p{i}" for i in range(41)]}]
    for c in cases:
        ok_record = not oa.validate_runtime_image(c)
        try:
            app_image.normalize(c)
            ok_builder = True
        except app_image.ImageError:
            ok_builder = False
        assert ok_record == ok_builder, c


# ---- lifecycle ----

def test_install_builds_the_image_first_and_roots_the_unit_in_it(mods, rec, monkeypatch):
    org_apps, _, app_service = mods
    org_apps.update_app(SLUG, {"runtime_image": RI}, actor=OWNER)
    calls = []
    monkeypatch.setattr(app_service, "ensure_image",
                        lambda slug, spec, **kw: calls.append((slug, spec.get("runtime_image")))
                        or IMG)
    out = app_service.install(SLUG)
    assert calls == [(SLUG, RI)]
    assert out["runtime_image"] == IMG["id"]
    (body,) = rec.bodies(f"/etc/systemd/system/neo-app-{SLUG}.service")
    assert f"RootDirectory={IMG['rootfs']}" in body
    (egress,) = rec.bodies(f"/etc/systemd/system/neo-app-{SLUG}-egress.service")
    assert "RootDirectory" not in egress, "the sidecar stays on the host"


def test_a_failed_image_build_writes_no_unit(mods, rec, monkeypatch):
    """The old units (and old image) keep running rather than a unit that
    points at a rootfs that was never finished."""
    org_apps, _, app_service = mods
    org_apps.update_app(SLUG, {"runtime_image": RI}, actor=OWNER)

    def boom(*a, **k):
        raise RuntimeError("gpgv refused")
    monkeypatch.setattr(app_service, "ensure_image", boom)
    with pytest.raises(RuntimeError, match="gpgv"):
        app_service.install(SLUG)
    assert rec.written() == []
    assert not any("daemon-reload" in c for c in rec.systemctl())


def test_restart_rewrites_the_unit_with_the_current_image(mods, rec, monkeypatch):
    org_apps, _, app_service = mods
    app_service.install(SLUG)
    rec.calls.clear()
    rec.stdins.clear()
    org_apps.update_app(SLUG, {"runtime_image": RI}, actor=OWNER)
    monkeypatch.setattr(app_service, "ensure_image", lambda slug, spec, **kw: IMG)
    app_service.restart(SLUG, wait=False)
    (body,) = rec.bodies(f"/etc/systemd/system/neo-app-{SLUG}.service")
    assert f"Environment=ECHO_APP_RUNTIME_IMAGE={IMG['id']}" in body


def test_no_runtime_image_never_imports_the_builder(mods, rec, monkeypatch):
    """The common path stays network-free and image-free."""
    _, _, app_service = mods
    assert app_service.ensure_image(SLUG, {"slug": SLUG}) is None
    out = app_service.install(SLUG)
    assert out["runtime_image"] is None
    (body,) = rec.bodies(f"/etc/systemd/system/neo-app-{SLUG}.service")
    assert "RootDirectory" not in body and "ECHO_APP_RUNTIME_IMAGE" not in body


def test_ensure_image_puts_images_under_the_app_and_shares_one_cache(mods, monkeypatch):
    _, _, app_service = mods
    from neo.domain import app_image
    seen = {}

    def fake(images_dir, ri, *, cache_dir, refresh=False, **kw):
        seen.update(images_dir=images_dir, ri=ri, cache_dir=cache_dir, refresh=refresh)
        return IMG
    monkeypatch.setattr(app_image, "ensure_image", fake)
    assert app_service.ensure_image(SLUG, {"runtime_image": RI}, refresh=True) is IMG
    assert seen["images_dir"] == app_service.app_root(SLUG) / "images"
    assert seen["cache_dir"] == app_service.SERVICE_ROOT / ".image-cache"
    assert seen["ri"] == RI and seen["refresh"] is True


# ------------------------------------- loopback narrowing --
# A long-lived service app used to be allowed all of 127.0.0.0/8, so it could
# reach the web app on 127.0.0.1:8443, the brokers and every other app. It now
# lives on, and may reach, only its own 127.89 address (plus the DNS stub).

def test_i010_service_unit_reaches_only_its_own_address(mods):
    org_apps, _, app_service = mods
    port = org_apps.assign_service_port(SLUG)
    addr = app_service.service_addr(port)
    u = app_service.unit_text(SLUG, org_apps.get_spec(SLUG), port=port)
    allow = [ln for ln in u.splitlines() if ln.startswith("IPAddressAllow=")]
    assert allow == [f"IPAddressAllow={addr}/32 127.0.0.53/32"]
    assert "IPAddressDeny=any" in u
    assert "127.0.0.0/8" not in u and "127.0.0.1" not in u
    assert f"Environment=HOST={addr}" in u


def test_i010_addresses_are_per_port_in_127_89_and_never_host_loopback(mods):
    _, _, app_service = mods
    import ipaddress
    lo, hi = __import__("neo.domain.org_apps", fromlist=["x"]).SERVICE_PORT_RANGE
    addrs = {app_service.service_addr(p) for p in range(lo, hi + 1)}
    assert len(addrs) == hi - lo + 1
    for a in addrs:
        ip = ipaddress.ip_address(a)
        assert ip in ipaddress.ip_network("127.89.0.0/16") and a != "127.0.0.1"


def test_i010_egress_sidecar_listens_on_the_apps_address(mods):
    org_apps, _, app_service = mods
    port = org_apps.assign_service_port(SLUG)
    e = app_service.egress_unit_text(SLUG, org_apps.get_spec(SLUG), port=port)
    assert f"Environment=NEO_EGRESS_HOST={app_service.service_addr(port)}" in e
    # a private_network app keeps 127.0.0.1: its relay dials the proxy there
    pn = dict(org_apps.get_spec(SLUG), private_network={"hosts": ["x.example"]})
    e2 = app_service.egress_unit_text(SLUG, pn, port=port)
    assert "Environment=NEO_EGRESS_HOST=127.0.0.1" in e2


def test_i010_nginx_dials_and_binds_the_apps_address(hosted):
    org_apps, _, app_service = hosted
    body = _block(hosted)
    addr = app_service.service_addr(org_apps.assign_service_port(SLUG))
    port = org_apps.assign_service_port(SLUG)
    assert f"proxy_pass http://{addr}:{port};" in body
    # the unit drops packets FROM 127.0.0.1, so nginx must connect from addr
    assert f"proxy_bind {addr};" in body
    assert f"127.0.0.1:{port}" not in body


def test_i010_narrowing_fails_closed_when_a_line_moves(mods):
    _, _, app_service = mods
    text = "Environment=HOST=127.0.0.1\nIPAddressAllow=127.0.0.0/8 ::1\n"
    with pytest.raises(RuntimeError):
        app_service._narrow_loopback(text, 18500)


def test_i010_probe_connects_from_the_apps_own_address(mods, live_service_port):
    """Real sockets: the server sees the probe arrive FROM the app's address
    (what the unit's ingress filter will check), not from 127.0.0.1."""
    _, _, app_service = mods
    seen = []
    orig = _Quiet.do_GET

    def spy(self):
        seen.append(self.client_address[0])
        return orig(self)
    _Quiet.do_GET = spy
    try:
        r = app_service.probe(SLUG, SPEC, port=live_service_port)
    finally:
        _Quiet.do_GET = orig
    assert r["ok"], r
    assert seen == [app_service.service_addr(live_service_port)]


def test_i010_egress_proxy_main_honours_host_and_refuses_non_loopback(monkeypatch):
    from neo.domain import app_egress_proxy as pxy
    monkeypatch.setenv("NEO_EGRESS_PORT", "1")
    monkeypatch.setenv("NEO_EGRESS_HOST", "10.0.0.5")
    assert pxy._main() == 2
    got = {}

    class Stop(Exception):
        pass

    class Fake:
        def __init__(self, domains, host="127.0.0.1", port=0, never=None):
            got["host"] = host
            raise Stop
    monkeypatch.setattr(pxy, "EgressProxy", Fake)
    monkeypatch.setenv("NEO_EGRESS_HOST", "127.89.72.68")
    with pytest.raises(Stop):
        pxy._main()
    assert got["host"] == "127.89.72.68"


def test_i010_declared_but_ungranted_host_loopback_stays_narrow(mods):
    org_apps, _, app_service = mods
    org_apps.update_app(SLUG, {"permissions": ["host_loopback"]}, actor=OWNER)
    port = org_apps.assign_service_port(SLUG)
    u = app_service.unit_text(SLUG, org_apps.get_spec(SLUG), port=port)
    assert "IPAddressAllow=127.0.0.0/8 ::1" not in u
    assert f"IPAddressAllow={app_service.service_addr(port)}/32 127.0.0.53/32" in u


def test_i010_granted_host_loopback_keeps_the_old_shape_everywhere(hosted):
    """Device Lab binds 127.0.0.1 and dials a host tunnel on 127.0.0.1:8078:
    a human's grant keeps it working, and every surface agrees on 127.0.0.1."""
    org_apps, _, app_service = hosted
    org_apps.update_app(SLUG, {"permissions": ["host_loopback"]}, actor=OWNER)
    org_apps.grant_permission(SLUG, "host_loopback", actor=OWNER)
    spec = org_apps.get_spec(SLUG)
    port = org_apps.assign_service_port(SLUG)
    u = app_service.unit_text(SLUG, spec, port=port)
    assert "IPAddressAllow=127.0.0.0/8 ::1" in u and "Environment=HOST=127.0.0.1" in u
    assert "Environment=NEO_EGRESS_HOST=127.0.0.1" in app_service.egress_unit_text(
        SLUG, spec, port=port)
    body = _block(hosted)
    assert f"proxy_pass http://127.0.0.1:{port};" in body and "proxy_bind" not in body
    assert app_service.health_url(SLUG, spec, port=port).startswith(f"http://127.0.0.1:{port}/")
    # dropping the declaration drops the grant's effect at once
    org_apps.update_app(SLUG, {"permissions": []}, actor=OWNER)
    u2 = app_service.unit_text(SLUG, org_apps.get_spec(SLUG), port=port)
    assert "IPAddressAllow=127.0.0.0/8 ::1" not in u2


def test_i010_host_loopback_is_for_service_apps_only(mods):
    org_apps, _, _ = mods
    assert org_apps._PERMISSION_KINDS["host_loopback"] == ("service",)


@pytest.mark.parametrize("path", ["/x LD_PRELOAD=/tmp/x.so", "/x\nExecStartPre=/bin/sh", '/x"', "/%h", "/x\\", "/x'"])
def test_a_health_path_cannot_add_to_the_unit(mods, path):
    """Environment= takes several variables on a line, split at spaces."""
    org_apps, _, app_service = mods
    bad = {**org_apps.get_spec(SLUG), "health_path": path}
    assert any("health_path" in e for e in org_apps.validate_spec(bad))
    with pytest.raises(ValueError, match="plain path"):     # a record from before the rule
        app_service.unit_text(SLUG, bad, port=18000)
    good = {**bad, "health_path": "/api/health?full=1"}
    assert not any("health_path" in e for e in org_apps.validate_spec(good))
    assert "/api/health?full=1" in app_service.unit_text(SLUG, good, port=18000)


@pytest.mark.parametrize("prefix", ["api", None])
def test_only_a_token_neo_could_have_minted_reaches_the_service(hosted, prefix):
    """nginx matches the DECODED path but asks authz with the text it caught:
    a ``%3F`` or ``%23`` in the token would cut the question short, and a new
    line would end it. Only the letters a real token uses may match."""
    import re

    from neo.web.routes import app_ui
    org_apps, _, _ = hosted
    if prefix is None:
        org_apps.update_app(SLUG, {"api_prefix": None}, actor=OWNER)
        body = _block(hosted)
    else:
        body = _block(hosted, api_prefix=prefix)
    pats = [re.compile(p.replace("(?<", "(?P<"))
            for p in re.findall(r"location ~ (\^/t/\S+) \{", body)]
    assert len(pats) == 2
    real = app_ui.mint_token(SLUG, "member@example.com")
    tails = ("/_echo/data", f"/{prefix or 'x'}/y")
    for tail in tails:
        assert any(p.search(f"/t/{real}{tail}") for p in pats), tail
        for bad in ("?", "#", " ", "\n", "%", ";", "$"):
            assert not any(p.search(f"/t/{real}{bad}x{tail}") for p in pats), (bad, tail)
