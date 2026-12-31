"""Runtime app layer — org-level integrations live in the DB, not the git tree.

Alex: "echo adding new apps shouldn't just push to git tree as
these are kind of deployment specific — different orgs and users may have
different apps and customizations." These pin the layer's contract: rows merge
into the registry surface at read time, oauth kinds are refused (they need
code), slugs can't shadow built-ins, and a corrupt row degrades to a log line
rather than taking the dashboard down.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("settings_there")
@pytest.fixture()
def apps(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "orgapps.db"))
    import importlib
    from neo.domain import org_apps
    importlib.reload(org_apps)
    return org_apps


def _spec(**over):
    base = {
        "slug": "acme_expense",
        "display_name": "Acme Expense",
        "kind": "api_key",
        "identity_mode": "org",
        "category": "Finance",
    }
    base.update(over)
    return base


def test_registered_app_appears_in_the_registry_surface(apps):
    apps.add_app(_spec(), created_by="alex@example.com")
    from neo.core import integrations_registry as reg
    merged = reg.all_integrations()
    row = next((i for i in merged if i.slug == "acme_expense"), None)
    assert row is not None, "runtime rows must merge into all_integrations()"
    assert row.identity_mode == "org"
    assert row.token_file == "acme_expense_token.json"  # sensible default
    assert reg.get_integration("acme_expense") is not None
    # And the static registry FILE was not touched — that is the whole point.
    assert not any(i.slug == "acme_expense" for i in reg.REGISTRY)


def test_oauth_kind_is_refused(apps):
    errs = apps.validate_spec(_spec(kind="oauth"))
    assert any("oauth" in e for e in errs), (
        "an oauth record without its oauth block is a dead Connect button"
    )


def test_identity_mode_is_required(apps):
    errs = apps.validate_spec(_spec(identity_mode=""))
    assert any("identity_mode" in e for e in errs)


def test_cannot_shadow_a_builtin_slug(apps):
    errs = apps.validate_spec(_spec(slug="notion"))
    assert any("shadow" in e for e in errs)


def test_token_file_cannot_escape_the_creds_dir(apps):
    errs = apps.validate_spec(_spec(token_file="../../etc/passwd"))
    assert any("bare filename" in e for e in errs)
    errs = apps.validate_spec(_spec(token_file=".hidden"))
    assert any("bare filename" in e for e in errs)


def test_unknown_fields_are_refused_not_smuggled(apps):
    errs = apps.validate_spec(_spec(start_route="/auth/evil/start"))
    assert any("unknown fields" in e for e in errs), (
        "code-backed fields (routes, validators) must not be settable from a row"
    )


def test_remove_and_corrupt_rows_degrade_gracefully(apps):
    apps.add_app(_spec(), created_by="alex@example.com")
    assert apps.remove_app("acme_expense") is True
    assert apps.remove_app("acme_expense") is False
    # A corrupt row is skipped, not fatal.
    conn = apps._conn()
    conn.execute("INSERT INTO org_apps (slug, spec_json) VALUES ('bad', 'not json')")
    conn.commit(); conn.close()
    assert apps.custom_integrations() == []


def test_registry_fails_open_without_the_db(apps, monkeypatch):
    """A broken org_apps layer must never take the dashboard down."""
    from neo.core import integrations_registry as reg
    monkeypatch.setattr(apps, "custom_integrations",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    merged = reg.all_integrations()
    assert len(merged) == len(reg.REGISTRY)


# ---------------------------------------------------------------------------
# Ownership + sharing: "any user (org based by default,
# not external invited users) should be able to make apps and set them to be
# private, shared with individual users external or internal, shared within
# org … It is editing echo itself that needs to be admin gated."
# ---------------------------------------------------------------------------

import sqlite3 as _sq
import time as _t
import uuid as _u


def _seed_user(apps, email, role, primary=False):
    conn = _sq.connect(apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (_u.uuid4().hex, email, role, int(primary), int(_t.time())),
    )
    conn.commit(); conn.close()


@pytest.fixture()
def org(apps):
    _seed_user(apps, "alex@example.com", "super_admin", primary=True)
    _seed_user(apps, "blair@example.com", "member")
    _seed_user(apps, "parker@example.com", "member")
    _seed_user(apps, "mailbox1129@mail.example", "guest")
    return apps


def test_any_org_member_can_create_a_guest_cannot(org):
    org.add_app(_spec(slug="finleys_app"), created_by="blair@example.com")
    with pytest.raises(ValueError, match="org members"):
        org.add_app(_spec(slug="guest_app"), created_by="mailbox1129@mail.example")


def test_private_by_default_invisible_to_other_members(org):
    org.add_app(_spec(slug="finleys_app"), created_by="blair@example.com")
    assert [a["slug"] for a in org.list_specs(viewer="blair@example.com")] == ["finleys_app"]
    assert org.list_specs(viewer="parker@example.com") == []
    # Super-admin sees everything (cleanup path), same as devices.
    assert [a["slug"] for a in org.list_specs(viewer="alex@example.com")] == ["finleys_app"]


def test_org_visibility_reaches_members_but_not_guests(org):
    org.add_app(_spec(slug="finleys_app"), created_by="blair@example.com",
                visibility="org")
    assert [a["slug"] for a in org.list_specs(viewer="parker@example.com")] == ["finleys_app"]
    assert org.list_specs(viewer="mailbox1129@mail.example") == []


def test_org_guests_visibility_reaches_guests(org):
    org.add_app(_spec(slug="finleys_app"), created_by="blair@example.com",
                visibility="org_guests")
    assert [a["slug"] for a in org.list_specs(viewer="mailbox1129@mail.example")] == ["finleys_app"]


def test_per_person_share_internal_or_external(org):
    org.add_app(_spec(slug="finleys_app"), created_by="blair@example.com")
    org.share_app("finleys_app", "mailbox1129@mail.example", actor="blair@example.com")
    org.share_app("finleys_app", "parker@example.com", actor="blair@example.com")
    assert [a["slug"] for a in org.list_specs(viewer="mailbox1129@mail.example")] == ["finleys_app"]
    assert [a["slug"] for a in org.list_specs(viewer="parker@example.com")] == ["finleys_app"]
    org.revoke_share("finleys_app", "parker@example.com", actor="blair@example.com")
    assert org.list_specs(viewer="parker@example.com") == []


def test_only_the_owner_manages(org):
    org.add_app(_spec(slug="finleys_app"), created_by="blair@example.com")
    with pytest.raises(PermissionError):
        org.share_app("finleys_app", "x@y.com", actor="parker@example.com")
    with pytest.raises(PermissionError):
        org.set_visibility("finleys_app", "org", actor="parker@example.com")
    with pytest.raises(ValueError, match="belongs to"):
        org.add_app(_spec(slug="finleys_app", display_name="Stolen"),
                    created_by="parker@example.com")
    # Super-admin cleanup works (owner left the org).
    org.set_visibility("finleys_app", "org", actor="alex@example.com")


def test_public_is_refused_until_safeguards_exist(org):
    with pytest.raises(ValueError, match="public"):
        org.add_app(_spec(slug="pub_app"), created_by="blair@example.com",
                    visibility="public")
    org.add_app(_spec(slug="finleys_app"), created_by="blair@example.com")
    with pytest.raises(ValueError, match="public"):
        org.set_visibility("finleys_app", "public", actor="blair@example.com")


def test_registry_dashboard_respects_visibility(org):
    """The merged registry surface is viewer-filtered — a private app never
    renders on someone else's dashboard."""
    from neo.core import integrations_registry as reg
    org.add_app(_spec(slug="finleys_app"), created_by="blair@example.com")
    mine = [i.slug for i in reg.all_integrations(viewer="blair@example.com")]
    robs = [i.slug for i in reg.all_integrations(viewer="parker@example.com")]
    assert "finleys_app" in mine
    assert "finleys_app" not in robs


def test_sandbox_only_fields_do_not_hide_the_row(apps):
    """Declaring a PERMISSION must not un-render the app.

    `permissions` and `egress_domains` are sandbox vocabulary — app_run reads
    them, Integration has no such attributes. They used to reach
    Integration(**spec), raise TypeError, and drop the whole row with only a
    log line: bill_spend declared `permissions: ["device_browser"]`, exactly
    as CLAUDE.md instructs, and vanished from /integrations while AppClient
    reported AppNotFound. The row must survive its own capability declaration.
    """
    apps.add_app(
        _spec(kind="browser_session",
              login_url="https://acme.com/login",
              permissions=["device_browser", "files"],
              egress_domains=["api.acme.com"]),
        created_by="alex@example.com",
    )
    rows = apps.custom_integrations()
    assert [r.slug for r in rows] == ["acme_expense"], (
        "a record that declares a permission still belongs on the dashboard"
    )
    # ...and the sandbox fields stay OUT of the dashboard object.
    assert not hasattr(rows[0], "permissions")
    assert not hasattr(rows[0], "egress_domains")
    # The declaration itself is untouched on the record the sandbox reads.
    assert apps.get_spec("acme_expense")["permissions"] == [
        "device_browser", "files",
    ]
