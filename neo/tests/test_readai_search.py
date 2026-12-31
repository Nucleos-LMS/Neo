"""Tests for the Read.AI cross-call search wrapper (readai-search-wrapper).

Read.AI exposes no semantic search API, so neo/domain/app_plugins/readai/client.py builds it
locally: paginate list_meetings over MCP, mirror each meeting's content into
the readai_meetings cache, and search that. These tests pin the token
plumbing (refresh on 401 / near-expiry, atomic persist), the cache-backed
search/since queries, the sync's resume + per-meeting-error behavior, and the
additive migration.

All HTTP is mocked — no network, no real Read.AI token required.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

# tools/ is not a package: the sync tests import tools/readai_sync.py by name.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

from neo.domain.app_plugins.readai.client import ReadAIClient  # noqa: E402
from neo.core.storage import Store  # noqa: E402

MCP_URL = "https://api.read.ai/mcp"
TOKEN_ENDPOINT = "https://authn.read.ai/oauth2/token"


# ---- fixtures / helpers -------------------------------------------------


def _write_token(path: Path, *, expires_at: int, access="at-old", refresh="rt-old"):
    path.write_text(json.dumps({
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": expires_at,
        "scope": "openid",
        "token_type": "bearer",
        "client_id": "client-abc",
    }))


def _write_client_cfg(path: Path):
    path.write_text(json.dumps({
        "client_id": "client-abc",
        "client_secret": "secret-xyz",
        "token_endpoint": TOKEN_ENDPOINT,
    }))


def _sse(result_inner: dict) -> str:
    """Build a text/event-stream body wrapping a tools/call result whose
    payload is the JSON-encoded `result_inner` (matching Read.AI's shape)."""
    env = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": json.dumps(result_inner)}]},
    }
    return f"event: message\ndata: {json.dumps(env)}\n\n"


def _refresh_body(access="at-new", refresh="rt-new", expires_in=600) -> str:
    return json.dumps({
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": expires_in,
        "scope": "openid",
        "token_type": "bearer",
    })


def _make_client(tmp_path: Path, *, expires_at: int) -> ReadAIClient:
    token_path = tmp_path / "readai_token.json"
    cfg_path = tmp_path / "readai_oauth_client.json"
    _write_token(token_path, expires_at=expires_at)
    _write_client_cfg(cfg_path)
    store = Store(tmp_path / "state.db")
    client = ReadAIClient(
        token_path=token_path, client_config_path=cfg_path, store=store,
    )
    # Don't shell out to setfacl in unit tests.
    client._preserve_perms = lambda path: None  # type: ignore[assignment]
    return client


def _insert_meeting(store: Store, mid: str, *, title="", summary="",
                    transcript="", end_time_ms=0, owner_email="alex@example.com"):
    store.upsert_readai_meeting(
        id=mid, title=title, start_time_ms=end_time_ms - 1000,
        end_time_ms=end_time_ms, owner_email=owner_email,
        participants_json="[]", summary=summary, action_items_json="[]",
        transcript=transcript, report_url=f"https://read.ai/{mid}",
        fetched_at=0, indexed_at=0,
    )


# ---- (a) refresh on 401 -------------------------------------------------


def test_token_refresh_on_401(tmp_path):
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    state = {"refreshed": False}
    calls = []

    def fake_http_post(url, *, data=None, json_body=None, headers=None):
        calls.append(url)
        if url == TOKEN_ENDPOINT:
            state["refreshed"] = True
            return 200, _refresh_body()
        # MCP: 401 until a refresh has happened, then succeed.
        if not state["refreshed"]:
            return 401, json.dumps({"error": "invalid_token"})
        return 200, _sse({"data": [{"id": "M1", "title": "Hi"}], "has_more": False})

    client._http_post = fake_http_post  # type: ignore[assignment]
    result = client.list_meetings()

    assert result["meetings"] == [{"id": "M1", "title": "Hi"}]
    assert TOKEN_ENDPOINT in calls, "a 401 must trigger a refresh"
    assert calls.count(MCP_URL) == 2, "MCP call must be retried once after refresh"
    # rotated token persisted
    persisted = json.loads((tmp_path / "readai_token.json").read_text())
    assert persisted["access_token"] == "at-new"
    assert persisted["refresh_token"] == "rt-new"


# ---- (b) preemptive refresh near expiry ---------------------------------


