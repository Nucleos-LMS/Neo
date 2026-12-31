"""Tests for neo/domain/notion.py — flag-gating + cursor pagination + body shape.

Ticket: clickup-notion-connectors.

The Notion wrapper is the fallback path when the claude.ai Notion
connector isn't reachable from a ``claude --print`` subprocess. These
tests pin the contract the prompt-side teaching depends on:

  - flag-gating refuses cleanly when the operator hasn't authorized access
  - search_pages issues a POST with a query body and walks
    ``start_cursor`` / ``has_more`` until the stream ends
  - the wire body includes the ``object=page`` filter and the
    sort/timestamp Notion's /search endpoint expects
  - 401/403 surfaces a NotionAuthError with the body text included
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from neo.domain import notion  # noqa: E402


# ---- Stubbed transport ------------------------------------------------------


class FakeResponse:
    def __init__(self, payload):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload).encode()
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def make_cfg() -> notion.NotionConfig:
    return notion.NotionConfig(
        access_token="secret_test_token",
        base_url="https://api.notion.com/v1",
        notion_version="2022-06-28",
    )


# ---- Flag-gating ------------------------------------------------------------


def _isolate_token_paths(monkeypatch, tmp_path):
    """Repoint OAUTH_TOKEN_FILE + SHARED_TOKEN_FILE/TOKEN_FILE at tmp paths.

    The wrapper now resolves the token file via _resolve_token_file, which
    prefers OAUTH_TOKEN_FILE when present. Without this helper, any test
    that creates only a legacy token file would still load the real
    <creds dir>/notion_oauth_token.json (which exists in dev environments)
    and silently bypass the test setup.
    """
    monkeypatch.setattr(notion, "OAUTH_TOKEN_FILE", tmp_path / "notion_oauth_token.json")
    monkeypatch.setattr(notion, "SHARED_TOKEN_FILE", tmp_path / "notion_token.json")
    monkeypatch.setattr(notion, "TOKEN_FILE", tmp_path / "notion_token.json")


def test_load_raises_when_flag_file_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(notion, "FLAG_FILE", tmp_path / "nope.flag")
    _isolate_token_paths(monkeypatch, tmp_path)
    with pytest.raises(notion.NotionDisabled, match="flag missing"):
        notion.NotionConfig.load()


def test_load_raises_when_token_file_missing(tmp_path, monkeypatch):
    flag = tmp_path / "notion_enabled.flag"
    flag.touch()
    monkeypatch.setattr(notion, "FLAG_FILE", flag)
    _isolate_token_paths(monkeypatch, tmp_path)
    with pytest.raises(notion.NotionDisabled, match="token.json missing"):
        notion.NotionConfig.load()


def test_load_happy_path_with_legacy_api_key(tmp_path, monkeypatch):
    """Legacy static-PAT shape: ``{"api_key": "secret_..."}`` still loads.

    Pre-OAuth installations stored the token under ``api_key``. The OAuth
    rewrite must keep reading that field so a wrapper upgrade doesn't
    invalidate any token file already on disk.
    """
    flag = tmp_path / "notion_enabled.flag"
    flag.touch()
    token = tmp_path / "notion_token.json"
    token.write_text(json.dumps({"api_key": "secret_abc"}))
    monkeypatch.setattr(notion, "FLAG_FILE", flag)
    _isolate_token_paths(monkeypatch, tmp_path)
    cfg = notion.NotionConfig.load()
    assert cfg.access_token == "secret_abc"
    # api_key property mirrors access_token for any caller still reading it.
    assert cfg.api_key == "secret_abc"
    assert cfg.base_url == "https://api.notion.com/v1"
    assert cfg.notion_version == "2022-06-28"


# ---- Header shape -----------------------------------------------------------


def test_headers_include_bearer_and_notion_version():
    c = notion.NotionClient(make_cfg())
    h = c._headers()
    assert h["Authorization"] == "Bearer secret_test_token"
    assert h["Notion-Version"] == "2022-06-28"
    assert h["Content-Type"] == "application/json"


# ---- 401/403 surfacing ------------------------------------------------------


def test_401_response_raises_notion_auth_error():
    c = notion.NotionClient(make_cfg())

    def raise_401(*_a, **_kw):
        raise urllib.error.HTTPError(
            "https://api.notion.com/v1/search",
            401, "Unauthorized", {}, BytesIO(b'{"object":"error","status":401}'),
        )

    with patch.object(notion.urllib.request, "urlopen", side_effect=raise_401):
        with pytest.raises(notion.NotionAuthError, match="401"):
            c.post("/search", {"query": "x"})


# ---- Pagination + search body shape ----------------------------------------


def test_search_pages_walks_cursor_pagination_and_sends_filter_body():
    """Two-page result: first carries has_more=True+next_cursor, second
    carries has_more=False. Wire body must include the object=page filter,
    sort direction, and start_cursor on the second hop."""
    cfg = make_cfg()
    c = notion.NotionClient(cfg)
    captured_bodies: list[dict] = []
    captured_urls: list[str] = []
    captured_methods: list[str] = []

    pages = [
        {
            "results": [{"id": "P1"}, {"id": "P2"}],
            "has_more": True,
            "next_cursor": "cursor-xyz",
        },
        {
            "results": [{"id": "P3"}],
            "has_more": False,
            "next_cursor": None,
        },
    ]
    call_idx = {"i": 0}

    def fake_urlopen(req, timeout=30):
        captured_urls.append(req.full_url)
        captured_methods.append(req.get_method())
        body = req.data
        if body is not None:
            captured_bodies.append(json.loads(body.decode()))
        i = call_idx["i"]
        call_idx["i"] += 1
        return FakeResponse(pages[i])

    with patch.object(notion.urllib.request, "urlopen", side_effect=fake_urlopen):
        out = notion.search_pages("Member_j", client=c)

    assert [p["id"] for p in out] == ["P1", "P2", "P3"]
    assert captured_methods == ["POST", "POST"]
    assert all(u.endswith("/search") for u in captured_urls)

    assert captured_bodies[0]["query"] == "Member_j"
    assert captured_bodies[0]["filter"] == {"property": "object", "value": "page"}
    assert captured_bodies[0]["sort"] == {
        "direction": "descending",
        "timestamp": "last_edited_time",
    }
    assert captured_bodies[0]["page_size"] == 100
    assert "start_cursor" not in captured_bodies[0]

    # Second hop carries the cursor from page 1.
    assert captured_bodies[1]["start_cursor"] == "cursor-xyz"


def test_search_pages_stops_when_has_more_false_even_with_cursor():
    """Notion sometimes returns next_cursor along with has_more=false on
    the final page. We must NOT issue another request — stop on has_more."""
    cfg = make_cfg()
    c = notion.NotionClient(cfg)

    seen = {"calls": 0}

    def fake_urlopen(req, timeout=30):
        seen["calls"] += 1
        return FakeResponse({
            "results": [{"id": "ONLY"}],
            "has_more": False,
            "next_cursor": "would-be-next",
        })

    with patch.object(notion.urllib.request, "urlopen", side_effect=fake_urlopen):
        out = notion.search_pages("anything", client=c)

    assert [p["id"] for p in out] == ["ONLY"]
    assert seen["calls"] == 1


def test_search_pages_object_type_none_omits_filter():
    """object_type=None searches both pages and databases — no filter
    block sent."""
    cfg = make_cfg()
    c = notion.NotionClient(cfg)
    bodies: list[dict] = []

    def fake_urlopen(req, timeout=30):
        bodies.append(json.loads(req.data.decode()))
        return FakeResponse({"results": [], "has_more": False})

    with patch.object(notion.urllib.request, "urlopen", side_effect=fake_urlopen):
        notion.search_pages("x", object_type=None, client=c)

    assert "filter" not in bodies[0]


def test_search_pages_max_pages_safety_cap():
    cfg = make_cfg()
    c = notion.NotionClient(cfg)

    def fake_urlopen(req, timeout=30):
        return FakeResponse({
            "results": [{"id": "P"}],
            "has_more": True,
            "next_cursor": "next",
        })

    with patch.object(notion.urllib.request, "urlopen", side_effect=fake_urlopen):
        with pytest.raises(RuntimeError, match="exceeded 3 pages"):
            notion.search_pages("x", max_pages=3, client=c)


# ---- get_page / get_block_children -----------------------------------------


def test_get_page_strips_dashes_from_id():
    c = notion.NotionClient(make_cfg())
    captured: list[str] = []

    def fake_urlopen(req, timeout=30):
        captured.append(req.full_url)
        return FakeResponse({"id": "abcd1234"})

    with patch.object(notion.urllib.request, "urlopen", side_effect=fake_urlopen):
        notion.get_page("abcd-1234-5678", client=c)

    assert captured[0].endswith("/pages/abcd12345678")


def test_get_block_children_walks_get_cursor():
    cfg = make_cfg()
    c = notion.NotionClient(cfg)
    call_idx = {"i": 0}
    captured_urls: list[str] = []

    pages = [
        {
            "results": [{"id": "B1"}, {"id": "B2"}],
            "has_more": True,
            "next_cursor": "cur-1",
        },
        {
            "results": [{"id": "B3"}],
            "has_more": False,
            "next_cursor": None,
        },
    ]

    def fake_urlopen(req, timeout=30):
        captured_urls.append(req.full_url)
        i = call_idx["i"]
        call_idx["i"] += 1
        return FakeResponse(pages[i])

    with patch.object(notion.urllib.request, "urlopen", side_effect=fake_urlopen):
        out = notion.get_block_children("abcd1234", client=c)

    assert [b["id"] for b in out] == ["B1", "B2", "B3"]
    # Cursor must appear in the query string on the second call.
    assert "start_cursor=cur-1" in captured_urls[1]
    # Both calls hit the same block-children path.
    assert all("/blocks/abcd1234/children" in u for u in captured_urls)


# ---- OAuth token shape (ticket: notion-oauth-wire-up) -----------------------


def test_load_prefers_access_token_over_legacy_api_key(tmp_path, monkeypatch):
    """When the token file has both fields (mid-migration disk state),
    ``access_token`` wins because that's the OAuth-canonical name."""
    flag = tmp_path / "notion_enabled.flag"
    flag.touch()
    token = tmp_path / "notion_token.json"
    token.write_text(json.dumps({
        "access_token": "secret_oauth",
        "api_key": "secret_legacy",
    }))
    monkeypatch.setattr(notion, "FLAG_FILE", flag)
    _isolate_token_paths(monkeypatch, tmp_path)
    cfg = notion.NotionConfig.load()
    assert cfg.access_token == "secret_oauth"


