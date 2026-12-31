"""Register-time DNS probe for runtime apps.

POST /api/org/apps used to accept
``login_url=https://portal.vendor.example/`` -- a host with no DNS record --
and the first anyone heard of it was a browser session dying on
``net::ERR_NAME_NOT_RESOLVED``. Create and edit now refuse a URL whose host
definitely does not resolve, with a 400 that names the field and host.

No network: ``org_apps.resolve_host`` is the seam and every test patches it.
Paths are relative to this file (the promotion gate runs a detached worktree).
"""
from __future__ import annotations

import importlib
import sqlite3
import sys
import time
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from starlette.testclient import TestClient  # noqa: E402

OWNER = "blair@example.com"
SPEC = {
    "slug": "vendor_test",
    "display_name": "Vendor Test",
    "kind": "browser_session",
    "identity_mode": "personal",
    "category": "Other",
    "login_url": "https://portal.vendor.example/",
}


def _seed_user(org_apps, email, role="member"):
    conn = sqlite3.connect(org_apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)")
    conn.execute("INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
                 " VALUES (?, ?, ?, 0, ?)", (uuid.uuid4().hex, email, role, int(time.time())))
    conn.commit()
    conn.close()


@pytest.fixture()
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "dns.db"))
    monkeypatch.setenv("NEO_APP_DNS_PROBE", "1")
    from neo.domain import org_apps
    importlib.reload(org_apps)
    import neo.web.routes.org as org_routes
    monkeypatch.setattr(org_routes, "_org_apps_mod", lambda: org_apps)
    monkeypatch.setattr(org_routes, "_user_from_session", lambda req: {"email": OWNER})
    _seed_user(org_apps, OWNER)
    lookups: list[str] = []
    answers: dict[str, object] = {}

    def fake_resolve(host):
        lookups.append(host)
        return answers.get(host, True)

    monkeypatch.setattr(org_apps, "resolve_host", fake_resolve)
    from neo.web.app import create_app
    return type("Api", (), {"client": TestClient(create_app()), "apps": org_apps,
                            "lookups": lookups, "answers": answers})


def test_create_refuses_a_login_url_that_does_not_resolve(api):
    api.answers["portal.vendor.example"] = False
    r = api.client.post("/api/org/apps", json=dict(SPEC))
    assert r.status_code == 400, r.text
    body = r.json()
    assert body["error"] == "unresolvable_host"
    assert "login_url" in body["detail"][0] and "portal.vendor.example" in body["detail"][0]
    assert api.apps.get_spec("vendor_test") is None, "nothing may be saved"


def test_create_accepts_a_resolving_host(api):
    r = api.client.post("/api/org/apps", json=dict(SPEC))
    assert r.status_code == 200, r.text
    assert api.lookups == ["portal.vendor.example"]


def test_inconclusive_lookup_fails_open(api):
    api.answers["portal.vendor.example"] = None  # resolver timed out
    r = api.client.post("/api/org/apps", json=dict(SPEC))
    assert r.status_code == 200, r.text


def test_edit_refuses_an_unresolvable_new_login_url(api):
    assert api.client.post("/api/org/apps", json=dict(SPEC)).status_code == 200
    api.answers["typo.vendor.example"] = False
    r = api.client.patch("/api/org/apps/vendor_test",
                         json={"login_url": "https://typo.vendor.example/"})
    assert r.status_code == 400, r.text
    assert "does not resolve" in r.json()["error"]
    assert api.apps.get_spec("vendor_test")["login_url"] == SPEC["login_url"]


def test_one_lookup_per_host_and_off_switch(api, monkeypatch):
    spec = dict(SPEC, warm_url="https://portal.vendor.example/home")
    assert api.apps.unresolvable_urls(spec) == []
    assert api.lookups == ["portal.vendor.example"]
    monkeypatch.setenv("NEO_APP_DNS_PROBE", "0")
    api.answers["portal.vendor.example"] = False
    assert api.apps.unresolvable_urls(spec) == []


def test_resolve_host_maps_nxdomain_to_false_and_errors_to_none(monkeypatch):
    import socket

    from neo.domain import org_apps as oa

    def nx(*a, **k):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", nx)
    assert oa.resolve_host("nope.example") is False

    def again(*a, **k):
        raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure")

    monkeypatch.setattr(socket, "getaddrinfo", again)
    assert oa.resolve_host("flaky.example") is None
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [("x",)])
    assert oa.resolve_host("ok.example") is True