def test_token_refresh_on_near_expiry(tmp_path):
    # expires within the 30s skew window → refresh BEFORE the MCP call.
    client = _make_client(tmp_path, expires_at=int(time.time()) + 10)
    calls = []
    bearer_used = {}

    def fake_http_post(url, *, data=None, json_body=None, headers=None):
        calls.append(url)
        if url == TOKEN_ENDPOINT:
            return 200, _refresh_body(access="at-fresh")
        bearer_used["auth"] = headers.get("Authorization")
        return 200, _sse({"data": [], "has_more": False})

    client._http_post = fake_http_post  # type: ignore[assignment]
    client.list_meetings()

    assert calls[0] == TOKEN_ENDPOINT, "near-expiry token must refresh first"
    assert calls.count(TOKEN_ENDPOINT) == 1
    assert bearer_used["auth"] == "Bearer at-fresh", (
        "MCP must use the freshly-refreshed access token"
    )


# ---- (c) atomic token persist -------------------------------------------


def test_atomic_token_persist(tmp_path):
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    token_path = tmp_path / "readai_token.json"
    # Wide payload widens any corruption window if writes weren't atomic.
    big = "x" * 50_000
    errors = []
    stop = threading.Event()

    def writer(n):
        for _ in range(40):
            client._save_token({
                "access_token": f"at-{n}", "refresh_token": f"rt-{n}",
                "expires_at": 1, "pad": big,
            })

    def reader():
        while not stop.is_set():
            try:
                json.loads(token_path.read_text())
            except (json.JSONDecodeError, OSError) as e:
                errors.append(repr(e))

    rt = threading.Thread(target=reader)
    rt.start()
    writers = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for w in writers:
        w.start()
    for w in writers:
        w.join()
    stop.set()
    rt.join()

    assert not errors, f"concurrent reads saw a corrupt/partial file: {errors[:3]}"
    final = json.loads(token_path.read_text())
    assert final["access_token"].startswith("at-")
    # no temp files leaked
    leftovers = list(tmp_path.glob(".readai_token.*.tmp"))
    assert not leftovers, f"atomic write leaked temp files: {leftovers}"


# ---- (d) search substring ranking ---------------------------------------


def test_search_substring_ranking(tmp_path):
    store = Store(tmp_path / "state.db")
    _insert_meeting(store, "M_low", summary="we touched on budget once", end_time_ms=3)
    _insert_meeting(store, "M_high",
                    summary="budget budget budget — all about budget",
                    end_time_ms=2)
    _insert_meeting(store, "M_mid", summary="budget and more budget", end_time_ms=1)
    _insert_meeting(store, "M_none", summary="totally unrelated agenda", end_time_ms=4)

    client = ReadAIClient(
        token_path=tmp_path / "tok.json",
        client_config_path=tmp_path / "cfg.json",
        store=store,
    )
    results = client.search_meetings("budget")

    ids = [r["id"] for r in results]
    assert ids == ["M_high", "M_mid", "M_low"], (
        "results must be ordered by occurrence count, and non-matches dropped"
    )
    assert all(r["score"] > 0 for r in results)
    assert results[0]["excerpt"], "top match must carry a non-empty excerpt"


def test_search_matches_across_tokens(tmp_path):
    """Multi-word query matches a meeting containing the words separately
    (the integration scenario: 'Exampleco standup' → 'Exampleco - Daily Standup')."""
    store = Store(tmp_path / "state.db")
    _insert_meeting(store, "M1", title="Exampleco - Daily Standup",
                    summary="standup notes", end_time_ms=1)
    client = ReadAIClient(
        token_path=tmp_path / "t", client_config_path=tmp_path / "c", store=store,
    )
    results = client.search_meetings("Exampleco standup", limit=3)
    assert results and results[0]["id"] == "M1"
    assert results[0]["excerpt"]


# ---- (e) meetings_since filter ------------------------------------------


def test_meetings_since_filters(tmp_path):
    store = Store(tmp_path / "state.db")
    _insert_meeting(store, "old1", end_time_ms=100)
    _insert_meeting(store, "old2", end_time_ms=199)
    _insert_meeting(store, "new1", end_time_ms=200)
    _insert_meeting(store, "new2", end_time_ms=500)

    client = ReadAIClient(
        token_path=tmp_path / "t", client_config_path=tmp_path / "c", store=store,
    )
    got = client.meetings_since(200)
    ids = [m["id"] for m in got]
    assert ids == ["new2", "new1"], "only meetings ended at/after ts, freshest first"
    assert "old1" not in ids and "old2" not in ids


# ---- (f) sync stops on a known id ---------------------------------------