def test_load_picks_up_oauth_fields(tmp_path, monkeypatch):
    """OAuth-issued tokens carry refresh_token + expires_at + workspace
    metadata. NotionConfig.load() must surface refresh_token and
    expires_at; extras (workspace_*, bot_id, owner) ride along in
    ``cfg.extras`` so downstream code can show "connected to which
    workspace" without re-reading the file."""
    flag = tmp_path / "notion_enabled.flag"
    flag.touch()
    token = tmp_path / "notion_token.json"
    token.write_text(json.dumps({
        "access_token": "secret_oauth",
        "refresh_token": "rt-abc",
        "expires_at": 1_900_000_000,
        "workspace_name": "Exampleco",
        "workspace_id": "ws-1",
        "bot_id": "bot-1",
    }))
    monkeypatch.setattr(notion, "FLAG_FILE", flag)
    _isolate_token_paths(monkeypatch, tmp_path)
    cfg = notion.NotionConfig.load()
    assert cfg.access_token == "secret_oauth"
    assert cfg.refresh_token == "rt-abc"
    assert cfg.expires_at == 1_900_000_000
    assert cfg.extras.get("workspace_name") == "Exampleco"


# ---- Token-path resolution (web app CSP/UX tech-debt cleanup, item 1)


def test_load_prefers_oauth_token_file_when_present(tmp_path, monkeypatch):
    """Both files on disk → wrapper picks notion_oauth_token.json.

    Pin: this is the path neo/web/routes/notion.py writes after a
    successful OAuth callback. The legacy notion_token.json (from the
    never-shipped Internal-Integration-Token path) must not shadow it.
    """
    flag = tmp_path / "notion_enabled.flag"
    flag.touch()
    oauth = tmp_path / "notion_oauth_token.json"
    legacy = tmp_path / "notion_token.json"
    oauth.write_text(json.dumps({"access_token": "from-oauth"}))
    legacy.write_text(json.dumps({"access_token": "from-legacy"}))
    monkeypatch.setattr(notion, "FLAG_FILE", flag)
    monkeypatch.setattr(notion, "OAUTH_TOKEN_FILE", oauth)
    monkeypatch.setattr(notion, "SHARED_TOKEN_FILE", legacy)
    monkeypatch.setattr(notion, "TOKEN_FILE", legacy)

    cfg = notion.NotionConfig.load()
    assert cfg.access_token == "from-oauth"
    assert cfg.token_path == oauth


