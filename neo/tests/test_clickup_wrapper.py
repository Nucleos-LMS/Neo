"""Tests for neo/domain/clickup.py — flag-gating, pagination, filter passthrough.

Ticket: the ClickUp + Notion connectors.

The claude.ai ClickUp connector frequently isn't reachable from
``claude --print`` subprocesses (the bug ticket has the full repro). This
wrapper is the fallback path so Neo can still answer "what ClickUp
tasks does Member_j own?" with real data. These tests pin the contract that
prompt-side teaching depends on:

  - flag-gating refuses cleanly when the operator hasn't authorized access
  - paginate() walks ClickUp's ``page=0,1,2,...`` numbering and stops on
    either an empty page or ``last_page=true``
  - list_tasks() encodes ``assignees[]`` repetitively, normalizes date
    filters to epoch-ms, and passes through ``include_closed`` / statuses
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest


from neo.domain import clickup  # noqa: E402


# ---- Stubbed transport ------------------------------------------------------


class FakeResponse:
    """urllib.request.urlopen() returns an object with .read() + context manager."""

    def __init__(self, payload: dict | bytes):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload).encode()
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def make_cfg() -> clickup.ClickUpConfig:
    return clickup.ClickUpConfig(
        api_key="pk_test_token", base_url="https://api.clickup.com/api/v2",
        team_id="9999",
    )


# ---- Flag-gating ------------------------------------------------------------


def test_load_raises_when_flag_file_missing(tmp_path, monkeypatch):
    """Without the operator's enable flag, every entry point refuses."""
    monkeypatch.setattr(clickup, "FLAG_FILE", tmp_path / "nope.flag")
    monkeypatch.setattr(clickup, "TOKEN_FILE", tmp_path / "clickup_token.json")
    with pytest.raises(clickup.ClickUpDisabled, match="flag missing"):
        clickup.ClickUpConfig.load()


def test_load_raises_when_token_file_missing(tmp_path, monkeypatch):
    flag = tmp_path / "clickup_enabled.flag"
    flag.touch()
    monkeypatch.setattr(clickup, "FLAG_FILE", flag)
    monkeypatch.setattr(clickup, "TOKEN_FILE", tmp_path / "clickup_token.json")
    with pytest.raises(clickup.ClickUpDisabled, match="token.json missing"):
        clickup.ClickUpConfig.load()


def test_load_raises_when_token_field_empty(tmp_path, monkeypatch):
    flag = tmp_path / "clickup_enabled.flag"
    flag.touch()
    token = tmp_path / "clickup_token.json"
    token.write_text(json.dumps({"team_id": "1"}))
    monkeypatch.setattr(clickup, "FLAG_FILE", flag)
    monkeypatch.setattr(clickup, "TOKEN_FILE", token)
    with pytest.raises(clickup.ClickUpDisabled, match="no api_key"):
        clickup.ClickUpConfig.load()


def test_load_happy_path_with_team_id(tmp_path, monkeypatch):
    flag = tmp_path / "clickup_enabled.flag"
    flag.touch()
    token = tmp_path / "clickup_token.json"
    token.write_text(json.dumps({"api_key": "pk_abc", "team_id": 1234}))
    monkeypatch.setattr(clickup, "FLAG_FILE", flag)
    monkeypatch.setattr(clickup, "TOKEN_FILE", token)
    cfg = clickup.ClickUpConfig.load()
    assert cfg.api_key == "pk_abc"
    # Coerced to str so URL path interpolation doesn't blow up later.
    assert cfg.team_id == "1234"
    assert cfg.base_url == "https://api.clickup.com/api/v2"


# ---- Header shape -----------------------------------------------------------


def test_pat_token_omits_bearer_prefix():
    c = clickup.ClickUpClient(make_cfg())
    h = c._headers()
    assert h["Authorization"] == "pk_test_token"


def test_oauth_token_gets_bearer_prefix():
    cfg = clickup.ClickUpConfig(
        api_key="60_oauthlike", base_url="https://api.clickup.com/api/v2",
        team_id="9999",
    )
    c = clickup.ClickUpClient(cfg)
    assert c._headers()["Authorization"] == "Bearer 60_oauthlike"


# ---- 401/403 surfacing ------------------------------------------------------


