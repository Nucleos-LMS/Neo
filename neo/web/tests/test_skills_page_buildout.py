"""Tests for the Skills page buildout (feat/skills-page-buildout).

PR #96 shipped a thin /skills surface (toggle only). This buildout enriches
each skill card with, per Neo Functional Spec §10:
  (b) per-skill preferences  (read-only for MVP),
  (c) the Connection(s) the skill depends on,
  (d) last-used activity humanized from the ``skills_usage`` table.

These tests pin that the route reads REAL ``skills_usage`` rows (never a
fabricated timestamp), surfaces the static connection map, and that the
existing toggle keeps working.

Hermetic: a temp state.db + a fake OAuth handshake; no real credentials.
"""
from __future__ import annotations

import importlib
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures — mirror test_vulcan_echo_object_architecture
# ---------------------------------------------------------------------------


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def vulcan_env(monkeypatch, tmp_path):
    db_path = tmp_path / "web-skills-test.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db_path))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    return db_path


@pytest.fixture
def vulcan_app(vulcan_env):
    import neo.web.app as vulcan_app_mod
    import neo.web.neo_aggregator as aggregator_mod
    import neo.web.routes.skills as skills_mod

    importlib.reload(aggregator_mod)
    importlib.reload(skills_mod)
    importlib.reload(vulcan_app_mod)
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(vulcan_app):
    return TestClient(vulcan_app, base_url="https://testserver")


def _login(client, app, email: str = "alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _csrf(client) -> str:
    r = client.get("/skills")
    assert r.status_code == 200
    needle = 'name="csrf_token" value="'
    idx = r.text.find(needle)
    assert idx != -1, "no CSRF token rendered on /skills"
    start = idx + len(needle)
    return r.text[start:r.text.find('"', start)]


# ---------------------------------------------------------------------------
# (c) Connections
# ---------------------------------------------------------------------------


def test_each_skill_carries_connection_list(client, vulcan_app):
    _login(client, vulcan_app)
    r = client.get("/skills", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    skills = {s["name"]: s for s in r.json()["skills"]}

    # Every row has a connections key (possibly empty), never missing.
    for s in skills.values():
        assert "connections" in s
        assert isinstance(s["connections"], list)

    # Spot-check the spec example: draft_reply/draft_email depends on the
    # Gmail + Superhuman Connections.
    assert skills["intent.draft_email"]["connections"] == ["Gmail", "Superhuman"]
    assert skills["mcp.clickup"]["connections"] == ["ClickUp"]



# LEGACY UI RETIRED: the server-rendered /skills page is gone —
# the React app is the only human surface. These tests now pin the DATA
# CONTRACT the app renders from (GET /skills with Accept: application/json,
# which carries the same enrichment the page used to print: connections,
# preferences, humanized last-used, source grouping) plus the JSON toggle.
def _skills(client):
    r = client.get("/skills", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    return r.json()["skills"]


def _by_name(client, name):
    return next(s for s in _skills(client) if s["name"] == name)

def test_connection_names_render_on_page(client, vulcan_app):
    _login(client, vulcan_app)
    row = _by_name(client, "intent.draft_email")
    assert "Superhuman" in row["connections"]
    assert "Gmail" in row["connections"]


# ---------------------------------------------------------------------------
# (d) Last-used — read from skills_usage, never fabricated
# ---------------------------------------------------------------------------


def test_last_used_reads_skills_usage_not_random(client, vulcan_app):
    _login(client, vulcan_app)
    store = vulcan_app.state.store

    # No usage recorded yet → every skill reports "never".
    r0 = client.get("/skills", headers={"accept": "application/json"})
    for s in r0.json()["skills"]:
        assert s["last_used_at"] is None
        assert s["last_used_ago"] is None

    # Stamp a real usage row 5 minutes ago.
    five_min_ago = int(time.time()) - 5 * 60
    store.record_skill_use("mcp.gmail", source="mcp", now=five_min_ago)

    r1 = client.get("/skills", headers={"accept": "application/json"})
    rows = {s["name"]: s for s in r1.json()["skills"]}
    assert rows["mcp.gmail"]["last_used_at"] == five_min_ago
    assert rows["mcp.gmail"]["last_used_ago"] == "5m ago"
    # An un-stamped skill is still "never" — no fabricated data leaks in.
    assert rows["mcp.slack"]["last_used_ago"] is None


def test_humanize_ago_buckets():
    from neo.web.routes.skills import _humanize_ago

    now = 1_000_000_000
    assert _humanize_ago(None, now=now) is None
    assert _humanize_ago(now - 10, now=now) == "just now"
    assert _humanize_ago(now - 5 * 60, now=now) == "5m ago"
    assert _humanize_ago(now - 3 * 3600, now=now) == "3h ago"
    assert _humanize_ago(now - 2 * 86400, now=now) == "2d ago"
    assert _humanize_ago(now - 3 * 7 * 86400, now=now) == "3w ago"
    # A clock-skew future timestamp clamps to "just now", never negative.
    assert _humanize_ago(now + 500, now=now) == "just now"


def test_last_used_renders_on_page(client, vulcan_app):
    _login(client, vulcan_app)
    store = vulcan_app.state.store
    store.record_skill_use(
        "intent.draft_email", source="intent",
        now=int(time.time()) - 2 * 3600,
    )
    rows = _skills(client)
    used = next(r for r in rows if r["name"] == "intent.draft_email")
    assert used["last_used_ago"] == "2h ago"
    # other skills are still never-used
    assert any(r["last_used_ago"] is None for r in rows)


# ---------------------------------------------------------------------------
# (b) Preferences — present, read-only
# ---------------------------------------------------------------------------


def test_preferences_present_and_marked_readonly(client, vulcan_app):
    _login(client, vulcan_app)
    r = client.get("/skills", headers={"accept": "application/json"})
    rows = {s["name"]: s for s in r.json()["skills"]}
    prefs = rows["intent.draft_email"]["preferences"]
    assert prefs, "draft_email should expose a default-draft-tool preference"
    assert prefs[0]["key"] == "Default draft tool"
    assert prefs[0]["value"] == "Gmail"

    assert prefs[0]["note"]  # the one-liner that explains the default
    # Read-only for now: there is deliberately no override endpoint, so the
    # app can render these without offering a control that silently no-ops.
    assert client.post(
        "/api/skills/intent.draft_email/preferences",
        json={"key": "Default draft tool", "value": "Superhuman"},
    ).status_code in (404, 405)


# ---------------------------------------------------------------------------
# Layout — grouped cards
# ---------------------------------------------------------------------------


def test_cards_grouped_by_source(client, vulcan_app):
    _login(client, vulcan_app)
    sources = {r["source"] for r in _skills(client)}
    assert {"mcp", "wrapper", "intent"} <= sources


# ---------------------------------------------------------------------------
# Regression — the original toggle still works end to end
# ---------------------------------------------------------------------------


def test_toggle_still_persists(client, vulcan_app):
    _login(client, vulcan_app)
    r = client.post("/api/skills/mcp.slack/toggle", json={"disabled": True})
    assert r.status_code == 200, r.text
    store = vulcan_app.state.store
    assert "mcp.slack" in store.list_disabled_skills("alex@example.com")

    # And the row now reports the off state to the app.
    assert _by_name(client, "mcp.slack")["enabled"] is False


def test_toggle_rejects_unknown_skill(client, vulcan_app):
    _login(client, vulcan_app)
    r = client.post(
        "/api/skills/bogus.skill/toggle",
        json={"disabled": True},
        follow_redirects=False,
    )
    assert r.status_code == 404