def test_load_falls_back_to_legacy_token_file_when_oauth_missing(
    tmp_path, monkeypatch,
):
    """Only legacy file on disk → wrapper reads it.

    Covers pre-OAuth deployments still running on a static PAT plus the
    in-migration window before neo/web/routes/notion.py has written the
    OAuth token file for the first time.
    """
    flag = tmp_path / "notion_enabled.flag"
    flag.touch()
    legacy = tmp_path / "notion_token.json"
    legacy.write_text(json.dumps({"access_token": "from-legacy"}))
    monkeypatch.setattr(notion, "FLAG_FILE", flag)
    # OAUTH path points at a non-existent file so resolution falls
    # through to the legacy path.
    monkeypatch.setattr(
        notion, "OAUTH_TOKEN_FILE", tmp_path / "notion_oauth_token.json",
    )
    monkeypatch.setattr(notion, "SHARED_TOKEN_FILE", legacy)
    monkeypatch.setattr(notion, "TOKEN_FILE", legacy)

    cfg = notion.NotionConfig.load()
    assert cfg.access_token == "from-legacy"
    assert cfg.token_path == legacy


def test_load_raises_disabled_when_neither_token_file_present(
    tmp_path, monkeypatch,
):
    """Neither file on disk → NotionDisabled, not FileNotFoundError.

    The error message must point the operator at /auth/notion/start so
    they know how to fix it without grepping source.
    """
    flag = tmp_path / "notion_enabled.flag"
    flag.touch()
    monkeypatch.setattr(notion, "FLAG_FILE", flag)
    _isolate_token_paths(monkeypatch, tmp_path)
    with pytest.raises(notion.NotionDisabled, match="/auth/notion/start"):
        notion.NotionConfig.load()


