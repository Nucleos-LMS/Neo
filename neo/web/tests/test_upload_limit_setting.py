"""NEO_MAX_UPLOAD_MB: one server-definable upload limit drives the app cap,
nginx's client_max_body_size and the SPA's pre-upload check.

Paths are relative to this file: the promotion gate runs the suite in a
detached worktree.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import upload_limit as ul  # noqa: E402

MIB = 1024 * 1024
_KEYS = [p + k for p in ("NEO_", "ECHO_") for k in ("MAX_UPLOAD_MB", "MAX_UPLOAD_BYTES")]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in _KEYS:
        monkeypatch.delenv(k, raising=False)


# ── the setting ──────────────────────────────────────────────────────────────

def test_default_is_1024_mb():
    assert ul.max_upload_mb() == 1024
    assert ul.max_upload_bytes() == 1024 * MIB


def test_neo_setting_is_read(monkeypatch):
    monkeypatch.setenv("NEO_MAX_UPLOAD_MB", "250")
    assert ul.max_upload_bytes() == 250 * MIB
    assert ul.max_upload_mb() == 250


def test_echo_spelling_falls_back(monkeypatch):
    monkeypatch.setenv("ECHO_MAX_UPLOAD_MB", "300")
    assert ul.max_upload_mb() == 300
    monkeypatch.setenv("NEO_MAX_UPLOAD_MB", "400")
    assert ul.max_upload_mb() == 400, "NEO_ wins over ECHO_"


@pytest.mark.parametrize("bad", ["abc", "0", "-5", "1.5", " "])
def test_bad_value_logs_and_uses_default(monkeypatch, caplog, bad):
    monkeypatch.setenv("NEO_MAX_UPLOAD_MB", bad)
    with caplog.at_level("WARNING"):
        assert ul.max_upload_mb() == 1024
    if bad.strip():
        assert "NEO_MAX_UPLOAD_MB" in caplog.text


def test_bytes_setting_still_overrides(monkeypatch):
    monkeypatch.setenv("NEO_MAX_UPLOAD_MB", "250")
    monkeypatch.setenv("NEO_MAX_UPLOAD_BYTES", str(10 * MIB + 1))
    assert ul.max_upload_bytes() == 10 * MIB + 1
    assert ul.max_upload_mb() == 11, "rounded UP so nginx is never under the app"
    monkeypatch.setenv("NEO_MAX_UPLOAD_BYTES", "junk")
    assert ul.max_upload_bytes() == 250 * MIB, "a bad override falls to the MB setting"


def test_api_cap_comes_from_the_setting():
    src = (_REPO_ROOT / "neo/web/routes/api.py").read_text()
    assert "_MAX_UPLOAD_BYTES = _upload_limit.max_upload_bytes()" in src


# ── nginx renderer ───────────────────────────────────────────────────────────

def _body_mb(text: str) -> int:
    m = re.search(r"^client_max_body_size (\d+)m;$", text, re.M)
    assert m, text
    return int(m.group(1))


def test_renderer_follows_the_setting(monkeypatch):
    assert _body_mb(ul.render_nginx_conf()) == 1024 + ul.NGINX_HEADROOM_MB
    monkeypatch.setenv("NEO_MAX_UPLOAD_MB", "200")
    text = ul.render_nginx_conf()
    assert _body_mb(text) == 200 + ul.NGINX_HEADROOM_MB
    assert re.search(r"^client_body_timeout 300s;$", text, re.M)
    # only directives outside comments: safe to include at server level
    live = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert all(ln.startswith(("client_max_body_size ", "client_body_timeout ")) for ln in live), live


def test_renderer_reads_env_file_and_writes_out(tmp_path, monkeypatch):
    env = tmp_path / "neo.env"
    env.write_text("# c\nVULCAN_SESSION_SECRET=s3cret\nexport NEO_MAX_UPLOAD_MB='64'\n")
    out = tmp_path / "neo-upload.conf"
    monkeypatch.setattr(ul.os, "environ", {"NEO_MAX_UPLOAD_MB": "999"})
    assert ul.main(["nginx", "--env-file", str(env), "--out", str(out)]) == 0
    assert _body_mb(out.read_text()) == 64 + ul.NGINX_HEADROOM_MB, "the file the service reads wins"
    assert "VULCAN_SESSION_SECRET" not in ul.os.environ, "only upload keys are imported"
    assert (out.stat().st_mode & 0o777) == 0o644


def test_installer_renders_before_every_nginx_check():
    sh = (_REPO_ROOT / "neo/install/install.sh").read_text()
    assert "neo/core/upload_limit.py\"" in sh and "\"$py\" nginx" in sh and '--env-file "$NEO_ETC/neo.env"' in sh
    main = sh[sh.rindex("\nstep_preflight\n"):]
    assert main.index("render_upload_conf") < main.index("step_access"), "access runs nginx -t"
    units = sh[sh.index("step_units() {"):]
    units = units[:units.index("\n}\n")]
    assert units.index("render_upload_conf") < units.index("nginx -t"), "re-run applies a new value"
    assert "neo/core/upload_limit.py" in sh, "staged release ships the renderer"


@pytest.mark.parametrize("tmpl", ["nginx-neo.conf", "nginx-neo-public.conf.tmpl"])
def test_vhosts_include_the_rendered_limit(tmpl):
    t = (_REPO_ROOT / "neo/install" / tmpl).read_text()
    assert "include /etc/nginx/neo-upload.conf;" in t
    live = "\n".join(ln for ln in t.splitlines() if not ln.lstrip().startswith("#"))
    assert "client_max_body_size" not in live, "no hardcoded cap next to the rendered one"


# ── /api/me exposes it ───────────────────────────────────────────────────────

ALEX = "alex@example.com"


@pytest.fixture
def me(monkeypatch, tmp_path):
    pytest.importorskip("authlib")
    from fastapi.testclient import TestClient
    from neo.core import turn_principal as tp
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "me-limits.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ALEX)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    base = getattr(a.state.store, "_base", None) or a.state.store
    base.add_invited_user(ALEX, role="member")
    tn, _ = base.get_or_create_task(thread_ts="web-l", session_uuid="u1", conversation_id=None,
                                    local_task_id="web-l", user_message="hi", now=1000,
                                    task_kind="dm_claude", owner_email=ALEX)
    c = TestClient(a, base_url="http://127.0.0.1:8443", client=("127.0.0.1", 51000))
    hdr = {"accept": "application/json", tp.HEADER: tp.mint(tn, ALEX)}
    return lambda: c.get("/api/me", headers=hdr)


def test_me_reports_the_effective_upload_limit(me, monkeypatch):
    from neo.web.routes import api
    monkeypatch.setattr(api, "_MAX_UPLOAD_BYTES", 300 * MIB)
    r = me()
    assert r.status_code == 200, r.text
    assert r.json()["limits"] == {"max_upload_mb": 300}


def test_spa_reads_the_limit_from_me_not_a_literal():
    api_ts = (_REPO_ROOT / "web/src/lib/api.ts").read_text()
    assert "setMaxUploadMb(me?.limits?.max_upload_mb)" in api_ts
    assert "oversizeUploadError(opts!.files!)" in api_ts


def _installer_fn(tmp_path, env_text: str | None, stage: bool = True):
    """Run install.sh's render_upload_conf in isolation against tmp dirs."""
    import shutil
    import subprocess
    sh = (_REPO_ROOT / "neo/install/install.sh").read_text()
    start = sh.index('NEO_UPLOAD_CONF="${NEO_UPLOAD_CONF:-')
    end = sh.index("\n}\n", sh.index("render_upload_conf() {")) + 3
    etc = tmp_path / "etc"
    etc.mkdir()
    if env_text is not None:
        (etc / "neo.env").write_text(env_text)
    st = tmp_path / "stage"
    if stage:
        for f in ("neo/__init__.py", "neo/core/__init__.py", "neo/core/config.py",
                  "neo/core/upload_limit.py"):
            (st / "neo-9" / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(_REPO_ROOT / f, st / "neo-9" / f)
    out = tmp_path / "neo-upload.conf"
    script = ("set -euo pipefail\nlog() { echo \"$*\"; }\n" + sh[start:end]
              + "render_upload_conf\n")
    env = {"PATH": "/usr/bin:/bin", "NEO_ETC": str(etc), "NEO_ROOT": str(tmp_path / "none"),
           "STAGE": str(st), "VERSION": "9", "NEO_UPLOAD_CONF": str(out)}
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return out.read_text()


def test_installer_function_applies_the_env_value(tmp_path):
    assert _body_mb(_installer_fn(tmp_path, "NEO_MAX_UPLOAD_MB=500\n")) == 500 + ul.NGINX_HEADROOM_MB


def test_installer_function_fresh_box_and_no_renderer(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert _body_mb(_installer_fn(tmp_path / "a", None)) == 1024 + ul.NGINX_HEADROOM_MB
    assert _body_mb(_installer_fn(tmp_path / "b", None, stage=False)) == 1024 + ul.NGINX_HEADROOM_MB
