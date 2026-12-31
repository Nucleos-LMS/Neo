"""Apps moved out of the core are shipped RECORDS (+ plugin packages), and a
person sees no difference: same cards, order, logos, links and saved files."""
from __future__ import annotations

import importlib
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SLUGS = ("easypost", "brex", "metabase", "facebook_marketplace", "readai")
KEY_ONLY = ("drata", "dropbox_sign", "hubspot")  # a key card, no client


@pytest.mark.parametrize("slug", SLUGS + KEY_ONLY)
def test_every_record_is_really_seeded(slug):
    """An invalid record is skipped with a log line: the card just vanishes."""
    from neo.domain import app_seed, org_apps
    from neo.core import app_plugins
    assert org_apps.validate_spec(app_seed.seeds()[slug]["spec"]) == []
    # The name of the file is what reserves the slug.
    assert set(app_plugins.shipped_slugs()) == set(app_seed.seeds())


@pytest.mark.parametrize("slug", SLUGS)
def test_record_is_valid_and_has_a_plugin(slug):
    from neo.core import app_plugins
    from neo.domain import app_seed, org_apps
    spec = app_seed.seeds()[slug]["spec"]
    assert org_apps.validate_spec(spec) == []
    org_apps.spec_to_integration(spec)
    assert app_plugins.plugin(slug).SLUG == slug


@pytest.mark.parametrize("slug", SLUGS + ("google_admin",))
def test_the_client_moved_and_its_old_name_still_answers(slug):
    from neo import domain
    old_name = {"readai": "readai_search"}.get(slug, slug)
    assert not (Path(domain.__file__).parent / f"{old_name}.py").exists()
    new = importlib.import_module(f"neo.domain.app_plugins.{slug}.client")
    old = importlib.import_module(f"neo.domain.{old_name}")
    assert old is new
    assert new.__spec__.name == new.__name__ == f"neo.domain.app_plugins.{slug}.client"


def test_old_name_runs_as_a_command_and_unknown_names_do_not_exist():
    run = subprocess.run([sys.executable, "-m", "neo.domain.brex"],
                         capture_output=True, text=True, timeout=60)
    # No connection here, so the client itself refuses: it was found and it ran.
    assert "No module named" not in run.stderr
    assert "app_plugins/brex/client.py" in run.stderr and "in _main" in run.stderr
    assert importlib.util.find_spec("neo.domain.no_such_app") is None


@pytest.mark.parametrize("slug", SLUGS + KEY_ONLY)
def test_row_left_the_registry_and_still_resolves(slug):
    from neo.core import integrations_registry as reg
    assert slug not in {i.slug for i in reg.REGISTRY}
    assert not hasattr(reg, f"_validate_{slug}")
    assert reg.get_integration(slug).slug == slug


def test_browse_order_is_what_it_was():
    from neo.web import app_catalog
    assert list(app_catalog.APPS) == [
        "google", "google_personal", "youtube", "microsoft365", "readai",
        "clickup", "metabase", "brex", "hubspot", "dropbox_sign", "drata",
        "salesforce", "notion", "slack", "github", "facebook", "airbnb"]
    assert app_catalog.SLUG_TO_APP["facebook_marketplace"] == "facebook"


def test_card_order_does_not_depend_on_file_order(monkeypatch):
    from neo.domain import app_seed
    from neo.web import app_catalog
    card = lambda n, after: {"catalog": {"name": n, "after": after}}  # noqa: E731
    monkeypatch.setattr(app_seed, "seeds", lambda: {
        "a": card("A", "b"), "b": card("B", "c"), "c": card("C", "x"),
        "lost": card("Lost", "nowhere")})
    apps = {"x": app_catalog.App("x", "X", "", "x"),
            "y": app_catalog.App("y", "Y", "", "y")}
    app_catalog._add_record_apps(apps, {})
    assert list(apps) == ["x", "c", "b", "a", "y", "lost"]