def _full_meeting(mid: str) -> dict:
    return {
        "id": mid, "title": f"Meeting {mid}",
        "start_time_ms": 1, "end_time_ms": 2,
        "owner": {"email": "alex@example.com"},
        "participants": [], "summary": f"summary {mid}",
        "action_items": [], "transcript": {"turns": []},
        "report_url": f"https://read.ai/{mid}",
    }


def test_sync_resume_on_known_id(tmp_path):
    import readai_sync

    store = Store(tmp_path / "state.db")
    _insert_meeting(store, "known", end_time_ms=10)
    client = ReadAIClient(
        token_path=tmp_path / "t", client_config_path=tmp_path / "c", store=store,
    )

    list_calls = []

    def fake_list(limit=10, cursor=None):
        list_calls.append(cursor)
        return {
            "meetings": [{"id": "new1"}, {"id": "known"}, {"id": "new2"}],
            "has_more": True, "next_cursor": "new2",
        }

    fetched_ids = []

    def fake_get(mid):
        fetched_ids.append(mid)
        return _full_meeting(mid)

    client.list_meetings = fake_list  # type: ignore[assignment]
    client.get_meeting = fake_get  # type: ignore[assignment]

    counts = readai_sync.sync(client, max_pages=5)

    assert fetched_ids == ["new1"], "must stop at the first already-cached id"
    assert len(list_calls) == 1, "must not page past the known meeting"
    assert counts["new"] == 1 and counts["skipped"] == 1
    assert not store.has_readai_meeting("new2"), "meetings past known id untouched"


# ---- (g) per-meeting error doesn't kill the run -------------------------


def test_sync_per_meeting_error_continues(tmp_path):
    import readai_sync

    store = Store(tmp_path / "state.db")
    client = ReadAIClient(
        token_path=tmp_path / "t", client_config_path=tmp_path / "c", store=store,
    )

    def fake_list(limit=10, cursor=None):
        return {
            "meetings": [{"id": "a"}, {"id": "b"}, {"id": "c"}],
            "has_more": False, "next_cursor": None,
        }

    def fake_get(mid):
        if mid == "b":
            raise RuntimeError("HTTP 500 on get_meeting")
        return _full_meeting(mid)

    client.list_meetings = fake_list  # type: ignore[assignment]
    client.get_meeting = fake_get  # type: ignore[assignment]

    counts = readai_sync.sync(client, max_pages=1)

    assert counts["new"] == 2 and counts["errors"] == 1
    assert store.has_readai_meeting("a") and store.has_readai_meeting("c")
    assert not store.has_readai_meeting("b")


# ---- (h) additive migration ---------------------------------------------


