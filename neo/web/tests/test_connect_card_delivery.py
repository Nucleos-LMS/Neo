"""A [CONNECT_CARD] marker must survive delivery as a real card row.

The regression: the enrichment
block called ``_default_runtime_for(app, ...)`` with no ``app`` in scope, so
every known slug raised NameError. The surrounding try/except then reset
``connect_cards = []`` — but parsing had ALREADY stripped the marker from the
prose. Net effect: Neo said "here's the card", the marker vanished, and no
card row was ever written.

Two invariants, both of which were broken:
  1. A parsed connect card always reaches the store as kind="connect".
  2. Enrichment failure degrades ONE card's metadata; it never drops cards.
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import pytest


class _Store:
    """Minimal store: records appends, no-ops the rest of the pipeline."""

    def __init__(self):
        self.appended = []

    def append_vulcan_message(self, **kw):
        self.appended.append(kw)
        return len(self.appended)

    def list_vulcan_messages(self, tn, since_id=0):
        return []

    def update_task(self, *a, **kw):
        return None

    def apply_turn_meta(self, *a, **kw):
        return None

    def set_ai_title(self, *a, **kw):
        return None

    def set_message_turn_tools(self, *a, **kw):
        return None

    def get_connection_runtime(self, slug):
        return "Owners-MacBook-Air.local"


@pytest.fixture
def quiet_pipeline(monkeypatch):
    """Silence the outbound half of delivery (mirroring, push).

    Also pins the registry lookup to a fixed fake row. `expenses_app` is a
    RUNTIME app record, so a real lookup reads the state DB — and any test
    that repoints NEO_STATE_DB (e.g. the setup-wizard suite) would make
    this file pass or fail depending on collection order. The behaviour under
    test is delivery, not registry storage.
    """
    from neo.web.routes import tasks as tasks_mod
    from neo.core import integrations_registry as reg_mod

    monkeypatch.setattr(tasks_mod, "mirror_to_channels",
                        lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(tasks_mod, "_hold_group_posts",
                        lambda *a, **kw: set(), raising=False)
    monkeypatch.setattr(reg_mod, "get_integration",
                        lambda slug: _EXPENSES if slug == "expenses_app" else None)
    return tasks_mod


_EXPENSES = SimpleNamespace(
    slug="expenses_app",
    display_name="Example Expenses",
    kind="browser_session",
    start_route="/browser-session/expenses_app",
    token_file="expenses_app_token.json",
    oauth_client_file=None,
)


TASK = {"task_number": 2786, "owner_email": "alex@example.com"}

MARKER = (
    'You\'re right, here it is.\n\n'
    '[CONNECT_CARD: {"slug": "expenses_app", "mode": "connect", '
    '"reason": "read the items needing review"}]\n\n'
    'Tap Connect once a Mac is online.'
)


def _connect_rows(store):
    return [a for a in store.appended if a.get("kind") == "connect"]


def test_connect_marker_becomes_a_card_row(quiet_pipeline):
    store = _Store()
    assert quiet_pipeline._deliver_neo_reply(store, dict(TASK), MARKER) is True

    rows = _connect_rows(store)
    assert len(rows) == 1, "the connect card must reach the store"
    card = json.loads(rows[0]["draft_meta_json"])
    assert card["slug"] == "expenses_app"
    assert card["start_route"], "the card needs a button target"
    # The remembered device rides along so the picker opens on the right box.
    assert card["default_runtime"] == "Owners-MacBook-Air.local"


def test_marker_is_stripped_from_the_prose(quiet_pipeline):
    store = _Store()
    quiet_pipeline._deliver_neo_reply(store, dict(TASK), MARKER)
    bodies = [a.get("body", "") for a in store.appended
              if a.get("kind") in (None, "message")]
    assert bodies, "the prose reply must still be posted"
    assert "CONNECT_CARD" not in "".join(bodies)


def test_enrichment_failure_still_delivers_the_card(quiet_pipeline, monkeypatch):
    """The exact shape: enrichment blows up, card must survive."""
    def _boom(*a, **kw):
        raise NameError("name 'app' is not defined")

    monkeypatch.setattr(quiet_pipeline, "_default_runtime_for", _boom)

    store = _Store()
    quiet_pipeline._deliver_neo_reply(store, dict(TASK), MARKER)

    rows = _connect_rows(store)
    assert len(rows) == 1, "an enrichment error must not discard the card"
    card = json.loads(rows[0]["draft_meta_json"])
    assert card["slug"] == "expenses_app"
    assert card["start_route"], "degraded cards still need a button target"


def test_browser_session_connect_skips_the_setup_wizard(monkeypatch, tmp_path):
    """A first-time browser connection must open the sign-in stream.

    `_configured` calls a browser row unconfigured until its token exists —
    but the token is what Connect CREATES, and these rows have no setup
    recipe. Diverting to the wizard made the very first connection a dead
    end.
    """
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    from neo.web.routes.tasks import _connect_start_route

    assert _connect_start_route(_EXPENSES) == "/browser-session/expenses_app"


def test_oauth_row_still_diverts_to_the_wizard_when_unconfigured(monkeypatch, tmp_path):
    """The behaviour must survive: an OAuth row with a real setup
    recipe and no client on disk still routes to the wizard, not a 500."""
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    from neo.web.routes.tasks import _connect_start_route
    from neo.core import integrations_registry as reg

    integ = reg.get_integration("slack")
    route = _connect_start_route(integ)
    assert "setup-wizard" in route, route
    assert route.startswith("/app/"), route


def test_unknown_slug_falls_back_to_integrations_page(quiet_pipeline):
    store = _Store()
    quiet_pipeline._deliver_neo_reply(
        store, dict(TASK),
        '[CONNECT_CARD: {"provider": "Some Tool", "mode": "connect"}]',
    )
    rows = _connect_rows(store)
    assert len(rows) == 1
    card = json.loads(rows[0]["draft_meta_json"])
    assert card["start_route"] == "/app/integrations"
    assert card["display_name"] == "Some Tool"
