"""POST /api/engines/delegate — the loopback choke point for G2 step 5.

A turn's OS user cannot systemd-run the engine sandbox, so the web app (root) runs
it and the turn calls over loopback. What these tests pin:

  * the role gate is super-admin, fail closed (anonymous 401, member 403);
  * the flag gate is honest (engines disabled -> 409, never a fake run);
  * input is validated before anything launches (bad repo / workspace -> 400);
  * a run executes AS THE CALLER (user=email reaches engines.delegate) and
    returns the same ``for_model`` string a direct call would;
  * the patch file ends up owned by the workspace owner, not root;
  * agent_loop routes through HERE when the turn has a token and is not
    root, and keeps the direct call otherwise.

Hermetic: throwaway SQLite Store + fake OAuth session (test_api_reminders
pattern); engines.delegate is faked — no systemd, no network.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.core import agent_loop, engines  # noqa: E402

JSON = {"accept": "application/json"}
OWNER = "owner@example.com"
MEMBER = "member@example.com"


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "eng-test.db"))
    # Role gates only exist with the flag on; pin it rather than inherit it
    # (the promotion gate's worktree exports nothing).
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{OWNER},{MEMBER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.delenv("ECHO_CODE_ENGINES", raising=False)
    import neo_promote
    monkeypatch.setattr(neo_promote, "_is_super_admin", lambda e: e == OWNER)
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email: str):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _git(cwd, *a):
    subprocess.run(["git", "-c", "safe.directory=*", *a], cwd=cwd, check=True,
                   capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "app.py").write_text("pass\n")
    _git(r, "-c", "user.email=t@example.com", "-c", "user.name=t",
         "add", "-A")
    _git(r, "-c", "user.email=t@example.com", "-c", "user.name=t",
         "commit", "-qm", "init")
    return r


def _body(repo, workspace, **extra):
    b = {"engine": "claude_code", "instruction": "fix it",
         "repo": str(repo), "workspace": str(workspace)}
    b.update(extra)
    return b


def test_anonymous_and_member_are_refused(client, app, repo, tmp_path):
    assert client.get("/api/engines", headers=JSON).status_code == 401
    assert client.post("/api/engines/delegate", headers=JSON,
                       json=_body(repo, tmp_path)).status_code == 401
    _login(client, app, MEMBER)
    assert client.get("/api/engines", headers=JSON).status_code == 403
    assert client.post("/api/engines/delegate", headers=JSON,
                       json=_body(repo, tmp_path)).status_code == 403


def test_disabled_engines_refuse_honestly(client, app, repo, tmp_path):
    _login(client, app, OWNER)
    r = client.post("/api/engines/delegate", headers=JSON,
                    json=_body(repo, tmp_path))
    assert r.status_code == 409
    assert "NEO_CODE_ENGINES" in r.json()["detail"]


def test_bad_repo_and_workspace_are_400(client, app, repo, tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_CODE_ENGINES", "1")
    _login(client, app, OWNER)
    r = client.post("/api/engines/delegate", headers=JSON,
                    json=_body(tmp_path / "not-a-repo", tmp_path))
    assert r.status_code == 400 and r.json()["error"] == "bad_repo"
    r = client.post("/api/engines/delegate", headers=JSON,
                    json=_body(repo, tmp_path / "missing"))
    assert r.status_code == 400 and r.json()["error"] == "bad_workspace"
    r = client.post("/api/engines/delegate", headers=JSON,
                    json=_body(repo, tmp_path, timeout_s="soon"))
    assert r.status_code == 400 and r.json()["error"] == "bad_numbers"


def test_run_executes_as_the_caller_and_returns_for_model(
        client, app, repo, tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_CODE_ENGINES", "1")
    _login(client, app, OWNER)
    ws = tmp_path / "ws"
    ws.mkdir()
    patch_file = ws / "engine-claude_code-x.patch"
    patch_file.write_text("diff --git a b\n")
    seen = {}

    def fake_delegate(engine, instruction, *, repo, workspace, user=None,
                      base_ref="HEAD", timeout_s=900, max_turns=40, **kw):
        seen.update(engine=engine, user=user, repo=Path(repo),
                    workspace=Path(workspace), base_ref=base_ref,
                    timeout_s=timeout_s, max_turns=max_turns)
        return engines.EngineResult(True, engine, "ok", summary="did it",
                                    patch_path=str(patch_file),
                                    diffstat="1 file changed",
                                    files_changed=["app.py"], seconds=1.0)

    monkeypatch.setattr(engines, "delegate", fake_delegate)
    chowned = []
    monkeypatch.setattr("neo.web.routes.engines.os.chown",
                        lambda p, uid, gid: chowned.append((p, uid, gid)))
    r = client.post("/api/engines/delegate", headers=JSON,
                    json=_body(repo, ws, base_ref="main", timeout_s=120,
                               max_turns=7))
    assert r.status_code == 200, r.text
    j = r.json()
    # The run is attributed to the SESSION user — never a body field.
    assert seen["user"] == OWNER
    assert seen["base_ref"] == "main"
    assert (seen["timeout_s"], seen["max_turns"]) == (120, 7)
    assert j["ok"] and j["status"] == "ok"
    assert "engine=claude_code status=ok" in j["for_model"]
    # Patch handed to the turn, chowned to the workspace owner.
    assert j["patch_path"] == str(patch_file)
    st = ws.stat()
    assert chowned == [(patch_file, st.st_uid, st.st_gid)]


def test_status_route_reports_enabled_and_engines(client, app, monkeypatch):
    monkeypatch.setenv("ECHO_CODE_ENGINES", "1")
    _login(client, app, OWNER)
    r = client.get("/api/engines", headers=JSON)
    assert r.status_code == 200
    j = r.json()
    assert j["enabled"] is True
    assert "claude_code" in j["engines"]


# --- the loop's side: when does it call the route? ---------------------------

def _delegate_args(repo):
    return {"engine": "claude_code", "instruction": "fix it", "repo": str(repo)}


def test_loop_routes_via_vulcan_when_turn_has_a_token(monkeypatch, repo, tmp_path):
    monkeypatch.setenv("ECHO_CODE_ENGINES", "1")
    monkeypatch.setenv("NEO_TURN_TOKEN", "tok-123")
    monkeypatch.setattr(agent_loop.os, "geteuid", lambda: 1000)
    direct, routed = [], []
    monkeypatch.setattr(engines, "delegate",
                        lambda *a, **k: direct.append(1))
    monkeypatch.setattr(agent_loop, "_delegate_via_route",
                        lambda token, **kw: routed.append((token, kw)) or "ok-route")
    out = agent_loop._exec_delegate(_delegate_args(repo), tmp_path, None, {})
    assert out == "ok-route" and not direct
    (token, kw), = routed
    assert token == "tok-123" and kw["repo"] == str(repo)


def test_loop_calls_direct_without_a_token_or_as_root(monkeypatch, repo, tmp_path):
    monkeypatch.setenv("ECHO_CODE_ENGINES", "1")
    routed = []
    monkeypatch.setattr(agent_loop, "_delegate_via_route",
                        lambda *a, **k: routed.append(1) or "ok-route")
    monkeypatch.setattr(
        engines, "delegate",
        lambda *a, **k: engines.EngineResult(True, "claude_code", "no_changes"))
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    out = agent_loop._exec_delegate(_delegate_args(repo), tmp_path, None, {})
    assert "no_changes" in out and not routed
    # Root never needs the route even with a token (web-internal callers).
    monkeypatch.setenv("NEO_TURN_TOKEN", "tok-123")
    monkeypatch.setattr(agent_loop.os, "geteuid", lambda: 0)
    out = agent_loop._exec_delegate(_delegate_args(repo), tmp_path, None, {})
    assert "no_changes" in out and not routed


def test_route_errors_come_back_readable(monkeypatch):
    """An HTTP refusal must surface its status and body, not a traceback."""
    import io
    import urllib.error

    def boom(req, timeout=0):
        raise urllib.error.HTTPError(req.full_url, 403, "forbidden", {},
                                     io.BytesIO(b'{"error":"super_admin_required"}'))

    monkeypatch.setattr(agent_loop.urllib.request, "urlopen", boom)
    out = agent_loop._delegate_via_route("tok", engine="claude_code",
                                         instruction="x", repo="/r",
                                         workspace=Path("/w"), base_ref="HEAD")
    assert "403" in out and "super_admin_required" in out
