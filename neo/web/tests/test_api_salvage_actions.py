"""The salvaged JSON /api actions (skill toggle, integration key/pause/enable,
unified files) are mounted and auth-gated — same posture as the existing
refresh/disconnect twins."""
import os, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")
from starlette.testclient import TestClient
from neo.web.app import create_app


def _client():
    return TestClient(create_app())


def test_salvage_routes_are_mounted():
    app = create_app()
    from .route_paths import mounted_paths

    paths = mounted_paths(app)
    assert "/api/skills/{name}/toggle" in paths
    assert "/api/integrations/{slug}/key" in paths
    assert "/api/integrations/{slug}/pause" in paths
    assert "/api/integrations/{slug}/enable" in paths
    assert "/api/files" in paths


def test_salvage_actions_require_auth():
    c = _client()
    assert c.post("/api/skills/mcp.gmail/toggle", json={"disabled": True}).status_code == 401
    assert c.post("/api/integrations/ms_graph/key", json={"api_key": "x"}).status_code == 401
    assert c.post("/api/integrations/ms_graph/pause").status_code == 401
    assert c.post("/api/integrations/ms_graph/enable").status_code == 401
    assert c.get("/api/files").status_code == 401
