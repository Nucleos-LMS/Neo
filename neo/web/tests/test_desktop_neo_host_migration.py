"""Echo -> Neo: the desktop app talks to neo.<org>, not echo.<org>.

Avery: the desktop apps must not still name the echo.<org> host
or say "Echo" in them. Both hosts serve the SAME instance (one backend, one device
store; a paired device token is a hash lookup with no host in it), so:

* the publish stamp (server-default.json) names the neo.<org> twin when the
  configured base is still echo.<org> and the twin is this same instance;
* an install already saved on https://echo.<org> moves to the stamped
  https://neo.<org> on launch, keeping its device token — and ONLY that exact
  pair moves; any other saved server is left alone;
* "Connect this Mac" from neo.<org> on a device still saved as echo.<org> is
  the same server under its new name: no unpair;
* the installers write the twin into a new device, and the web app is only
  ever handed Neo-* file names to link.

The desktop half drives the REAL desktop/server.js + config.js + deeplink.js
under node with HOME pointed at a temp dir. No hostname is named in the
desktop code: the stamp carries it.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[3]
DESKTOP = REPO / "desktop"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not available")

OLD = "https://echo.acme.test"
NEW = "https://neo.acme.test"


def _node(script: str, home: Path) -> dict:
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
    p = subprocess.run(["node", "-e", script], cwd=str(DESKTOP), env=env,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout.strip().splitlines()[-1])


def _seed(home: Path, **vals) -> None:
    d = home / ".echo-desktop"
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text(json.dumps(vals))


def _cfg(home: Path) -> dict:
    p = home / ".echo-desktop" / "config.json"
    return json.loads(p.read_text()) if p.exists() else {}


# --------------------------------------------------------- desktop: the rule

@needs_node
@pytest.mark.parametrize("saved,stamp,want", [
    (OLD, NEW, NEW),                                   # the rename: moves
    (OLD + "/", NEW + "/", NEW),                       # trailing slashes
    ("https://ECHO.acme.test", NEW, NEW),              # case
    (OLD, OLD, ""),                                    # already the stamp
    (NEW, NEW, ""),                                    # already moved
    (OLD, "https://neo.other.test", ""),               # another org's neo: stays
    ("https://custom.acme.test", NEW, ""),             # a custom host: stays
    ("https://echo.acme.test:8443", NEW, ""),          # a different port: stays
    ("http://localhost:8443", NEW, ""),                # a dev server: stays
    (OLD, "", ""),                                     # no stamp: nothing to move to
    ("", NEW, ""),                                     # nothing saved
    ("https://echo.", "https://neo.", ""),             # degenerate host
    (NEW, OLD, ""),                                    # never backwards
])
def test_renamed_twin_moves_only_the_exact_echo_to_neo_pair(tmp_path, saved, stamp, want):
    r = _node("const s=require('./server');"
              f"console.log(JSON.stringify({{v: s.renamedTwin({json.dumps(saved)}, {json.dumps(stamp)})}}));",
              tmp_path)
    assert r["v"] == want


@needs_node
def test_base_prefers_the_stamped_neo_twin_over_a_saved_echo_host(tmp_path):
    r = _node("const s=require('./server');"
              "console.log(JSON.stringify({"
              f"moved: s.base({{serverBase: {json.dumps(OLD)}}}, {json.dumps(NEW)}),"
              f"other: s.base({{serverBase: 'https://custom.acme.test'}}, {json.dumps(NEW)}),"
              f"none: s.base({{serverBase: ''}}, {json.dumps(NEW)}),"
              f"nostamp: s.base({{serverBase: {json.dumps(OLD)}}}, ''),"
              f"title: s.windowTitle(s.base({{serverBase: {json.dumps(OLD)}}}, {json.dumps(NEW)}))"
              "}));", tmp_path)
    assert r["moved"] == NEW
    assert r["other"] == "https://custom.acme.test"
    assert r["none"] == NEW
    assert r["nostamp"] == OLD
    assert "echo" not in r["title"].lower() and r["title"].endswith("neo.acme.test")


@needs_node
def test_launch_migration_persists_neo_and_keeps_the_device_token(tmp_path):
    _seed(tmp_path, serverBase=OLD, secret="tok-123", autoStartBridge=True, bridgeWanted=True)
    r = _node("const s=require('./server');"
              f"console.log(JSON.stringify({{moved: s.migrateRenamedHost({json.dumps(NEW)})}}));",
              tmp_path)
    assert r["moved"] == NEW
    cfg = _cfg(tmp_path)
    assert cfg["serverBase"] == NEW
    assert cfg["secret"] == "tok-123"          # same server: still paired
    assert cfg["bridgeWanted"] is True
    # Idempotent: a second launch changes nothing.
    r = _node("const s=require('./server');"
              f"console.log(JSON.stringify({{moved: s.migrateRenamedHost({json.dumps(NEW)})}}));",
              tmp_path)
    assert r["moved"] == ""


@needs_node
def test_launch_migration_leaves_any_other_server_alone(tmp_path):
    _seed(tmp_path, serverBase="https://custom.acme.test", secret="tok-9")
    r = _node("const s=require('./server');"
              f"console.log(JSON.stringify({{moved: s.migrateRenamedHost({json.dumps(NEW)})}}));",
              tmp_path)
    assert r["moved"] == ""
    assert _cfg(tmp_path) == {"serverBase": "https://custom.acme.test", "secret": "tok-9"}


@needs_node
def test_main_runs_the_migration_before_the_bridge_and_window(tmp_path):
    src = (DESKTOP / "main.js").read_text()
    ready = src.index("app.whenReady().then(")
    mig = src.index("server.migrateRenamedHost()", ready)
    assert mig < src.index("wireBridge();", ready) < src.index("createMainWindow();", ready)


@needs_node
def test_connect_link_to_the_neo_twin_keeps_the_token(tmp_path):
    """0.8.4 devices still saved on echo.<org>: the web app's "Connect this
    Mac" link (neo://connect?server=https://neo.<org>) must not unpair."""
    _seed(tmp_path, serverBase=OLD, secret="tok-1")
    script = ("const d=require('./deeplink'); const config=require('./config');"
              "const server=require('./server');"
              "d.handleConnectUrl(%s, {config, normalize: server.normalize, confirm: () => true})"
              ".then(r => console.log(JSON.stringify(r)));")
    r = _node(script % json.dumps("neo://connect?server=" + NEW), tmp_path)
    assert r["ok"] and r["changed"]
    assert _cfg(tmp_path)["serverBase"] == NEW and _cfg(tmp_path)["secret"] == "tok-1"
    # A genuinely different server still drops the token.
    r = _node(script % json.dumps("neo://connect?server=https://neo.other.test"), tmp_path)
    assert r["ok"] and r["changed"]
    assert _cfg(tmp_path)["secret"] == ""


