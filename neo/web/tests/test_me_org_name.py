"""/api/me names this org for the workspace switcher.

The account menu lists every Neo workspace the device knows and labels the
one it runs in with ``org.org_name``: the configured org_config value the
sign-in page already shows. Unset or unreadable is "", never a 500.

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

from neo.core import org_config  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402

ALEX = "alex@example.com"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "me-org-name.db"))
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


def test_me_reports_org_name(client, monkeypatch):
    real = org_config.get
    monkeypatch.setattr(org_config, "get",
                        lambda k, *a, **kw: "  Example Org " if k == "org_name" else real(k, *a, **kw))
    r = client()
    assert r.status_code == 200, r.text
    assert r.json()["org"]["org_name"] == "Example Org"


def test_unset_or_broken_org_name_is_empty_never_500(client, monkeypatch):
    real = org_config.get
    monkeypatch.setattr(org_config, "get",
                        lambda k, *a, **kw: None if k == "org_name" else real(k, *a, **kw))
    assert client().json()["org"]["org_name"] == ""

    def boom(k, *a, **kw):
        if k == "org_name":
            raise RuntimeError("config store down")
        return real(k, *a, **kw)
    monkeypatch.setattr(org_config, "get", boom)
    r = client()
    assert r.status_code == 200, r.text
    assert r.json()["org"]["org_name"] == ""
