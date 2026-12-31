"""/api/me tells the SPA this instance's own hosts.

A message link to the instance's public base URL or one of its legacy
hostnames is a link to THIS app; the SPA navigates it in-app instead of
opening the remote browser pane. The hosts are configured values (neo.core.
public_urls), never literals; unconfigured is "" / [] so the SPA trusts its
current origin only.

Paths are relative to this file: the promotion gate runs the suite in a
detached worktree.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.core import public_urls  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402

ALEX = "alex@example.com"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "me-own-hosts.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ALEX)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    base = getattr(a.state.store, "_base", None) or a.state.store
    base.add_invited_user(ALEX, role="super_admin")
    tn, _ = base.get_or_create_task(thread_ts="web-m", session_uuid="u1", conversation_id=None,
                                    local_task_id="web-m", user_message="hi", now=1000,
                                    task_kind="dm_claude", owner_email=ALEX)
    c = TestClient(a, base_url="http://127.0.0.1:8443", client=("127.0.0.1", 51000))
    hdr = {"accept": "application/json", tp.HEADER: tp.mint(tn, ALEX)}
    return lambda: c.get("/api/me", headers=hdr)


def test_me_reports_public_base_url_and_legacy_hosts(client, monkeypatch):
    monkeypatch.setattr(public_urls, "base_url", lambda: "https://new.example.org")
    monkeypatch.setattr(public_urls, "legacy_hosts", lambda: ["old.example.org"])
    r = client()
    assert r.status_code == 200, r.text
    org = r.json()["org"]
    assert org["public_base_url"] == "https://new.example.org"
    assert org["legacy_hosts"] == ["old.example.org"]


def test_unconfigured_is_empty_and_a_broken_reader_never_500s(client, monkeypatch):
    monkeypatch.setattr(public_urls, "base_url", lambda: "")
    monkeypatch.setattr(public_urls, "legacy_hosts", lambda: [])
    org = client().json()["org"]
    assert org["public_base_url"] == "" and org["legacy_hosts"] == []

    def boom():
        raise RuntimeError("config store down")
    monkeypatch.setattr(public_urls, "legacy_hosts", boom)
    r = client()
    assert r.status_code == 200, r.text
    assert r.json()["org"]["legacy_hosts"] == [] and r.json()["org"]["public_base_url"] == ""
