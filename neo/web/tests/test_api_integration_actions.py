"""The JSON integration action endpoints (refresh/disconnect) are mounted and
auth-gated — the React surface's salvaged connect/refresh/disconnect actions."""
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")
from starlette.testclient import TestClient
from neo.web.app import create_app


def _client():
    return TestClient(create_app())


def test_action_routes_are_mounted():
    app = create_app()
    from .route_paths import mounted_paths

    paths = mounted_paths(app)
    assert "/api/integrations/{slug}/refresh" in paths
    assert "/api/integrations/{slug}/disconnect" in paths
    assert "/api/integrations/{slug}/status" in paths


def test_actions_require_auth():
    c = _client()
    assert c.post("/api/integrations/ms_graph/refresh").status_code == 401
    assert c.post("/api/integrations/ms_graph/disconnect").status_code == 401
    assert c.get("/api/integrations/ms_graph/status").status_code == 401


def test_status_payload_carries_action_menu(monkeypatch):
    """The ConnectCard action menu (reauth/refresh/disconnect) is driven by the
    per-integration ``actions`` the status endpoint now returns alongside
    {connected, status} — so a connected integration can still be reauthorized."""
    import neo.web.routes.api as api

    monkeypatch.setattr(api, "_user_from_session", lambda req: {"email": "alex@example.com"})

    class _Integ:
        pass

    def _fake_status_for(integ, user):
        return {
            "display_name": "Slack",
            "kind": "oauth",
            "status": "connected",
            "identity": "alex@example.com",
            "actions": ["connect", "pause", "enable", "disconnect"],
            "has_refresh_token": False,
            "start_route": "/auth/slack/start",
            "last_refresh_error": None,
        }

    from neo.core import integrations_registry as reg  # type: ignore
    monkeypatch.setattr(reg, "get_integration", lambda slug, viewer=None: _Integ())
    monkeypatch.setattr(reg, "status_for", _fake_status_for)

    c = _client()
    r = c.get("/api/integrations/slack/status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["connected"] is True
    assert "connect" in body["actions"] and "disconnect" in body["actions"]
    assert body["identity"] == "alex@example.com"
    assert body["start_route"] == "/auth/slack/start"
