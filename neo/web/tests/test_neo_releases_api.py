"""/api/neo/releases: super-admin + publisher_enabled + vault key gates, and
the job runner end to end against a throwaway repo (no detach, no network)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT), str(REPO_ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.release import job as rj  # noqa: E402
from neo.release import signing  # noqa: E402
import neo.web.routes.neo_releases as nrr  # noqa: E402


def temp_vault(tmp_path, monkeypatch) -> Path:
    """A real, throwaway vault: its own Fernet master key in a temp creds dir.
    No real secret is ever read; the subprocess CLI inherits the env var."""
    from cryptography.fernet import Fernet
    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / "vault_master.key").write_bytes(Fernet.generate_key())
    os.chmod(creds / "vault_master.key", 0o600)
    (creds / "vault_enabled.flag").write_text("")
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_USER", "nobody-neo-test")
    return creds


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("NEO_FEED_DIR", raising=False)
    monkeypatch.delenv("NEO_RELEASE_OUT", raising=False)
    monkeypatch.delenv("NEO_PUBLISHER_JOBS", raising=False)
    monkeypatch.delenv("NEO_SIGNING_KEY_LABEL", raising=False)
    monkeypatch.delenv("NEO_PUBLISHER_KEYRING", raising=False)
    # build() refuses without a leak roster once the scanner reads one.
    (tmp_path / "roster.txt").write_text("person: Alex Example\n")
    monkeypatch.setenv("NEO_LEAK_ROSTER", str(tmp_path / "roster.txt"))
    temp_vault(tmp_path, monkeypatch)
    from neo.release import keystore
    keystore.generate("admin@example.org")
    state = {"enabled": True, "role": "super_admin", "launched": []}
    monkeypatch.setattr(rj, "publisher_enabled", lambda: state["enabled"])

    def fake_super(request):
        if state["role"] != "super_admin":
            return None, JSONResponse({"error": "super_admin_required"}, status_code=403)
        return {"email": "admin@example.org"}, None
    monkeypatch.setattr(nrr, "_require_super", fake_super)

    def fake_launch(action, *, sha=None, version=None, by="", via=None):
        state["launched"].append((action, sha, version, by))
        return {"job": "j1", "state": "queued"}
    monkeypatch.setattr(rj, "launch_detached", fake_launch)
    monkeypatch.setattr(nrr, "_commit_exists", lambda sha: True)
    monkeypatch.setattr(rj, "installed_test", lambda sha: {"passed": 11})
    app = FastAPI()
    nrr.register_router(app)
    state["client"] = TestClient(app)
    return state


def test_non_super_admin_refused(env):
    env["role"] = "member"
    c = env["client"]
    assert c.get("/api/neo/releases").status_code == 403
    assert c.post("/api/neo/releases/cut-beta", json={"sha": "abcdef1"}).status_code == 403
    assert not env["launched"]


def test_publisher_disabled_refused_but_listable(env):
    env["enabled"] = False
    c = env["client"]
    r = c.get("/api/neo/releases")
    assert r.status_code == 200 and r.json()["gates"]["ready"] is False
    r = c.post("/api/neo/releases/cut-beta", json={"sha": "abcdef1"})
    assert r.status_code == 409 and r.json()["error"] == "publisher_disabled"
    assert not env["launched"]


def test_missing_key_refused(env):
    from neo.core import vault
    for e in vault.list_entries(kind="note"):
        vault.delete_entry(e["id"])
    r = env["client"].post("/api/neo/releases/cut-beta", json={"sha": "abcdef1"})
    assert r.status_code == 409 and r.json()["error"] == "no_signing_key"


def test_cut_beta_validates_and_launches(env):
    c = env["client"]
    assert c.post("/api/neo/releases/cut-beta", json={"sha": "HEAD; rm"}).status_code == 400
    r = c.post("/api/neo/releases/cut-beta", json={"sha": "ABCDEF1"})
    assert r.status_code == 202
    assert env["launched"] == [("cut-beta", "abcdef1", None, "admin@example.org")]


def test_publish_stable_requires_beta_history(env):
    c = env["client"]
    r = c.post("/api/neo/releases/publish-stable", json={"version": "2026.01.02.1"})
    assert r.status_code == 409 and r.json()["error"] == "not_on_beta"
    ch = rj.feed_dir() / "v1" / "channels"
    ch.mkdir(parents=True)
    (ch / "beta.history.jsonl").write_text(json.dumps({"version": "2026.01.02.1"}) + "\n")
    r = c.post("/api/neo/releases/publish-stable", json={"version": "2026.01.02.1"})
    assert r.status_code == 202


def _mkrepo(tmp: Path) -> Path:
    repo = tmp / "src"
    repo.mkdir()
    genv = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.org",
                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.org",
                GIT_CONFIG_GLOBAL="/dev/null")
    (repo / "app.py").write_text("print(1)\n")
    for a in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "x"]):
        subprocess.run(["git", "-C", str(repo), *a], check=True, env=genv, capture_output=True)
    return repo


@pytest.fixture()
def can_build_desktop(monkeypatch):
    """The check at the start of a cut passes (test_release_job_start.py)."""
    monkeypatch.setattr(rj, "_desktop_ready", lambda sha: (Path("unused"), False))


def test_job_signs_from_the_vault_with_no_key_file(env, can_build_desktop, tmp_path, monkeypatch):
    repo = _mkrepo(tmp_path)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    calls = []
    real = rj._run_cli

    def run_cli(args, timeout=1800):
        # The CLI gets a vault REFERENCE, never a path to key material.
        key = args[args.index("--key") + 1]
        assert key == "vault:" + rj.key_label()
        calls.append(key)
        if args[0] == "cut-beta":
            args = [*args, "--spa", "skip", "--allowlist", ""]
            args[args.index("--repo") + 1] = str(repo)
        return real(args, timeout)
    monkeypatch.setattr(rj, "_run_cli", run_cli)
    desk = _fake_desktop_dir(tmp_path)
    monkeypatch.setattr(rj, "build_desktop", lambda s: (desk, False))
    j = rj.run("cut-beta", sha=sha, by="admin@example.org")
    assert j["state"] == "done", j
    assert calls
    assert j["desktop"]["built"] is True
    beta = json.loads((rj.feed_dir() / "v1" / "channels" / "beta.json").read_text())
    assert beta["manifest"]["source_sha"] == sha
    j2 = rj.run("publish-stable", version=beta["version"], by="admin@example.org")
    assert j2["state"] == "done", j2
    listed = env["client"].get("/api/neo/releases").json()
    assert listed["channels"]["stable"]["version"] == beta["version"]
    assert {x["state"] for x in listed["jobs"]} == {"done"}
    # the pointer was signed by the vault key and announces it
    from neo.release import keystore
    st = keystore.status()
    assert beta["publisher_key"] == st["active"]["fingerprint"]
    assert [k["fingerprint"] for k in beta["publisher_keys"]] == [st["active"]["fingerprint"]]
    # no key material anywhere under the data dir (jobs, feed, builds)
    for f in Path(os.environ["NEO_DATA"]).rglob("*"):
        if f.is_file() and f.suffix in (".json", ".jsonl", ".sig", ""):
            assert b"PRIVATE KEY" not in f.read_bytes(), f


def _fake_desktop_dir(tmp: Path) -> Path:
    """What publish_desktop.sh --neutral writes, in miniature."""
    import io
    import tarfile
    d = tmp / "desk"
    d.mkdir()
    with tarfile.open(d / "Neo-0.7.0-arm64.tgz", "w:gz") as tf:
        for rel, body in {"Neo.app/Contents/Info.plist": b"<plist/>",
                          "Neo.app/Contents/Resources/app/main.js": b"1;\n"}.items():
            ti = tarfile.TarInfo(rel)
            ti.size = len(body)
            tf.addfile(ti, io.BytesIO(body))
    (d / "manifest.json").write_text(json.dumps({
        "version": "0.7.0",
        "mac": {"version": "0.7.0", "neo": {"arm64": "/static/desktop/Neo-0.7.0-arm64.tgz"}}}))
    return d


# ------------------------------------------------ desktop app in the cut (3625)

def test_cut_beta_passes_the_desktop_build_to_the_cli(env, can_build_desktop, monkeypatch, tmp_path):
    seen = {}

    def run_cli(args, timeout=1800):
        seen["args"] = args
        return {"rc": 0, "result": {"ok": True}, "stderr": ""}
    monkeypatch.setattr(rj, "_run_cli", run_cli)
    monkeypatch.setattr(rj, "build_desktop", lambda s: (tmp_path / "deskbuild", True))
    j = rj.run("cut-beta", sha="abcdef1")
    assert j["state"] == "done", j
    a = seen["args"]
    assert a[a.index("--desktop") + 1] == str(tmp_path / "deskbuild")
    assert j["desktop"] == {"built": True, "reused": True, "key": "deskbuild"}
    assert "--desktop-in-package" not in a       # the files are a separate download

    monkeypatch.setenv("NEO_RELEASE_DESKTOP_FILES", "package")
    assert rj.run("cut-beta", sha="abcdef1")["state"] == "done"
    assert "--desktop-in-package" in seen["args"]


def test_cut_beta_fails_loudly_when_the_desktop_build_fails(env, can_build_desktop, monkeypatch):
    """A release that silently shipped without the app is the 404 this check
    exists to end: the cut must FAIL, and the CLI must never run."""
    called = []
    monkeypatch.setattr(rj, "_run_cli", lambda *a, **k: called.append(a) or
                        {"rc": 0, "result": {}, "stderr": ""})

    def boom(sha):
        raise rj.DesktopBuildError("publish_desktop.sh rc=1: leak gate refused")
    monkeypatch.setattr(rj, "build_desktop", boom)
    j = rj.run("cut-beta", sha="abcdef1")
    assert j["state"] == "failed"
    assert j["error"].startswith("desktop build failed:") and "leak gate" in j["error"]
    assert called == []
    assert rj.read_job(j["id"])["state"] == "failed"


def test_a_failed_installed_test_publishes_nothing(env, can_build_desktop, monkeypatch):
    def boom(sha):
        raise rj.InstalledTestError("1 failed, 10 passed")
    monkeypatch.setattr(rj, "installed_test", boom)
    monkeypatch.setattr(rj, "build_desktop", lambda s: pytest.fail("must not build"))
    monkeypatch.setattr(rj, "_run_cli", lambda *a, **k: pytest.fail("must not publish"))
    j = rj.run("cut-beta", sha="abcdef1")
    assert j["state"] == "failed" and "1 failed, 10 passed" in j["error"]
    assert rj.read_job(j["id"])["state"] == "failed"


REAL_INSTALLED_TEST = rj.installed_test


@pytest.mark.parametrize("body, ok", [
    ("def test_a():\n    pass\n", True),
    ("def test_a():\n    assert 0\n", False),
    ("import pytest\n@pytest.mark.skip\ndef test_a():\n    pass\n", False),
    ("x = 1\n", False),
    (None, False),
    ("import os\ndef test_a():\n    assert 'NEO_DATA' not in os.environ\n", True),
])
def test_the_installed_test_must_really_run_and_pass(env, tmp_path, monkeypatch, body, ok):
    repo = _mkrepo(tmp_path)
    if body is not None:
        f = repo / rj.INSTALLED_TEST
        f.parent.mkdir(parents=True)
        f.write_text(body)
        for a in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.org",
                                  "commit", "-q", "-m", "t"]):
            subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(rj, "REPO", repo)
    if ok:
        assert REAL_INSTALLED_TEST(sha)["passed"] == 1
    else:
        with pytest.raises(rj.InstalledTestError):
            REAL_INSTALLED_TEST(sha)


def test_cut_beta_desktop_opt_out_is_recorded(env, monkeypatch):
    seen = {}
    monkeypatch.setenv("NEO_RELEASE_DESKTOP", "off")
    monkeypatch.setattr(rj, "build_desktop", lambda s: pytest.fail("must not build"))
    monkeypatch.setattr(rj, "_run_cli", lambda args, timeout=1800: seen.update(args=args) or
                        {"rc": 0, "result": {}, "stderr": ""})
    j = rj.run("cut-beta", sha="abcdef1")
    assert j["state"] == "done" and "--desktop" not in seen["args"]
    assert j["desktop"]["skipped"] == "NEO_RELEASE_DESKTOP=off"


@pytest.fixture()
def any_desktop(monkeypatch):
    """These fake builds are one file; what makes a build complete is covered
    by test_release_desktop_complete.py."""
    monkeypatch.setattr(rj, "_desktop_tools_missing", lambda: [])
    monkeypatch.setattr(rj, "_desktop_gaps", lambda d, *, neutral: [])


def test_desktop_build_reuses_a_cached_build_for_the_same_tree(env, any_desktop, monkeypatch, tmp_path):
    monkeypatch.setattr(rj, "desktop_cache_key", lambda sha: "k1")
    cached = rj.out_dir() / "desktop-cache" / "k1"
    cached.mkdir(parents=True)
    (cached / "manifest.json").write_text("{}")
    (cached / "Echo-Setup.exe").write_text("")    # made with the default settings
    real = subprocess.run      # git may be asked which update keys the commit has
    monkeypatch.setattr(rj.subprocess, "run", lambda cmd, *a, **k: real(cmd, *a, **k)
                        if "ls-tree" in cmd else pytest.fail("rebuilt"))
    assert rj.build_desktop("abcdef1") == (cached, True)


def test_desktop_build_failure_leaves_no_cache(env, any_desktop, monkeypatch, tmp_path):
    """A failing publish_desktop.sh raises, and no half-built dir is cached."""
    repo = _mkrepo(tmp_path)
    (repo / "desktop").mkdir()
    (repo / "desktop" / "package.json").write_text('{"version": "0.0.1"}')
    (repo / "tools").mkdir()
    (repo / "tools" / "publish_desktop.sh").write_text(
        'mkdir -p "$3"; echo partial > "$3/manifest.json"; echo "boom: refused" >&2; exit 1\n')
    (repo / "tools" / "leakgate.sh").write_text("exit 0\n")
    (repo / "neo" / "release").mkdir(parents=True)
    (repo / "neo" / "release" / "desktop_sign.py").write_text("\n")
    genv = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org",
            "GIT_CONFIG_GLOBAL": "/dev/null"}
    for a in (["add", "-A"], ["commit", "-q", "-m", "desk"]):
        subprocess.run(["git", "-C", str(repo), *a], check=True, env=genv, capture_output=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(rj, "REPO", repo)
    with pytest.raises(rj.DesktopBuildError, match="boom: refused"):
        rj.build_desktop(sha)
    cache = rj.out_dir() / "desktop-cache"
    assert [d.name for d in cache.iterdir()] == []


def test_desktop_build_gets_the_live_checkouts_roster(env, any_desktop, monkeypatch, tmp_path):
    """The roster is git-ignored, so the git-archive copy the desktop build
    runs from never has one: the build must be pointed at the live
    checkout's (cut-beta-20261121T043121Z-465068 refused with NO ROSTER)."""
    repo = _mkrepo(tmp_path)
    (repo / "desktop").mkdir()
    (repo / "desktop" / "package.json").write_text('{"version": "0.0.1"}')
    (repo / "tools").mkdir()
    (repo / "tools" / "publish_desktop.sh").write_text(
        '[ -r "$NEO_LEAK_ROSTER" ] || { echo "NO ROSTER" >&2; exit 1; }\n'
        'mkdir -p "$3"; echo "{}" > "$3/manifest.json"\n')
    (repo / "neo" / "release").mkdir(parents=True)
    (repo / "neo" / "release" / "desktop_sign.py").write_text("\n")
    genv = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org",
            "GIT_CONFIG_GLOBAL": "/dev/null"}
    for a in (["add", "-A"], ["commit", "-q", "-m", "desk"]):
        subprocess.run(["git", "-C", str(repo), *a], check=True, env=genv, capture_output=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(rj, "REPO", repo)
    monkeypatch.delenv("NEO_LEAK_ROSTER", raising=False)
    # untracked, like the real one: present in the checkout, absent from the archive
    (repo / "neo" / "release" / "leak_roster.txt").write_text("person: Alex Example\n")
    monkeypatch.setattr(rj, "desktop_cache_key", lambda s: "kr")
    out, reused = rj.build_desktop(sha)
    assert reused is False and (out / "manifest.json").is_file()
    # and without one installed it still refuses
    (repo / "neo" / "release" / "leak_roster.txt").unlink()
    monkeypatch.setattr(rj, "desktop_cache_key", lambda s: "kr2")
    with pytest.raises(rj.DesktopBuildError, match="NO ROSTER"):
        rj.build_desktop(sha)


def test_desktop_build_never_uses_the_live_checkouts_node_modules(env, any_desktop, monkeypatch, tmp_path):
    """Whatever happens to be installed in the checkout must not reach the
    build: publish_desktop.sh installs its tools from the commit's lock file."""
    repo = _mkrepo(tmp_path)
    (repo / "desktop").mkdir()
    (repo / "desktop" / "package.json").write_text('{"version": "0.0.1"}')
    (repo / "tools").mkdir()
    (repo / "tools" / "publish_desktop.sh").write_text(
        '[ ! -e desktop/node_modules ] || { echo "leftover node_modules" >&2; exit 1; }\n'
        'mkdir -p "$3"; echo "{}" > "$3/manifest.json"\n')
    (repo / "neo" / "release").mkdir(parents=True)
    (repo / "neo" / "release" / "desktop_sign.py").write_text("\n")
    genv = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org",
            "GIT_CONFIG_GLOBAL": "/dev/null"}
    for a in (["add", "-A"], ["commit", "-q", "-m", "desk"]):
        subprocess.run(["git", "-C", str(repo), *a], check=True, env=genv, capture_output=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(rj, "REPO", repo)
    monkeypatch.setenv("NEO_LEAK_ROSTER", str(tmp_path / "unused"))
    # installed in the checkout (untracked, like the real one)
    (repo / "desktop" / "node_modules" / "electron").mkdir(parents=True)
    (repo / "desktop" / "node_modules" / "electron" / "package.json").write_text("{}")
    monkeypatch.setattr(rj, "desktop_cache_key", lambda s: "knm")
    out, reused = rj.build_desktop(sha)
    assert reused is False and (out / "manifest.json").is_file()


def test_job_refuses_when_disabled(env):
    env["enabled"] = False
    j = rj.run("cut-beta", sha="abcdef1")
    assert j["state"] == "refused" and "publisher_enabled" in j["error"]


def test_org_config_keys_default_off_and_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "s.db"))
    from neo.core import org_config
    assert org_config.REGISTRY["publisher_enabled"][1] is False
    assert org_config.REGISTRY["allow_neo_mods"][1] is False
    assert org_config.get("publisher_enabled") is False
    org_config.set("publisher_enabled", "on", by="admin@example.org")
    assert org_config.get("publisher_enabled") is True
    assert org_config.all()["allow_neo_mods"] is False
    with pytest.raises(org_config.OrgConfigError):
        org_config.set("nope", 1)


def test_releases_pane_shows_the_installer_sha256_and_fingerprint(env, tmp_path, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from neo.release import bootstrap

    feed = tmp_path / "feedpub"
    monkeypatch.setattr(rj, "feed_dir", lambda: feed)
    monkeypatch.setenv("NEO_FEED_HOST", "updates.example.org")
    b = env["client"].get("/api/neo/releases").json()["bootstrap"]
    assert b["present"] is False
    key = Ed25519PrivateKey.generate()
    bootstrap.emit(feed, feed_url="https://updates.example.org/api/neo/feed", key=key)
    b = env["client"].get("/api/neo/releases").json()["bootstrap"]
    assert b["present"] and b["consistent"]
    assert b["sha256"] == signing.sha256_file(feed / "install.sh")
    assert b["fingerprint"] == signing.fingerprint(signing.public_pem(key.public_key()))
    assert b["install_command"] == ("curl --proto '=https' --tlsv1.2 -fsSL "
                                    "https://updates.example.org/install.sh | sudo bash")