def test_migration_additive(tmp_path):
    db_path = tmp_path / "state.db"
    # Simulate a pre-readai state.db: a legacy table with a row, no
    # readai_meetings table.
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE legacy (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute("INSERT INTO legacy VALUES ('hello', 'world')")
    conn.commit()
    conn.close()

    # Opening with the current Store must add readai_meetings without error
    # and leave the legacy data intact.
    store = Store(db_path)

    check = sqlite3.connect(db_path)
    tables = {
        r[0] for r in check.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "readai_meetings" in tables, "migration must add the readai_meetings table"
    assert check.execute("SELECT v FROM legacy WHERE k='hello'").fetchone()[0] == "world"
    check.close()

    # And the new table is usable.
    _insert_meeting(store, "M1", summary="post-migration insert", end_time_ms=1)
    assert store.has_readai_meeting("M1")


# ---- (i) the OAuth client itself going stale ----------------------------
#
# Read.AI retired the dev.read.ai console and moved to OAuth 2.1 + dynamic
# client registration. The client hand-registered there
# stopped being honoured, and because the TOKEN endpoint kept
# minting tokens happily, the failure looked like an expiry — so "press
# Reauthorize" was the advice for weeks while no meeting was ever captured.
#
# The DCR protocol itself now lives in neo/core/oauth_dcr.py and is tested
# there (test_oauth_dcr.py). What is Read.AI's own — its endpoints, and
# telling a dead client apart from a dead token — is pinned here.

from neo.domain.app_plugins.readai import client as rs  # noqa: E402

# Reach the platform module THROUGH the wrapper, not by a second bare import:
# `neo.core.oauth_dcr` and a sys.path-injected bare `oauth_dcr` are two distinct
# module objects, so patching one would leave the code under test on the
# other. This is the instance readai_search actually calls.
oauth_dcr = rs.oauth_dcr


def test_second_401_reports_stale_client_not_expiry(tmp_path):
    """A token minted seconds ago, refused again -> the CLIENT is dead.

    The old code raised a generic 'HTTP 401', indistinguishable from an
    expired token, which is exactly why the remedy everyone reached for
    (log in again) could never work."""
    client = _make_client(tmp_path, expires_at=int(time.time()) + 9999)
    calls = []

    def fake_http_post(url, *, data=None, json_body=None, headers=None):
        calls.append(url)
        if url == TOKEN_ENDPOINT:
            return 200, _refresh_body()
        # The resource server refuses every token, fresh or not.
        return 401, json.dumps({"error": "invalid_token"})

    client._http_post = fake_http_post  # type: ignore[assignment]
    with pytest.raises(rs.ReadAIClientStale) as e:
        client.list_meetings()

    assert "re-register" in str(e.value).lower() or "recognized" in str(e.value).lower()
    assert TOKEN_ENDPOINT in calls, "must still attempt the refresh first"
    assert calls.count(MCP_URL) == 2, "one retry after refresh, then give up"
    # It stays a credential error, so existing `except ReadAICredentialError`
    # handlers keep working.
    assert isinstance(e.value, rs.ReadAICredentialError)


def test_provider_defaults_are_readai_and_live_on_the_wrapper():
    """The provider's URLs are Read.AI DATA and belong next to Read.AI's
    wrapper; the protocol that walks them is app-agnostic."""
    d = rs.PROVIDER_DEFAULTS
    assert isinstance(d, oauth_dcr.Defaults)
    assert d.token_endpoint == rs.DEFAULT_TOKEN_ENDPOINT
    assert "read.ai" in d.registration_endpoint
    assert "read.ai" in rs.RESOURCE_METADATA_URL


def test_discover_endpoints_falls_back_to_the_provider_defaults():
    def boom(url, timeout=20):
        raise OSError("dns")

    eps = rs.discover_endpoints(http_get=boom)

    assert eps == rs.PROVIDER_DEFAULTS.as_endpoints()


def test_register_client_delegates_and_reshapes_the_error():
    """A DcrError from the platform layer surfaces as a Read.AI credential
    error, so every existing `except ReadAICredentialError` still catches it."""
    with pytest.raises(rs.ReadAIClientRegistrationError) as e:
        rs.register_client(
            "https://app.example/auth/readai/callback",
            endpoints=rs.PROVIDER_DEFAULTS.as_endpoints(),
            http_post=lambda url, body: (400, '{"error":"bad_metadata"}'))
    assert isinstance(e.value, rs.ReadAICredentialError)


def test_register_client_mints_via_the_platform_module():
    posted = {}

    def fake_post(url, body):
        posted.update(url=url, body=body)
        return 201, json.dumps({"client_id": "dcr-1", "client_secret": "s"})

    cfg = rs.register_client(
        "https://app.example/auth/readai/callback",
        endpoints=rs.PROVIDER_DEFAULTS.as_endpoints(), http_post=fake_post)

    assert posted["url"] == rs.PROVIDER_DEFAULTS.registration_endpoint
    assert cfg["registered_via"] == "dcr"


def test_write_client_config_keeps_the_service_read_acl(tmp_path, monkeypatch):
    """Two writers touch this file (this module and the OAuth route). They
    must name the SAME service user, or one silently un-grants the other —
    the shape of the outage, where the file existed, the
    integration reported itself connected, and nothing could read it."""
    seen = {}
    monkeypatch.setattr(oauth_dcr, "preserve_perms",
                        lambda p, u=None: seen.update(path=p, user=u))
    target = tmp_path / "readai_oauth_client.json"

    rs.write_client_config({"client_id": "c", "registered_via": "dcr"}, target)

    assert json.loads(target.read_text())["client_id"] == "c"
    assert seen["user"] == rs.ACL_READ_USER
    # no .tmp droppings left behind
    assert [p.name for p in tmp_path.iterdir()] == ["readai_oauth_client.json"]


def test_service_user_matches_the_oauth_route_default():
    """The route grants the configured service user (``paths.service_user()``
    unless SERVICE_USER overrides it). This module used to hardcode a legacy
    service user that does not exist on the box, so its setfacl was a silent
    no-op on every token rotation."""
    from neo.core.config import setting
    from neo.core.paths import service_user
    assert rs.ACL_READ_USER == (setting("SERVICE_USER", "") or service_user())


def test_needs_registration_delegates(tmp_path):
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"client_id": "console-abc"}))
    assert rs.needs_registration(legacy) is True

    fresh = tmp_path / "dcr.json"
    fresh.write_text(json.dumps({"client_id": "c", "registered_via": "dcr"}))
    assert rs.needs_registration(fresh) is False