def test_401_triggers_refresh_and_retry(tmp_path, monkeypatch):
    """On a 401 with refresh_token + client config on disk, the wrapper
    refreshes the access token and retries the original request once.

    This is the OAuth wire-up contract: an expired access token MUST NOT
    surface as a hard failure when a refresh path is available — that
    would brick every triage run between refreshes.
    """
    # Persisted OAuth token + matching client config.
    token_path = tmp_path / "notion_token.json"
    token_path.write_text(json.dumps({
        "access_token": "stale-at",
        "refresh_token": "rt-1",
    }))
    client_cfg = tmp_path / "notion_oauth_client.json"
    client_cfg.write_text(json.dumps({
        "client_id": "cid",
        "client_secret": "csec",
        "token_endpoint": "https://api.notion.com/v1/oauth/token",
    }))
    monkeypatch.setenv("NOTION_OAUTH_CLIENT_PATH", str(client_cfg))

    cfg = notion.NotionConfig(
        access_token="stale-at",
        base_url="https://api.notion.com/v1",
        notion_version="2022-06-28",
        refresh_token="rt-1",
        token_path=token_path,
    )
    c = notion.NotionClient(cfg)
    call_log: list[dict] = []

    def fake_urlopen(req, timeout=30):
        url = req.full_url
        if "oauth/token" in url:
            # Refresh: respond with a new access token.
            call_log.append({"kind": "refresh", "url": url})
            return FakeResponse({
                "access_token": "fresh-at",
                "refresh_token": "rt-2",
                "token_type": "bearer",
            })
        # API call: 401 with the stale token, 200 with the fresh one.
        auth = req.headers.get("Authorization", "")
        call_log.append({"kind": "api", "auth": auth})
        if auth == "Bearer stale-at":
            raise urllib.error.HTTPError(
                url, 401, "Unauthorized", {},
                BytesIO(b'{"object":"error","status":401}'),
            )
        return FakeResponse({"results": [{"id": "P1"}], "has_more": False})

    with patch.object(notion.urllib.request, "urlopen", side_effect=fake_urlopen):
        out = notion.search_pages("Member_j", client=c)

    assert [p["id"] for p in out] == ["P1"]
    kinds = [e["kind"] for e in call_log]
    assert kinds.count("refresh") == 1, (
        f"expected exactly one refresh between two API hits, got {call_log}"
    )
    # The retry must carry the new bearer.
    api_auths = [e["auth"] for e in call_log if e["kind"] == "api"]
    assert "Bearer fresh-at" in api_auths
    # And the rotated token must be persisted back to disk.
    persisted = json.loads(token_path.read_text())
    assert persisted["access_token"] == "fresh-at"
    assert persisted["refresh_token"] == "rt-2"


