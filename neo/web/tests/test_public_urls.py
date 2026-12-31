"""neo.core.public_urls + the desktop installer route (workstream W4).

The contract: every host the code needs comes from org settings, and an
UNCONFIGURED instance gets "" / [] (a relative link, app UIs off, no legacy
redirect) — never another organisation's hostname.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.core import org_config, public_urls as pu  # noqa: E402

_ENV = ("VULCAN_PUBLIC_URL", "NEO_APPS_BASE_DOMAIN", "NEO_APPS_HOST_TEMPLATE",
        "ECHO_APPS_HOST_TEMPLATE", "NEO_FEED_HOST", "NEO_LEGACY_HOSTS")


@pytest.fixture
def settings(monkeypatch):
    for k in _ENV:
        monkeypatch.delenv(k, raising=False)
    vals: dict = {}

    def fake_get(key, default=None, **_kw):
        if key not in org_config.REGISTRY:
            raise org_config.OrgConfigError(key) if hasattr(org_config, "OrgConfigError") \
                else KeyError(key)
        return vals.get(key, org_config.REGISTRY[key][1])

    monkeypatch.setattr(org_config, "get", fake_get)
    monkeypatch.setattr(org_config, "public_base_url",
                        lambda **_kw: vals.get("public_base_url", ""))
    return vals


def test_keys_registered():
    for k in ("apps_base_domain", "domain_feed_host", "domain_legacy_hosts"):
        typ, default, desc, admin_only = org_config.REGISTRY[k]
        assert typ is str and default == "" and desc and admin_only is True


def test_unconfigured_is_neutral(settings):
    assert pu.base_url() == ""
    assert pu.url("/app") == "/app"
    assert pu.host() == ""
    assert pu.apps_base_domain() == ""
    assert pu.apps_host_template() == ""
    assert pu.app_origin("my_app") == ""
    assert pu.feed_host() == ""
    assert pu.legacy_hosts() == []


def test_configured(settings):
    settings.update({
        "public_base_url": "https://neo.example.com/",
        "apps_base_domain": "Apps.Neo.Example.com.",
        "domain_feed_host": "https://updates.neo.example.com",
        "domain_legacy_hosts": "old.example.com, neo.example.com,OLD.example.com,",
    })
    assert pu.base_url() == "https://neo.example.com"
    assert pu.url("app/") == "https://neo.example.com/app/"
    assert pu.host() == "neo.example.com"
    assert pu.apps_host_template() == "{slug}.apps.neo.example.com"
    assert pu.app_origin("My_App") == "https://my-app.apps.neo.example.com"
    assert pu.feed_host() == "updates.neo.example.com"
    # deduped, normalised, and never the current public host
    assert pu.legacy_hosts() == ["old.example.com"]


def test_env_wins(settings, monkeypatch):
    settings["apps_base_domain"] = "apps.example.com"
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", "{slug}.legacy-tpl.example.com")
    assert pu.apps_host_template() == "{slug}.legacy-tpl.example.com"
    monkeypatch.setenv("NEO_APPS_HOST_TEMPLATE", "{slug}.neo-tpl.example.com")
    assert pu.apps_host_template() == "{slug}.neo-tpl.example.com"
    monkeypatch.setenv("NEO_FEED_HOST", "feed.example.com")
    assert pu.feed_host() == "feed.example.com"


def test_broken_settings_never_raise(monkeypatch):
    def boom(*_a, **_kw):
        raise RuntimeError("db gone")
    for k in _ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(org_config, "get", boom)
    monkeypatch.setattr(org_config, "public_base_url", boom)
    assert pu.base_url() == "" and pu.apps_host_template() == "" and pu.legacy_hosts() == []


# ------------------------------------------------- desktop installer route

def test_desktop_installers_carry_placeholder_not_a_host():
    d = REPO / "neo" / "web" / "static" / "desktop"
    for name in ("install.sh", "install.ps1"):
        text = (d / name).read_text()
        assert "__NEO_SERVER__" in text, name
        assert "nucleos" not in text.lower(), name


def test_desktop_installer_render_fills_origin():
    from neo.web.routes import desktop_install as di
    body = di.render("install.sh", "https://neo.example.com/")
    assert body and "__NEO_SERVER__" not in body
    assert "https://neo.example.com" in body
    assert di.render("nope.sh", "https://neo.example.com") is None


def test_desktop_installer_origin_prefers_setting(monkeypatch):
    from neo.web.routes import desktop_install as di
    monkeypatch.delenv("VULCAN_PUBLIC_URL", raising=False)
    req = SimpleNamespace(headers={"x-forwarded-host": "old.example.com",
                                   "x-forwarded-proto": "https"},
                          base_url="http://127.0.0.1:8443/")
    monkeypatch.setattr(org_config, "public_base_url", lambda **_kw: "https://neo.example.com")
    assert di._origin(req) == "https://neo.example.com"
    monkeypatch.setattr(org_config, "public_base_url", lambda **_kw: "")
    assert di._origin(req) == "https://old.example.com"


# ------------------------------------------- desktop availability

def test_desktop_availability_reports_only_what_exists(tmp_path, monkeypatch):
    """Every instance but the publisher's offered an install command whose
    archive was a 404. available.json is what the SPA hides it by."""
    from neo.web.routes import desktop_install as di
    monkeypatch.setattr(di, "_DIR", tmp_path)
    monkeypatch.setattr(di, "_TRACKED_DIR", tmp_path / "tracked")  # no fallback copy
    (tmp_path / "install.sh").write_text("x")
    (tmp_path / "install.ps1").write_text("x")
    a = di.availability()
    assert a == {"mac": False, "mac_arm64": False, "mac_x64": False, "win": False,
                 "win_installer": None, "version": None,
                 "mac_zip_arm64": None, "mac_zip_x64": None, "mac_gatekeeper_steps": True}
    (tmp_path / "Echo-mac-AppleSilicon.tgz").write_bytes(b"x")   # pre-0.7.0 name
    (tmp_path / "Neo-windows-x64.tgz").write_bytes(b"x")
    (tmp_path / "Neo-Setup.exe").write_bytes(b"x")
    (tmp_path / "Echo-Setup.exe").write_bytes(b"x")
    (tmp_path / "manifest.json").write_text('{"version": "0.7.0"}')
    a = di.availability()
    assert a["mac"] and a["mac_arm64"] and not a["mac_x64"]
    assert a["win"] and a["win_installer"] == "Neo-Setup.exe"
    assert a["version"] == "0.7.0"
    (tmp_path / "install.sh").unlink()
    assert di.availability()["mac"] is False      # no installer, no command


def test_desktop_availability_reports_the_mac_zips_and_gatekeeper_flag(tmp_path, monkeypatch):
    """One-click download. The zip is offered only
    when it exists; the Gatekeeper steps go away only for a notarized build."""
    from neo.web.routes import desktop_install as di
    monkeypatch.setattr(di, "_DIR", tmp_path)
    (tmp_path / "Neo-mac-AppleSilicon.zip").write_bytes(b"x")
    a = di.availability()
    assert a["mac_zip_arm64"] == "Neo-mac-AppleSilicon.zip" and a["mac_zip_x64"] is None
    assert a["mac_gatekeeper_steps"] is True             # no build info: show them
    (tmp_path / "desktop-build.json").write_text('{"gatekeeper_steps": true}')
    assert di.availability()["mac_gatekeeper_steps"] is True
    (tmp_path / "desktop-build.json").write_text('{"gatekeeper_steps": false}')
    assert di.availability()["mac_gatekeeper_steps"] is False
    (tmp_path / "desktop-build.json").write_text('not json')
    assert di.availability()["mac_gatekeeper_steps"] is True
    (tmp_path / "Neo-mac-Intel.zip").write_bytes(b"x")
    assert di.availability()["mac_zip_x64"] == "Neo-mac-Intel.zip"


def test_desktop_availability_route_is_ahead_of_static():
    from neo.web.routes import desktop_install as di
    app = SimpleNamespace(router=SimpleNamespace(routes=[]))
    di.register_router(app)
    paths = [r.path for r in app.router.routes]
    assert "/static/desktop/available.json" in paths


def test_installers_fall_back_to_the_pre_neo_archive_names():
    d = REPO / "neo" / "web" / "static" / "desktop"
    sh = (d / "install.sh").read_text()
    assert '${TGZ/Neo-/Echo-}' in sh
    ps1 = (d / "install.ps1").read_text()
    assert "Echo-windows-x64.tgz" in ps1 and "Neo-windows-x64.tgz" in ps1


# ------------------------------------------------ login names the instance

def test_login_instance_names_org_and_host(monkeypatch):
    from neo.web.routes.auth import login_instance
    monkeypatch.setattr(org_config, "get", lambda k, *a, **kw: "Acme Co" if k == "org_name" else None)
    req = SimpleNamespace(headers={"x-forwarded-host": "neo.acme.example, proxy"},
                          url=SimpleNamespace(hostname="127.0.0.1"))
    assert login_instance(req) == "Acme Co · neo.acme.example"
    monkeypatch.setattr(org_config, "get", lambda k, *a, **kw: None)
    req = SimpleNamespace(headers={}, url=SimpleNamespace(hostname="box.example"))
    assert login_instance(req) == "box.example"


def test_login_template_shows_the_instance():
    html = (REPO / "neo" / "web" / "templates" / "login.html").read_text()
    assert "{% if instance %}" in html and "{{ instance }}" in html


def test_install_prompt_is_gated_on_availability():
    src = (REPO / "web" / "src" / "components" / "InstallPrompt.tsx").read_text()
    assert "/static/desktop/available.json" in src
    assert "a.mac" in src and "a.win_installer" in src
    # No hard-coded installer name: the server says which file it has.
    assert "/static/desktop/Echo-Setup.exe" not in src
