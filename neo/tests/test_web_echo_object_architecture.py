"""Acceptance tests for the Echo object architecture ticket.

Neo OWNS tasks/files/skills; integrations are PLUMBING. These tests pin
the seven acceptance criteria from the ticket:

  - test_tasks_unified_includes_clickup_when_filter_includes
  - test_tasks_unified_excludes_clickup_when_filter_excludes
  - test_files_view_lists_drive_and_sharepoint
  - test_skills_view_lists_known_mcp_tools
  - test_skills_toggle_persists_and_gates_bot_prompt
  - test_clickup_redirect_301
  - test_home_summary_counts_match_underlying_views

Hermetic: every per-source backend (ClickUp, ms_graph, calendar, readai)
is stubbed via the aggregator's dependency-injection seam so the test
gate doesn't need real credentials.
"""
from __future__ import annotations

import importlib
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures — match the shape of the other web route tests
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
def web_env(monkeypatch, tmp_path):
    db_path = tmp_path / "web-test.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db_path))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    # The primary user (shared Drive/SharePoint fan-out) is configuration now.
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    return db_path


@pytest.fixture
def web_app(web_env):
    # Reload the full route stack so each test gets a fresh module identity
    # (matches the pattern in test_vulcan_integrations_route).
    import neo.web.app as web_app_mod
    import neo.web.neo_aggregator as aggregator_mod
    import neo.web.routes.files as files_mod
    import neo.web.routes.home as home_mod
    import neo.web.routes.skills as skills_mod
    import neo.web.routes.tasks as tasks_mod

    importlib.reload(aggregator_mod)
    importlib.reload(tasks_mod)
    importlib.reload(files_mod)
    importlib.reload(skills_mod)
    importlib.reload(home_mod)
    importlib.reload(web_app_mod)
    return web_app_mod.create_app()


@pytest.fixture
def client(web_app):
    return TestClient(web_app, base_url="https://testserver")