# ------------------------------------------------- server: the publish stamp

@pytest.fixture
def org(monkeypatch):
    from neo.core import org_config
    monkeypatch.delenv("NEO_PUBLIC_BASE_URL", raising=False)
    state = SimpleNamespace(base=OLD, origins=[OLD])
    monkeypatch.setattr(org_config, "public_base_url", lambda **_k: state.base)
    monkeypatch.setattr(org_config, "public_origins", lambda **_k: list(state.origins))
    return state


def test_neo_twin_names_the_renamed_host():
    from neo.release import desktop_local as dl
    assert dl.neo_twin(OLD) == NEW
    assert dl.neo_twin(OLD + "/") == NEW
    assert dl.neo_twin("https://echo.acme.test:8443") == "https://neo.acme.test:8443"
    assert dl.neo_twin(NEW) == ""
    assert dl.neo_twin("https://custom.acme.test") == ""
    assert dl.neo_twin("") == ""
    assert dl.neo_twin("ftp://echo.acme.test") == ""


def test_stamp_is_the_neo_twin_when_it_is_a_configured_alias(org, monkeypatch):
    from neo.release import desktop_local as dl
    monkeypatch.setattr(dl, "_same_instance", lambda *a, **k: pytest.fail("no probe needed"))
    org.origins = [OLD, NEW]
    assert dl.public_base() == NEW


