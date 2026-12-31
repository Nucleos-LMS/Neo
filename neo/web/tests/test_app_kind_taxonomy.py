"""Apps vs connections — the kind="app" taxonomy.

"A connector to an app ... is a connection" — a credential record for an
external service is a different citizen from a user-generated app. The split
is data, not a UI heuristic, and these tests pin the three walls that make it
real:

* kind="app" is registrable and carries NO connection fields;
* UI pages can only ever exist on a kind="app" record (put_file refuses the
  connection kinds, and a record with pages can't have its kind flipped);
* the Connections surfaces never see an app-kind record
  (``custom_integrations`` skips them), while ``list_specs`` still returns
  them for the apps surfaces.
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("settings_there")

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

OWNER = "blair@example.com"

APP_SPEC = {"slug": "swipe_deck", "display_name": "Candidate Swipe",
            "kind": "app", "identity_mode": "personal", "category": "Hiring"}
CONN_SPEC = {"slug": "acme_portal", "display_name": "Acme Portal",
             "kind": "browser_session", "identity_mode": "org",
             "login_url": "https://portal.acme.com/login"}
PAGE = b"<!doctype html><title>deck</title><h1>swipe</h1>"


@pytest.fixture()
def mods(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "taxonomy.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.domain import app_ui
    importlib.reload(app_ui)
    org_apps.add_app(dict(APP_SPEC), created_by=OWNER)
    org_apps.add_app(dict(CONN_SPEC), created_by=OWNER)
    return org_apps, app_ui


def test_app_kind_is_registrable(mods):
    org_apps, _ = mods
    assert org_apps.get_spec("swipe_deck")["kind"] == "app"


def test_app_kind_refuses_connection_fields(mods):
    org_apps, _ = mods
    for field, value in (("login_url", "https://x.example.com/a"),
                         ("api_base_url", "https://api.example.com/v1"),
                         ("auth_header_style", "bearer")):
        errs = org_apps.validate_spec({**APP_SPEC, field: value})
        assert errs, f"{field} must be refused on kind='app'"


def test_ui_pages_only_on_app_kind(mods):
    org_apps, app_ui = mods
    app_ui.put_file("swipe_deck", "index.html", PAGE, actor=OWNER)
    assert app_ui.has_ui("swipe_deck")
    with pytest.raises(ValueError, match="connection, not an app"):
        app_ui.put_file("acme_portal", "index.html", PAGE, actor=OWNER)
    assert not app_ui.has_ui("acme_portal")


def test_kind_is_immutable_so_pages_stay_on_apps(mods):
    # put_file's gate plus update_app's existing kind-immutability is the
    # whole invariant: pages can never end up on a connection record.
    org_apps, app_ui = mods
    app_ui.put_file("swipe_deck", "index.html", PAGE, actor=OWNER)
    with pytest.raises(ValueError, match="kind can't change"):
        org_apps.update_app("swipe_deck", {"kind": "api_key"}, actor=OWNER)
    assert org_apps.get_spec("swipe_deck")["kind"] == "app"


def test_connections_surface_never_sees_app_kind(mods):
    org_apps, _ = mods
    slugs = {i.slug for i in org_apps.custom_integrations(viewer=OWNER)}
    assert "acme_portal" in slugs
    assert "swipe_deck" not in slugs


def test_apps_surface_still_lists_app_kind(mods):
    org_apps, _ = mods
    slugs = {s["slug"] for s in org_apps.list_specs(viewer=OWNER)}
    assert {"swipe_deck", "acme_portal"} <= slugs


# --- kind="service": an app that also runs a process ----------

SVC_SPEC = {"slug": "tracker_svc", "display_name": "Tracker", "kind": "service",
            "identity_mode": "org", "category": "Support",
            "start_command": "node dist/server/index.js",
            "health_path": "/healthz", "db": "sqlite"}


def _svc(org_apps, **over):
    org_apps.add_app({**SVC_SPEC, **over}, created_by=OWNER)
    return org_apps.get_spec(over.get("slug", SVC_SPEC["slug"]))


def test_a_service_app_is_an_app_not_a_connection(mods):
    org_apps, _ = mods
    assert _svc(org_apps)["kind"] == "service"
    assert "service" in org_apps.ALLOWED_KINDS
    assert "service" not in org_apps.CONNECTION_KINDS


def test_a_service_app_may_carry_pages_because_it_serves_a_client_too(mods):
    """Tracker is a React bundle AND an API. If UI files were refused here the
    kind could not express the app it exists for."""
    org_apps, app_ui = mods
    _svc(org_apps)
    app_ui.put_file("tracker_svc", "index.html", b"<!doctype html>hi", actor=OWNER)
    assert app_ui.get_file("tracker_svc", "index.html") is not None


def test_a_service_needs_to_say_what_to_run(mods):
    org_apps, _ = mods
    errs = org_apps.validate_spec({**SVC_SPEC, "start_command": ""})
    assert any("start_command" in e for e in errs)


def test_postgres_is_refused_because_this_runtime_hosts_no_daemon(mods):
    org_apps, _ = mods
    assert any("postgres" in e for e in
               org_apps.validate_spec({**SVC_SPEC, "db": "postgres"}))


def test_run_fields_are_meaningless_on_a_non_service_and_are_refused(mods):
    org_apps, _ = mods
    assert any("service" in e for e in
               org_apps.validate_spec({**APP_SPEC, "start_command": "node x.js"}))


def test_a_record_cannot_choose_its_own_port(mods):
    """Two records naming the same port collide, and the only symptom is the
    second service failing to bind. So Neo assigns and the record cannot ask."""
    org_apps, _ = mods
    _svc(org_apps)
    assert "port" not in org_apps.ALLOWED_FIELDS
    with pytest.raises(ValueError):
        org_apps.update_app("tracker_svc", {"port": 18500}, actor=OWNER)


def test_port_assignment_is_idempotent_and_never_reuses_a_live_one(mods):
    org_apps, _ = mods
    _svc(org_apps)
    _svc(org_apps, slug="beta_svc", display_name="Beta")
    a = org_apps.assign_service_port("tracker_svc")
    assert org_apps.assign_service_port("tracker_svc") == a   # idempotent
    b = org_apps.assign_service_port("beta_svc")
    assert b != a
    lo, hi = org_apps.SERVICE_PORT_RANGE
    assert lo <= a <= hi and lo <= b <= hi
    assert org_apps.service_port("tracker_svc") == a


def test_a_non_service_gets_no_port(mods):
    org_apps, _ = mods
    with pytest.raises(ValueError):
        org_apps.assign_service_port("swipe_deck")


def test_the_unit_name_is_checked_again_before_it_reaches_sudo(mods):
    """Neo's sudo globs (`systemctl ... echo*`, `tee .../echo-*.service`) are
    broad, and sudo's `*` spans `/`. The safety is the name, so it is
    re-validated here rather than trusted from the caller."""
    org_apps, _ = mods
    assert org_apps.service_unit_name("tracker_svc") == "neo-app-tracker_svc.service"
    for bad in ("../../etc/passwd", "foo.service", "a@b", "foo/bar", "", "Foo"):
        with pytest.raises(ValueError):
            org_apps.service_unit_name(bad)


def test_the_unit_namespace_cannot_name_an_existing_neo_unit(mods):
    """`neo-app-` is its own namespace: a slug can never produce
    `neo-web.service` and have a restart hit the real one."""
    org_apps, _ = mods
    for slug in ("web", "sessions", "neo_web", "slack", "monitor"):
        assert org_apps.service_unit_name(slug).startswith("neo-app-")
        assert org_apps.service_unit_name(slug) != f"neo-{slug}.service"


def test_an_assigned_port_does_not_freeze_the_record(mods):
    """Neo writes `port`; nobody may set it. Those are different rules, and
    collapsing them made an installed service app un-editable — every later
    update_app re-validated the merged spec and died on "unknown fields:
    ['port']"."""
    org_apps, _ = mods
    org_apps.add_app({"slug": "svc_edit", "display_name": "Svc", "kind": "service",
                      "identity_mode": "org", "start_command": "node s.mjs"},
                     created_by=OWNER)
    port = org_apps.assign_service_port("svc_edit")
    org_apps.update_app("svc_edit", {"egress_domains": ["newhost.io"]}, actor=OWNER)
    spec = org_apps.get_spec("svc_edit")
    assert spec["egress_domains"] == ["newhost.io"]
    assert spec["port"] == port, "an edit must not drop the assigned port"
    # ...and setting one by hand is still refused
    with pytest.raises(ValueError, match="unknown fields"):
        org_apps.update_app("svc_edit", {"port": 1234}, actor=OWNER)


def test_api_prefix_is_one_path_segment_or_nothing(mods):
    """It is interpolated into a generated nginx `location` regex, and a bad
    nginx config takes down every site on this box — so the field refuses
    anything it would have to escape rather than trying to escape it."""
    org_apps, _ = mods
    org_apps.add_app({"slug": "svc_px", "display_name": "Svc", "kind": "service",
                      "identity_mode": "org", "start_command": "node s.mjs",
                      "api_prefix": "api"}, created_by=OWNER)
    assert org_apps.get_spec("svc_px")["api_prefix"] == "api"
    for bad in ("api/v2", "a b", "} location / { proxy_pass http://evil;",
                "API", "../etc", "a" * 40):
        with pytest.raises(ValueError, match="api_prefix"):
            org_apps.update_app("svc_px", {"api_prefix": bad}, actor=OWNER)


def test_api_prefix_means_nothing_off_a_service(mods):
    org_apps, _ = mods
    with pytest.raises(ValueError, match="api_prefix"):
        org_apps.add_app({"slug": "ui_px", "display_name": "UI", "kind": "app",
                          "identity_mode": "org", "api_prefix": "api"},
                         created_by=OWNER)
