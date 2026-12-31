"""Editing a skill in the app writes a ROW, not a file.

the super admin: "Skills should live in the db, just like apps and
connections and settings." Before this, PATCH /api/skills/{name} rewrote the
markdown file in place — and ``skills/`` is gitignored, so that edit lived
only on one box's disk with no backup and no recovery path. A skill that
still comes from a file is COPIED ON WRITE: the edit becomes a row that
shadows the file by name, and the tree is never mutated.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "web-skills.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    # A new DB no longer seeds a hardcoded owner (Neo onboarding): name the
    # primary, who is seeded super admin, the way a configured box does.
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")

    tree = tmp_path / "skills"
    (tree / "global").mkdir(parents=True)
    src = tree / "global" / "brand-naming.md"
    src.write_text("---\nname: brand-naming\ntitle: Brand\n---\nORIGINAL FILE BODY.\n")
    monkeypatch.setenv("ECHO_SKILLS_DIR", str(tree))
    return src


@pytest.fixture
def app(env):
    import neo.web.app as vulcan_app_mod
    from neo.core import skills_loader as loader
    from neo.core import org_skills as org_skills

    importlib.reload(org_skills)
    importlib.reload(loader)
    importlib.reload(vulcan_app_mod)
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": "alex@example.com", "name": "T"})
    assert c.get("/auth/google/callback?code=x",
                 follow_redirects=False).status_code == 302
    return c


def test_editing_a_file_backed_skill_saves_a_row_and_leaves_the_file_alone(
        client, env):
    r = client.patch("/api/skills/brand-naming", json={"body": "EDITED BODY."})
    assert r.status_code == 200, r.text

    # The file is untouched...
    assert "ORIGINAL FILE BODY." in env.read_text()
    # ...and the row now wins when the prompt is composed.
    from neo.core import skills_loader as loader
    out = loader.load_skills(user="alex@example.com")
    assert "EDITED BODY." in out
    assert "ORIGINAL FILE BODY." not in out


def test_an_edit_keeps_how_the_skill_loads(client):
    """calendaring is a PROCEDURE: a body edit must not silently promote it
    back to an always-inlined policy (that is ~37k tokens on every call)."""
    from neo.core import org_skills as org_skills

    org_skills.save_skill({
        "name": "calendaring", "scope": "global", "body": "RECIPE.",
        "kind": "procedure", "trigger": "any scheduling reply",
        "guardrail": "Read BOTH calendars.",
    }, actor="alex@example.com")

    assert client.patch("/api/skills/calendaring",
                        json={"body": "NEW RECIPE."}).status_code == 200
    row = org_skills.get_skill("calendaring", scope="global")
    assert row["body"] == "NEW RECIPE."
    assert row["kind"] == "procedure"
    assert row["trigger"] == "any scheduling reply"
    assert row["guardrail"] == "Read BOTH calendars."


def test_editing_an_unknown_skill_is_a_404(client):
    assert client.patch("/api/skills/not-a-skill",
                        json={"body": "x"}).status_code == 404