def test_401_response_raises_clickup_auth_error():
    c = clickup.ClickUpClient(make_cfg())

    def raise_401(*_a, **_kw):
        raise urllib.error.HTTPError(
            "https://api.clickup.com/api/v2/team",
            401, "Unauthorized", {}, BytesIO(b'{"err":"bad token"}'),
        )

    with patch.object(clickup.urllib.request, "urlopen", side_effect=raise_401):
        with pytest.raises(clickup.ClickUpAuthError, match="401"):
            c.get("/team")


# ---- Pagination contract ----------------------------------------------------


def test_paginate_walks_pages_until_last_page_true():
    """ClickUp marks end-of-stream with ``last_page=true``. paginate
    must stop after consuming that page (not request the next one)."""
    cfg = make_cfg()
    c = clickup.ClickUpClient(cfg)
    seen_urls: list[str] = []

    def fake_urlopen(req, timeout=30):
        seen_urls.append(req.full_url)
        if "page=0" in req.full_url:
            return FakeResponse({"tasks": [{"id": "T1"}, {"id": "T2"}]})
        if "page=1" in req.full_url:
            return FakeResponse({"tasks": [{"id": "T3"}], "last_page": True})
        raise AssertionError(
            f"paginate should have stopped before fetching: {req.full_url}"
        )

    with patch.object(clickup.urllib.request, "urlopen", side_effect=fake_urlopen):
        out = list(c.paginate("/team/9999/task"))

    assert [t["id"] for t in out] == ["T1", "T2", "T3"]
    assert len(seen_urls) == 2


def test_paginate_stops_on_empty_page():
    """No ``last_page`` flag — terminate on the first empty array."""
    cfg = make_cfg()
    c = clickup.ClickUpClient(cfg)

    def fake_urlopen(req, timeout=30):
        if "page=0" in req.full_url:
            return FakeResponse({"tasks": [{"id": "T1"}]})
        if "page=1" in req.full_url:
            return FakeResponse({"tasks": []})
        raise AssertionError("should have stopped on empty page")

    with patch.object(clickup.urllib.request, "urlopen", side_effect=fake_urlopen):
        out = list(c.paginate("/team/9999/task"))

    assert [t["id"] for t in out] == ["T1"]


def test_paginate_max_pages_safety_cap():
    """Don't silently truncate; raise so the caller knows to bump."""
    cfg = make_cfg()
    c = clickup.ClickUpClient(cfg)
    with patch.object(
        clickup.urllib.request,
        "urlopen",
        return_value=FakeResponse({"tasks": [{"id": "T"}]}),
    ):
        with pytest.raises(RuntimeError, match="exceeded 3 pages"):
            list(c.paginate("/team/9999/task", max_pages=3))


# ---- list_tasks filter passthrough -----------------------------------------


def test_list_tasks_encodes_assignees_repeatedly_and_passes_filters():
    """assignees=[1,2,3] must appear as repeated `assignees=` params, and
    updated_after must be coerced to ms-since-epoch. include_closed=False
    must round-trip as `include_closed=false`."""
    cfg = make_cfg()
    c = clickup.ClickUpClient(cfg)
    captured: list[str] = []

    def fake_urlopen(req, timeout=30):
        captured.append(req.full_url)
        return FakeResponse({"tasks": [], "last_page": True})

    with patch.object(clickup.urllib.request, "urlopen", side_effect=fake_urlopen):
        clickup.list_tasks(
            assignees=[42, 99],
            statuses=["open", "in progress"],
            updated_after="2026-05-13",
            include_closed=False,
            client=c,
        )

    assert captured, "no HTTP request issued"
    url = captured[0]
    parsed = urllib.parse.urlparse(url)
    # urlparse + parse_qsl gives us the multi-value semantics for repeated keys.
    params = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    keys = [k for k, _ in params]
    by_key: dict[str, list[str]] = {}
    for k, v in params:
        by_key.setdefault(k, []).append(v)

    assert by_key["assignees"] == ["42", "99"]
    assert sorted(by_key["statuses"]) == ["in progress", "open"]
    assert by_key["include_closed"] == ["false"]
    assert by_key["archived"] == ["false"]
    # 2026-05-13 00:00:00 UTC = 1778630400000
    assert by_key["date_updated_gt"] == ["1778630400000"]
    # ClickUp's page param starts at 0 and must be present for paginate().
    assert by_key["page"] == ["0"]
    # Path interpolates the team_id from the config.
    assert parsed.path.endswith("/team/9999/task")
    # No keyword starting with `Bearer ` ever leaked into the query string.
    assert "Bearer" not in url
    assert keys.count("assignees") == 2  # double-check repeated encoding