def test_401_without_refresh_token_surfaces_notion_auth_error(tmp_path):
    """No refresh_token on disk → 401 must surface as NotionAuthError
    pointing the operator at /auth/notion/start, NOT as a bare HTTPError.
    """
    cfg = notion.NotionConfig(
        access_token="stale-at",
        base_url="https://api.notion.com/v1",
        notion_version="2022-06-28",
        refresh_token=None,
    )
    c = notion.NotionClient(cfg)

    def raise_401(*_a, **_kw):
        raise urllib.error.HTTPError(
            "https://api.notion.com/v1/search",
            401, "Unauthorized", {},
            BytesIO(b'{"object":"error","status":401,"message":"expired"}'),
        )

    with patch.object(notion.urllib.request, "urlopen", side_effect=raise_401):
        with pytest.raises(notion.NotionAuthError, match="/auth/notion/start"):
            notion.search_pages("x", client=c)


def test_preemptive_refresh_near_expiry(tmp_path, monkeypatch):
    """When expires_at falls within the skew window, the wrapper must
    refresh BEFORE the API call so it doesn't race a 401."""
    import time as _time

    token_path = tmp_path / "notion_token.json"
    token_path.write_text(json.dumps({
        "access_token": "old-at",
        "refresh_token": "rt-1",
        "expires_at": int(_time.time()) + 5,  # well inside the 30s skew
    }))
    client_cfg = tmp_path / "notion_oauth_client.json"
    client_cfg.write_text(json.dumps({
        "client_id": "cid",
        "client_secret": "csec",
    }))
    monkeypatch.setenv("NOTION_OAUTH_CLIENT_PATH", str(client_cfg))

    cfg = notion.NotionConfig(
        access_token="old-at",
        base_url="https://api.notion.com/v1",
        notion_version="2022-06-28",
        refresh_token="rt-1",
        expires_at=int(_time.time()) + 5,
        token_path=token_path,
    )
    c = notion.NotionClient(cfg)
    bearers_used: list[str] = []
    refreshed = {"yes": False}

    def fake_urlopen(req, timeout=30):
        if "oauth/token" in req.full_url:
            refreshed["yes"] = True
            return FakeResponse({
                "access_token": "fresh-at",
                "refresh_token": "rt-2",
                "expires_in": 3600,
            })
        bearers_used.append(req.headers.get("Authorization", ""))
        return FakeResponse({"results": [], "has_more": False})

    with patch.object(notion.urllib.request, "urlopen", side_effect=fake_urlopen):
        notion.search_pages("x", client=c)

    assert refreshed["yes"], "preemptive refresh did not fire"
    # The (single) API call must use the new bearer — no 401 round-trip.
    assert bearers_used == ["Bearer fresh-at"]


