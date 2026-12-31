"""Tests for neo/domain/app_plugins/metabase/client.py — flag-gating, auth headers, result shape.

Metabase is Neo's owned connector to the org's analytics instance, the
source of truth for usage counts. These tests pin the
contract without a live Metabase:

  - flag-gating refuses cleanly when the operator hasn't authorized access
  - an API key rides the ``x-api-key`` header; a session token rides
    ``X-Metabase-Session``
  - run_native_query() posts a native query and normalizes the
    ``/api/dataset`` response to {columns, rows}
  - the REGISTRY row exists as a Productivity api_key integration
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest
from neo.domain.app_plugins.metabase import client as metabase  # noqa: E402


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


def make_cfg(**kw) -> metabase.MetabaseConfig:
    kw.setdefault("base_url", "https://metabase.example.com")
    kw.setdefault("api_key", "mb_test_key")
    return metabase.MetabaseConfig(**kw)


# ---- Flag-gating ------------------------------------------------------------


def test_load_raises_when_flag_missing(tmp_path, monkeypatch):
    # No terminal flag AND the token wasn't card-provisioned (empty manifest)
    # -> unauthorized. Isolate CARD_MANIFEST so the real on-disk manifest
    # can't leak in and spuriously authorize the test.
    monkeypatch.setattr(metabase, "FLAG_FILE", tmp_path / "nope.flag")
    monkeypatch.setattr(metabase, "TOKEN_FILE", tmp_path / "metabase_token.json")
    monkeypatch.setattr(metabase, "CARD_MANIFEST", tmp_path / "nope.card.json")
    with pytest.raises(metabase.MetabaseDisabled, match="not authorized"):
        metabase.MetabaseConfig.load()


def test_load_authorizes_when_card_provisioned_without_flag(tmp_path, monkeypatch):
    # A human-submitted vault card wrote the token and recorded its name in
    # the manifest — that IS the authorization; no terminal flag required.
    tok = tmp_path / "metabase_token.json"
    tok.write_text(json.dumps({"base_url": "https://mb.example.com", "api_key": "k"}))
    manifest = tmp_path / ".card_written.json"
    manifest.write_text(json.dumps(["metabase_token.json"]))
    monkeypatch.setattr(metabase, "FLAG_FILE", tmp_path / "nope.flag")
    monkeypatch.setattr(metabase, "TOKEN_FILE", tok)
    monkeypatch.setattr(metabase, "CARD_MANIFEST", manifest)
    cfg = metabase.MetabaseConfig.load()
    assert cfg.api_key == "k"
    assert cfg.base_url == "https://mb.example.com"


def test_load_raises_when_token_missing(tmp_path, monkeypatch):
    flag = tmp_path / "metabase_enabled.flag"
    flag.write_text("")
    monkeypatch.setattr(metabase, "FLAG_FILE", flag)
    monkeypatch.setattr(metabase, "TOKEN_FILE", tmp_path / "metabase_token.json")
    with pytest.raises(metabase.MetabaseDisabled, match="not provisioned"):
        metabase.MetabaseConfig.load()


def test_load_requires_base_url(tmp_path, monkeypatch):
    flag = tmp_path / "metabase_enabled.flag"
    flag.write_text("")
    tok = tmp_path / "metabase_token.json"
    tok.write_text(json.dumps({"api_key": "mb_x"}))
    monkeypatch.setattr(metabase, "FLAG_FILE", flag)
    monkeypatch.setattr(metabase, "TOKEN_FILE", tok)
    with pytest.raises(metabase.MetabaseDisabled, match="base_url"):
        metabase.MetabaseConfig.load()


# ---- Auth headers -----------------------------------------------------------


def test_api_key_header():
    c = metabase.MetabaseClient(make_cfg())
    assert c._headers()["x-api-key"] == "mb_test_key"
    assert "X-Metabase-Session" not in c._headers()


def test_session_token_header():
    c = metabase.MetabaseClient(make_cfg(api_key=None, session_token="sess123"))
    h = c._headers()
    assert h["X-Metabase-Session"] == "sess123"
    assert "x-api-key" not in h


# ---- Query shaping ----------------------------------------------------------


def test_run_native_query_shapes_result(monkeypatch):
    c = metabase.MetabaseClient(make_cfg())
    captured = {}

    def fake_urlopen(req, timeout=None, context=None):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["body"] = json.loads(req.data.decode())
        return FakeResponse({
            "data": {
                "cols": [{"display_name": "facilities"}],
                "rows": [[42]],
            }
        })

    monkeypatch.setattr(metabase.net_reach, "urlopen", fake_urlopen)
    out = c.run_native_query(7, "select count(*) from facilities")
    assert out == {"columns": ["facilities"], "rows": [[42]]}
    assert captured["url"].endswith("/api/dataset")
    assert captured["method"] == "POST"
    assert captured["body"]["database"] == 7
    assert captured["body"]["native"]["query"].startswith("select count")


def test_list_databases_unwraps_data(monkeypatch):
    c = metabase.MetabaseClient(make_cfg())

    def fake_urlopen(req, timeout=None, context=None):
        return FakeResponse({"data": [{"id": 1, "name": "quillfern_replica"}],
                             "total": 1})

    monkeypatch.setattr(metabase.net_reach, "urlopen", fake_urlopen)
    dbs = c.list_databases()
    assert dbs == [{"id": 1, "name": "quillfern_replica"}]


# ---- Registry ---------------------------------------------------------------


def test_registry_row_exists(monkeypatch, tmp_path):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    from neo.core import integrations_registry as reg
    importlib.reload(reg)
    integ = reg.get_integration("metabase")
    assert integ is not None, "metabase missing from REGISTRY"
    assert integ.kind == "api_key"
    assert integ.category == "Productivity"
    assert integ.token_file == "metabase_token.json"
    assert integ.flag_file == "metabase_enabled.flag"
    importlib.reload(reg)