def test_list_tasks_resolves_team_id_when_absent_from_token():
    """team_id is optional in the token; resolve from /team on first use."""
    cfg = clickup.ClickUpConfig(
        api_key="pk_x",
        base_url="https://api.clickup.com/api/v2",
        team_id=None,
    )
    c = clickup.ClickUpClient(cfg)
    seen: list[str] = []

    def fake_urlopen(req, timeout=30):
        seen.append(req.full_url)
        if req.full_url.endswith("/team"):
            return FakeResponse({
                "teams": [{"id": "55", "name": "Exampleco", "members": []}],
            })
        return FakeResponse({"tasks": [], "last_page": True})

    with patch.object(clickup.urllib.request, "urlopen", side_effect=fake_urlopen):
        clickup.list_tasks(client=c)

    assert cfg.team_id == "55"
    # The /team/55/task call must be made (not /team/None/task).
    assert any("/team/55/task" in u for u in seen)


def test_get_task_uses_task_path():
    c = clickup.ClickUpClient(make_cfg())
    captured: list[str] = []

    def fake_urlopen(req, timeout=30):
        captured.append(req.full_url)
        return FakeResponse({"id": "abc", "name": "test task"})

    with patch.object(clickup.urllib.request, "urlopen", side_effect=fake_urlopen):
        out = clickup.get_task("abc", client=c, include_subtasks=True)

    assert out["id"] == "abc"
    assert captured[0].startswith("https://api.clickup.com/api/v2/task/abc")
    assert "include_subtasks=true" in captured[0]


# ---- find_member ------------------------------------------------------------


def test_find_member_case_insensitive_substring():
    """Resolve "Member_j" → the int user id needed for assignees=[id]."""
    cfg = make_cfg()
    c = clickup.ClickUpClient(cfg)

    def fake_urlopen(req, timeout=30):
        return FakeResponse({
            "teams": [{
                "id": "9999",
                "name": "Exampleco",
                "members": [
                    {"user": {
                        "id": 7, "username": "member_j.kumar",
                        "first_name": "Member_j", "last_name": "K",
                        "email": "member_j@example.com",
                    }},
                    {"user": {
                        "id": 8, "username": "alex",
                        "first_name": "Alex", "last_name": "Example",
                        "email": "alex@example.com",
                    }},
                ],
            }],
        })

    with patch.object(clickup.urllib.request, "urlopen", side_effect=fake_urlopen):
        out = clickup.find_member("MEMBER_J", client=c)

    assert len(out) == 1
    assert out[0]["id"] == 7
    assert out[0]["first_name"] == "Member_j"


# ---- search (client-side substring) ----------------------------------------


def test_search_filters_by_substring_on_name_and_description():
    cfg = make_cfg()
    c = clickup.ClickUpClient(cfg)

    def fake_urlopen(req, timeout=30):
        return FakeResponse({
            "tasks": [
                {"id": "A", "name": "Ping Member_j about handoff",
                 "description": ""},
                {"id": "B", "name": "Weekly sync", "description": "nothing"},
                {"id": "C", "name": "review", "text_content": "talk to Member_j"},
            ],
            "last_page": True,
        })

    with patch.object(clickup.urllib.request, "urlopen", side_effect=fake_urlopen):
        out = clickup.search("Member_j", client=c)

    assert sorted(t["id"] for t in out) == ["A", "C"]


# ---- Date coercion ---------------------------------------------------------


def test_epoch_ms_handles_supported_inputs():
    from datetime import datetime, timezone

    assert clickup._epoch_ms(None) is None
    assert clickup._epoch_ms("2026-05-13") == 1778630400000
    assert clickup._epoch_ms(
        datetime(2026, 5, 13, 0, 0, 0, tzinfo=timezone.utc)
    ) == 1778630400000
    # ISO with Z
    assert clickup._epoch_ms("2026-05-13T00:00:00Z") == 1778630400000
    # Already ms
    assert clickup._epoch_ms(1778630400000) == 1778630400000
    # Seconds upscaled (the same value as 1778630400000 ms, just expressed in seconds)
    secs = 1778630400
    assert clickup._epoch_ms(secs) == 1778630400000