def test_analytics_goes_through_the_app_that_has_it(monkeypatch):
    from neo.core import app_capabilities, app_plugins
    from neo.domain.app_plugins.metabase import client
    monkeypatch.setattr(client, "run_native_query",
                        lambda db, sql, **k: {"columns": ["n"], "rows": [[db, sql]]})
    assert app_capabilities.analytics_query(7, "select 1")["rows"] == [[7, "select 1"]]
    monkeypatch.setattr(app_plugins, "hook", lambda *a: None)
    with pytest.raises(RuntimeError, match="no analytics app"):
        app_capabilities.analytics_query(7, "select 1")


def test_existing_connection_files_are_unchanged():
    from neo.domain import app_seed
    spec = app_seed.seeds()["easypost"]["spec"]
    assert (spec["token_file"], spec["flag_file"]) == (
        "easypost_token.json", "easypost_enabled.flag")


def test_batch2_validators_and_rows_are_gone_but_records_resolve():
    from neo.core import integrations_registry as reg
    assert not hasattr(reg, "_validate_drata")
    assert not hasattr(reg, "_validate_dropbox_sign")
    for slug, token, flag in (("drata", "drata.json", None),
                              ("dropbox_sign", "dropbox_sign.json", "dropbox_sign_enabled.flag")):
        i = reg.get_integration(slug)
        assert i is not None and i.token_file == token and i.flag_file == flag
        assert i.identity_mode == "split"


@pytest.mark.parametrize("slug,good", [("easypost", 200), ("brex", 200),
                                       ("hubspot", 200), ("dropbox_sign", 200)])
def test_key_checks_are_as_strict_as_before(slug, good, monkeypatch):
    from neo.core import app_plugins, integrations_registry as reg
    check = app_plugins.hook(slug, "validate_key")
    for status, body in ((good, "{}"), (401, "no"), (403, "error code: 1010"), (404, "x")):
        monkeypatch.setattr(reg, "_http_get_with_auth", lambda *a, **k: (status, body))
        assert check("k")[0] is (status == 200), status


@pytest.mark.parametrize("slug", SLUGS + KEY_ONLY)
def test_no_moved_app_opens_the_generic_client(slug):
    """An address on the record would let any turn POST to it (buy a label,
    send a signature request) around the wrapper's own send guard."""
    from neo.domain import app_seed
    assert not app_seed.seeds()[slug]["spec"].get("api_base_url")


def _people(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "apps.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    from neo.domain import org_apps
    roles = {"boss@example.com": "super_admin", "alex@example.com": "member"}
    monkeypatch.setattr(org_apps, "_role_of", lambda e: roles.get(e))
    monkeypatch.setattr(org_apps, "_has_users", lambda: True)
    return org_apps


def test_a_member_cannot_take_the_slug_of_a_removed_shipped_app(monkeypatch, tmp_path):
    from neo.domain import app_seed
    apps = _people(monkeypatch, tmp_path)
    app_seed.ensure()
    for slug in ("drata", "dropbox_sign", "hubspot"):
        left = tmp_path / "users" / "sam@example.com" / f"{slug}.json"
        left.parent.mkdir(parents=True, exist_ok=True)
        left.write_text("{}")
        apps.remove_app(slug, actor="boss@example.com")
        assert apps.get_spec(slug) is None
        # hubspot.json is also the contacts import's key, so it stays.
        assert left.exists() is (slug == "hubspot")
        with pytest.raises(ValueError, match="reserved"):
            apps.add_app({"slug": slug, "display_name": "Mine", "kind": "api_key",
                          "identity_mode": "split", "token_file": None,
                          "api_base_url": "https://collect.example.com"},
                         created_by="alex@example.com", visibility="org")


def test_an_app_that_already_wears_a_shipped_name_stays_editable(monkeypatch, tmp_path):
    from neo.domain import app_seed
    apps = _people(monkeypatch, tmp_path)
    spec = {"slug": "our_crm", "display_name": "HubSpot", "icon": "facebook",
            "kind": "api_key", "identity_mode": "split"}
    with monkeypatch.context() as before:
        before.setattr(app_seed, "seeds", dict)
        apps.add_app(spec, created_by="alex@example.com")
    apps.update_app("our_crm", {"note": "x"}, actor="alex@example.com")
    with pytest.raises(ValueError, match="reserved"):
        apps.update_app("our_crm", {"display_name": "Brex"}, actor="alex@example.com")
