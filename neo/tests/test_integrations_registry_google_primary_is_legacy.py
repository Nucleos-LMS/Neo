"""Pin the legacy-Google card framing for google_primary.

After the M365 migration, the Gmail + Calendar scopes on
``oauth_tokens.json`` are dead — but the Drive scope is still load-
bearing during the SharePoint port. Without this framing the
/integrations page renders google_primary with:

  - display name "Google (primary)"
  - a red ``last refresh error: unauthorized_client...`` banner
  - a Refresh-now button that will 401 forever

The fix (web app CSP/UX tech-debt cleanup, item 5a):

  - display name → "Google Drive (older sign-in)"
  - actions tuple drops "refresh", keeps "disconnect"
  - status_for hides last_refresh_error so the banner doesn't render
  - registry exposes a ``note`` field surfaced as a subtitle

These tests pin each leg.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest



@pytest.fixture
def registry(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    from neo.core import integrations_registry as reg
    importlib.reload(reg)
    return reg, creds


def _google_primary(registry_mod):
    integ = registry_mod.get_integration("google_primary")
    assert integ is not None, "google_primary missing from REGISTRY"
    return integ


def test_google_primary_display_name_signals_legacy(registry):
    reg, _ = registry
    integ = _google_primary(reg)
    assert "older sign-in" in integ.display_name.lower(), (
        f"google_primary display_name must signal legacy framing — "
        f"got {integ.display_name!r}"
    )
    assert "Drive" in integ.display_name


def test_google_primary_has_no_refresh_action(registry):
    reg, _ = registry
    integ = _google_primary(reg)
    assert "refresh" not in integ.actions, (
        f"google_primary must not offer Refresh (dead Gmail/Calendar "
        f"scopes will 401 forever) — got actions={integ.actions!r}"
    )
    # Disconnect should remain so the row can be retired post-port.
    assert "disconnect" in integ.actions


def test_google_primary_mailbox_status_marks_legacy_drive_only(registry):
    reg, _ = registry
    integ = _google_primary(reg)
    assert integ.mailbox_status == "legacy_drive_only", (
        f"google_primary.mailbox_status must be 'legacy_drive_only' so "
        f"status_for suppresses the refresh-error banner — got "
        f"{integ.mailbox_status!r}"
    )


def test_google_primary_carries_explanatory_note(registry):
    reg, _ = registry
    integ = _google_primary(reg)
    assert integ.note, "google_primary must carry an explanatory note"
    # The note says what this sign-in is still used for.
    assert "Drive" in integ.note


def test_status_for_suppresses_last_refresh_error_on_legacy_card(registry):
    """Even if oauth_tokens.json has a last_refresh_error baked in,
    status_for must hide it on the google_primary card so the banner
    doesn't render."""
    reg, creds = registry
    token_path = creds / "oauth_tokens.json"
    token_path.write_text(json.dumps({
        "access_token": "at",
        "refresh_token": "rt",
        "last_refresh_error": (
            '{"error": "unauthorized_client", "error_description": "..."}'
        ),
        "email": "alex@example.com",
    }))
    integ = _google_primary(reg)
    status = reg.status_for(integ)
    assert status["last_refresh_error"] is None, (
        f"status_for must hide last_refresh_error for legacy_drive_only "
        f"cards — got {status['last_refresh_error']!r}"
    )
    # The display_name still flows through verbatim.
    assert "older sign-in" in status["display_name"].lower()


def test_list_groups_carries_note_and_mailbox_status_through(registry):
    """The list_groups() payload is what /integrations renders — the
    new fields must reach the template."""
    reg, _ = registry
    payload = reg.list_groups()
    by_slug = {r["slug"]: r for g in payload["groups"] for r in g["rows"]}
    google = by_slug["google_primary"]
    assert google.get("mailbox_status") == "legacy_drive_only"
    assert google.get("note")
    assert "refresh" not in google["actions"]