def test_stamp_probes_the_twin_and_takes_it_only_when_same_instance(org, monkeypatch):
    from neo.release import desktop_local as dl
    asked = []
    monkeypatch.setattr(dl, "_same_instance", lambda a, b, **k: asked.append((a, b)) or True)
    assert dl.public_base() == NEW and asked == [(OLD, NEW)]
    monkeypatch.setattr(dl, "_same_instance", lambda a, b, **k: False)
    assert dl.public_base() == OLD                    # unproven twin: keep the base
    monkeypatch.setattr(dl, "_same_instance", lambda *a, **k: pytest.fail("probe=False"))
    assert dl.public_base(probe=False) == OLD


def test_stamp_leaves_a_non_echo_base_and_an_explicit_override_alone(org, monkeypatch):
    from neo.release import desktop_local as dl
    monkeypatch.setattr(dl, "_same_instance", lambda *a, **k: pytest.fail("not an echo host"))
    org.base, org.origins = "https://custom.acme.test", ["https://custom.acme.test"]
    assert dl.public_base() == "https://custom.acme.test"
    org.base, org.origins = OLD, [OLD, NEW]
    monkeypatch.setenv("NEO_PUBLIC_BASE_URL", "https://pinned.acme.test/")
    assert dl.public_base() == "https://pinned.acme.test"


def test_same_instance_requires_identical_nonempty_manifests(monkeypatch):
    from neo.release import desktop_local as dl
    bodies = {}

    class _R:
        def __init__(self, b): self.b = b
        def read(self, _n): return self.b
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_open(req, timeout=0):
        url = req.full_url
        if url not in bodies:
            raise OSError("unreachable")
        return _R(bodies[url])

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    m = "/static/desktop/manifest.json"
    bodies = {OLD + m: b'{"version": "0.8.5"}', NEW + m: b'{"version": "0.8.5"}'}
    assert dl._same_instance(OLD, NEW) is True
    bodies[NEW + m] = b'{"version": "0.8.4"}'
    assert dl._same_instance(OLD, NEW) is False
    bodies = {OLD + m: b"", NEW + m: b""}
    assert dl._same_instance(OLD, NEW) is False
    bodies = {OLD + m: b"{}"}
    assert dl._same_instance(OLD, NEW) is False


def test_publish_script_stamps_through_desktop_local():
    text = (REPO / "tools" / "publish_desktop.sh").read_text()
    assert "desktop_local.public_base()" in text
    assert "org_config.public_base_url())' 2>/dev/null" not in text


# ------------------------------------------------- server: installers + links

def _req(host: str):
    return SimpleNamespace(headers={"x-forwarded-host": host, "x-forwarded-proto": "https"},
                           base_url="http://127.0.0.1:8443/")


def test_installer_names_the_twin_when_fetched_from_it(org, monkeypatch):
    from neo.release import desktop_local as dl
    from neo.web.routes import desktop_install as di
    monkeypatch.delenv("VULCAN_PUBLIC_URL", raising=False)
    monkeypatch.setattr(dl, "_same_instance", lambda *a, **k: pytest.fail("no probe in a request"))
    assert di._origin(_req("neo.acme.test")) == NEW       # came in on the twin
    assert di._origin(_req("echo.acme.test")) == OLD      # unproven: the base
    assert di._origin(_req("evil.test")) == OLD           # never a random host
    org.origins = [OLD, NEW]
    assert di._origin(_req("echo.acme.test")) == NEW      # configured alias


def test_web_app_is_only_handed_neo_file_names(tmp_path, monkeypatch):
    from neo.web.routes import desktop_install as di
    monkeypatch.setattr(di, "_DIR", tmp_path)
    for n in ("install.ps1", "Echo-windows-x64.tgz", "Echo-Setup.exe", "Echo-Setup-0.6.5.exe"):
        (tmp_path / n).write_bytes(b"x")
    a = di.availability()
    assert a["win"] is True                    # install.ps1 still has an archive
    assert a["win_installer"] is None          # but no Echo-* file is offered
    (tmp_path / "Neo-Setup.exe").write_bytes(b"x")
    assert di.availability()["win_installer"] == "Neo-Setup.exe"
    assert (tmp_path / "Echo-Setup.exe").exists()   # nothing deleted
    for v in di.availability().values():
        assert not (isinstance(v, str) and v.startswith("Echo"))