def test_refresh_silently_skips_when_no_client_config(tmp_path, monkeypatch):
    """When the wrapper has a refresh_token but the OAuth client config
    isn't on disk, refresh_token() returns False rather than crashing —
    so a 401 surfaces as NotionAuthError (reconnect required) instead of
    a misleading FileNotFoundError."""
    monkeypatch.setenv(
        "NOTION_OAUTH_CLIENT_PATH", str(tmp_path / "does-not-exist.json"),
    )
    cfg = notion.NotionConfig(
        access_token="x",
        base_url="https://api.notion.com/v1",
        notion_version="2022-06-28",
        refresh_token="rt-1",
    )
    assert notion.refresh_token(cfg) is False


def test_two_renewals_at_once_make_one_call_and_share_its_result(tmp_path, monkeypatch):
    """Notion gives a new refresh token each time and ends the used one, so a
    second call with the old one could end the connection."""
    import threading
    import time
    tok = tmp_path / "notion_token.json"
    tok.write_text(json.dumps({"access_token": "AT0", "refresh_token": "RT0",
                               "workspace_name": "Exampleco"}))
    tok.chmod(0o640)
    client_cfg = tmp_path / "notion_oauth_client.json"
    client_cfg.write_text(json.dumps({"client_id": "cid", "client_secret": "csec"}))
    monkeypatch.setenv("NOTION_OAUTH_CLIENT_PATH", str(client_cfg))
    posts = []

    def fake_urlopen(req, timeout=20):
        posts.append(json.loads(req.data)["refresh_token"])
        time.sleep(0.2)
        return FakeResponse({"access_token": f"AT{len(posts)}",
                             "refresh_token": f"RT{len(posts)}"})

    monkeypatch.setattr(notion.urllib.request, "urlopen", fake_urlopen)
    cfgs = [notion.NotionConfig(access_token="AT0", base_url="https://api.notion.com/v1",
                                notion_version="2022-06-28", refresh_token="RT0",
                                token_path=tok) for _ in range(4)]
    ok = []
    threads = [threading.Thread(target=lambda c=c: ok.append(notion.refresh_token(c)))
               for c in cfgs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert ok == [True] * 4 and posts == ["RT0"]
    assert {(c.access_token, c.refresh_token) for c in cfgs} == {("AT1", "RT1")}
    got = json.loads(tok.read_text())
    assert got["refresh_token"] == "RT1" and got["workspace_name"] == "Exampleco"
    assert tok.stat().st_mode & 0o777 == 0o640


def test_a_renewal_that_is_not_saved_is_not_a_success(tmp_path, monkeypatch):
    from neo.domain import app_auth
    tok = tmp_path / "notion_token.json"
    tok.write_text(json.dumps({"access_token": "AT0", "refresh_token": "RT0"}))
    client_cfg = tmp_path / "notion_oauth_client.json"
    client_cfg.write_text(json.dumps({"client_id": "cid", "client_secret": "csec"}))
    monkeypatch.setenv("NOTION_OAUTH_CLIENT_PATH", str(client_cfg))
    monkeypatch.setattr(notion.urllib.request, "urlopen", lambda req, timeout=20:
                        FakeResponse({"access_token": "AT1", "refresh_token": "RT1"}))

    def full(*a, **k):
        raise OSError("no space left")
    monkeypatch.setattr(app_auth.os, "replace", full)
    cfg = notion.NotionConfig(access_token="AT0", base_url="https://api.notion.com/v1",
                              notion_version="2022-06-28", refresh_token="RT0", token_path=tok)
    assert notion.refresh_token(cfg) is False
    assert cfg.access_token == "AT0"