def _login(client, app, email: str = "alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _seed_echo_task(store, *, number: int, summary: str, status: str = "pending"):
    """Inject a row into the tasks table so list_recent_tasks returns it.

    Uses sqlite directly because the normal write path (get_or_create_task)
    auto-mints a number; tests prefer deterministic numbers so assertions
    on `echo-N` ids are stable.
    """
    now = int(time.time())
    with store._conn() as c:
        c.execute(
            """
            INSERT INTO tasks
              (task_number, thread_ts, session_uuid, conversation_id,
               local_task_id, user_message, summary, status,
               started_at, last_active_at, task_kind)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (number, f"thread-{number}", f"sess-{number}", None, None,
             f"raw {summary}", summary, status, now, now, "dm_claude"),
        )


# ---------------------------------------------------------------------------
# /clickup redirect (acceptance #1 + #7 — also covered by the older
# test_vulcan_clickup_route.py; this duplicate pins the criterion under
# THIS ticket's name so a future revert that drops the older test still
# fails CI here.)
# ---------------------------------------------------------------------------


def test_clickup_redirect_301(client):
    r = client.get("/clickup", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"] == "/tasks?source=clickup"


# ---------------------------------------------------------------------------
# /tasks unified view
# ---------------------------------------------------------------------------


def test_tasks_unified_includes_clickup_when_filter_includes(
    client, web_app, monkeypatch,
):
    """Acceptance #2 + #7 — ClickUp rows appear in /tasks when the
    source chip is 'all' or 'clickup'."""
    import neo.web.neo_aggregator as agg

    _login(client, web_app)
    # Seed one Neo native task so the unified view has something to
    # cross-render alongside the ClickUp stub.
    _seed_echo_task(web_app.state.store, number=4242, summary="prep Sample Event")

    fake_clickup_rows = [
        {
            "id": "ckup-A1",
            "name": "Sample dashboard access",
            "status": {"status": "open"},
            "assignees": [{"username": "Drew"}],
            "url": "https://app.clickup.com/t/A1",
            "date_updated": str(int(time.time() * 1000)),
        },
    ]

    def fake_list_tasks(**kw):
        return list(fake_clickup_rows)

    # Stub each per-source backend so the test stays hermetic.
    monkeypatch.setattr(agg, "_calendar_events_next_7_days", lambda: [])
    monkeypatch.setattr(agg, "_meeting_storage", lambda store: [])
    agg.CLICKUP_CACHE.clear()
    monkeypatch.setattr(agg, "_fetch_clickup_rows", lambda **kw: fake_list_tasks())

    r = client.get("/tasks?source=all", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    payload = r.json()
    sources = {t["source"] for t in payload["tasks"]}
    assert "echo" in sources
    assert "clickup" in sources, (
        f"ClickUp rows must surface when source=all; got {payload}"
    )
    # And the ClickUp row carries its url + name.
    clickup_rows = [t for t in payload["tasks"] if t["source"] == "clickup"]
    assert clickup_rows[0]["title"] == "Sample dashboard access"
    assert clickup_rows[0]["url"] == "https://app.clickup.com/t/A1"


def test_tasks_unified_excludes_clickup_when_filter_excludes(
    client, web_app, monkeypatch,
):
    """Acceptance #2 — picking a non-ClickUp chip drops ClickUp rows."""
    import neo.web.neo_aggregator as agg

    _login(client, web_app)
    _seed_echo_task(web_app.state.store, number=909, summary="echo-only task")

    # If the fetcher gets called for an excluded source, fail loud — the
    # filter should short-circuit BEFORE we touch ClickUp's API.
    def fail(**kw):
        raise AssertionError("ClickUp fetcher invoked despite source=echo filter")

    monkeypatch.setattr(agg, "_calendar_events_next_7_days", lambda: [])
    monkeypatch.setattr(agg, "_meeting_storage", lambda store: [])
    monkeypatch.setattr(agg, "_fetch_clickup_rows", fail)

    r = client.get("/tasks?source=echo", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    payload = r.json()
    sources = {t["source"] for t in payload["tasks"]}
    assert sources == {"echo"}, (
        f"source=echo must yield only echo rows; got {sources}"
    )


# ---------------------------------------------------------------------------
# /files
# ---------------------------------------------------------------------------


def test_files_view_lists_drive_and_sharepoint(client, web_app, monkeypatch):
    """Acceptance #3 + #7 — /files combines Drive + SharePoint rows."""
    import neo.web.neo_aggregator as agg

    _login(client, web_app)

    def fake_drive(*, limit=25):
        return [
            {
                "name": "Sample Event pitch.pdf",
                "webViewLink": "https://drive.google.com/file/d/abc",
                "modifiedTime": "2026-06-10T15:00:00Z",
            },
        ]

    class FakeGraph:
        def list_sites(self):
            return [{"id": "site-1", "displayName": "ExampleDrive"}]

        def get_drive_root(self, site_id):
            return {"id": "drive-1", "webUrl": "https://sharepoint.example/drive"}

        def list_folder(self, drive_id, item_id="root"):
            return [
                {
                    "name": "Acme proposal response.docx",
                    "webUrl": "https://sharepoint.example/acme",
                    "lastModifiedDateTime": "2026-06-11T18:00:00Z",
                },
            ]

        def _graph_call(self, *a, **k):
            return {"value": []}

    monkeypatch.setattr(agg, "_drive_recent_files", fake_drive)
    monkeypatch.setattr(agg, "_ms_graph_client", lambda: FakeGraph())

    r = client.get("/files", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    payload = r.json()
    sources = {f["source"] for f in payload["files"]}
    assert "drive" in sources
    assert "sharepoint" in sources
    names = {f["name"] for f in payload["files"]}
    assert "Sample Event pitch.pdf" in names
    assert "Acme proposal response.docx" in names


# ---------------------------------------------------------------------------
# /skills
# ---------------------------------------------------------------------------


def test_skills_view_lists_known_mcp_tools(client, web_app):
    """Acceptance #4 + #7 — /skills enumerates the canonical MCP/wrapper/intent set."""
    _login(client, web_app)
    r = client.get("/skills", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    skills = r.json()["skills"]
    names = {s["name"] for s in skills}
    # Spot-check one from each bucket — full list is in the catalogue.
    assert "mcp.gmail" in names
    assert "wrapper.clickup" in names
    assert "intent.draft_email" in names
    # Every row carries the four mandatory columns.
    for s in skills:
        assert "scope" in s
        assert "enabled" in s
        assert "owner" in s
        assert "last_used" in s


def test_skills_toggle_persists_and_gates_bot_prompt(
    client, web_app,
):
    """Acceptance #4 + #7 — toggling 'intent.draft_email' off:
    1. flips ``Store.list_disabled_skills`` for alex@example.com, AND
    2. causes ``shared_prompts.build_slack_prompt`` to emit a SKILLS_DISABLED
       block telling the spawned Claude not to use the draft-email tool.

    This is THE acceptance: the toggle is real because the spawned bot's
    prompt actually omits the skill, not just because the row exists.
    """
    _login(client, web_app)

    # LEGACY UI RETIRED: the toggle goes through the JSON API
    # the React app uses — same store write, no form/CSRF round-trip.
    r = client.post(
        "/api/skills/intent.draft_email/toggle",
        json={"disabled": True},
    )
    assert r.status_code == 200, r.text          # JSON API, not a form redirect
    assert r.json()["disabled"] is True

    # Persistence — Store.list_disabled_skills sees the toggle.
    store = web_app.state.store
    disabled = store.list_disabled_skills("alex@example.com")
    assert "intent.draft_email" in disabled, (
        f"toggle did not persist; got {disabled}"
    )

    # Prompt gate — build_slack_prompt with the disabled set must mention
    # the draft-email intent in the SKILLS_DISABLED hard-block.
    from neo.core import shared_prompts

    prompt = shared_prompts.build_slack_prompt(disabled_skills=disabled)
    assert "SKILLS DISABLED BY USER" in prompt, (
        "build_slack_prompt did not emit the SKILLS_DISABLED block"
    )
    assert "draft-email intent" in prompt, (
        "disabled draft-email intent missing from prompt block; "
        "spawned bot would still reach for the tool"
    )

    # And toggling it BACK on removes the row + drops the block.
    r2 = client.post(
        "/api/skills/intent.draft_email/toggle",
        json={"disabled": False},
    )
    assert r2.status_code == 200, r2.text
    assert "intent.draft_email" not in store.list_disabled_skills("alex@example.com")
    prompt2 = shared_prompts.build_slack_prompt(disabled_skills=store.list_disabled_skills("alex@example.com"))
    assert "SKILLS DISABLED BY USER" not in prompt2


def test_skills_toggle_rejects_unknown_skill(client, web_app):
    """Sanity: a typo'd POST cannot smuggle an arbitrary name into state.db."""
    _login(client, web_app)
    r2 = client.post(
        "/api/skills/nope.notreal/toggle",
        json={"disabled": True},
    )
    assert r2.status_code == 404


# ---------------------------------------------------------------------------
# /
# ---------------------------------------------------------------------------


def test_home_summary_counts_match_underlying_views(
    client, web_app, monkeypatch,
):
    """Acceptance #5 + #7 — Home's counts derive from the same aggregator
    as /tasks, so a row visible in /tasks (status=pending) increments
    ``tasks_in_flight`` exactly once."""
    import neo.web.neo_aggregator as agg

    _login(client, web_app)
    store = web_app.state.store
    _seed_echo_task(store, number=1, summary="prep Acme renewal", status="pending")
    _seed_echo_task(store, number=2, summary="send draft to Skyler", status="pending")
    _seed_echo_task(store, number=3, summary="done", status="completed")

    # drafts_pending counts REAL unsent draft cards, not tasks whose summary
    # happens to contain the word "draft" — so seed an actual one.
    store.append_vulcan_message(
        task_number=2, author="echo", source="vulcan", kind="draft",
        draft_id="d-skyler", draft_meta_json='{"to": "skyler@x.com"}',
        now=int(time.time()),
    )

    monkeypatch.setattr(agg, "_calendar_events_next_7_days", lambda: [])
    monkeypatch.setattr(agg, "_meeting_storage", lambda s: [])
    agg.CLICKUP_CACHE.clear()
    monkeypatch.setattr(agg, "_fetch_clickup_rows", lambda **kw: [])

    r = client.get("/", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    payload = r.json()
    # Two pending = two in-flight.
    assert payload["tasks_in_flight"] == 2
    # One unsent draft card → drafts_pending == 1.
    assert payload["drafts_pending"] == 1
    # Recent feed is the freshest 5.
    assert len(payload["recent"]) >= 2

    # Cross-check: /tasks?source=echo returns the same three echo rows.
    r2 = client.get(
        "/tasks?source=echo", headers={"accept": "application/json"},
    )
    assert r2.status_code == 200
    echo_pending = [
        t for t in r2.json()["tasks"]
        if t["source"] == "echo" and t["status"] == "pending"
    ]
    assert len(echo_pending) == payload["tasks_in_flight"], (
        "tasks_in_flight on Home must match the number of pending echo rows "
        "/tasks would surface"
    )


# ---------------------------------------------------------------------------
# Migration shape — /clickup → /tasks?source=clickup is the only redirect
# (acceptance #6).
# ---------------------------------------------------------------------------


def test_tasks_unchanged_url_still_works(client, web_app, monkeypatch):
    """Acceptance #6 — bare /tasks (no query) keeps rendering the unified
    view; the migration must not require existing bookmarks to add a chip."""
    import neo.web.neo_aggregator as agg

    _login(client, web_app)
    monkeypatch.setattr(agg, "_calendar_events_next_7_days", lambda: [])
    monkeypatch.setattr(agg, "_meeting_storage", lambda s: [])
    agg.CLICKUP_CACHE.clear()
    monkeypatch.setattr(agg, "_fetch_clickup_rows", lambda **kw: [])

    # Bare /tasks keeps working for bookmarks — it now lands in the app.
    assert client.get("/tasks", follow_redirects=False).headers["location"] == "/app/tasks"
    r = client.get("/tasks", headers={"accept": "application/json"})
    assert r.status_code == 200
    assert "tasks" in r.json()


def test_integrations_route_still_lives_at_integrations(client, web_app):
    """Acceptance #6 — /integrations stays at its current URL (the
    post-ux-redesign design). The Neo Object IA does NOT move this."""
    _login(client, web_app)
    r = client.get("/integrations", follow_redirects=False)
    # 200 (rendered) or 303 (flash redirect, also fine). Either confirms
    # the route is still mounted at the same URL.
    assert r.status_code in (200, 303), r.text


# ---------------------------------------------------------------------------
# ClickUp 5-min cache
# ---------------------------------------------------------------------------


def test_clickup_cache_honored_for_repeated_lookups(monkeypatch):
    """The ticket Constraint: DO NOT cache ClickUp data longer than 5
    minutes. We verify both halves: a back-to-back call HITS the cache
    (the underlying fetcher fires once), and an entry past the TTL
    misses (the fetcher fires twice for the same chip-row)."""
    import neo.web.neo_aggregator as agg

    cache = agg._ClickUpCache()
    calls = {"n": 0}

    def fetcher(**kw):
        calls["n"] += 1
        return [{"id": "1", "name": "x", "status": {"status": "open"},
                 "assignees": [], "url": "u", "date_updated": "1"}]

    agg._fetch_clickup_rows(cache=cache, fetcher=fetcher)
    agg._fetch_clickup_rows(cache=cache, fetcher=fetcher)
    assert calls["n"] == 1, "in-cache repeat must not re-call ClickUp"

    # Age the entry past TTL manually.
    for key in list(cache.entries):
        ts, rows = cache.entries[key]
        cache.entries[key] = (ts - agg.CLICKUP_CACHE_TTL_SECS - 1, rows)

    agg._fetch_clickup_rows(cache=cache, fetcher=fetcher)
    assert calls["n"] == 2, "expired entry must re-call ClickUp"
