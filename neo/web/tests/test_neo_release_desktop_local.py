"""The publisher's own served desktop app follows stable.

Everything runs in temp dirs: the served dir is NEO_DESKTOP_STATIC_DIR under
tmp_path, the build is a fake publish_desktop.sh output, and nothing calls
detach, git or the packager.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[3]
for p in (str(REPO_ROOT), str(REPO_ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.release import desktop_local as dl  # noqa: E402
from neo.release import job as rj  # noqa: E402
import neo.web.routes.neo_releases as nrr  # noqa: E402

UNTOUCHED = ("install.sh", "install.ps1", "bridge.html", "bridge.css")


def fake_build(d: Path, ver: str, *, zips: bool = True) -> Path:
    """What tools/publish_desktop.sh --out d writes for ``ver``."""
    d.mkdir(parents=True, exist_ok=True)
    for n in ("Neo", "Echo"):
        for a in ("arm64", "x64", "win-x64"):
            (d / f"{n}-{ver}-{a}.tgz").write_text(f"{n} {ver} {a}")
        (d / f"{n}-mac-AppleSilicon.tgz").write_text(f"{n} {ver} arm64")
        (d / f"{n}-mac-Intel.tgz").write_text(f"{n} {ver} x64")
        (d / f"{n}-windows-x64.tgz").write_text(f"{n} {ver} win-x64")
    for s in (f"Neo-Setup-{ver}.exe", "Neo-Setup.exe", "Echo-Setup.exe"):
        (d / s).write_text(f"setup {ver}")
    if zips:
        (d / "Neo-mac-AppleSilicon.zip").write_text(f"zip {ver}")
        (d / "Neo-mac-Intel.zip").write_text(f"zip {ver}")
    (d / "desktop-build.json").write_text(json.dumps({"version": ver}))
    sd = "/static/desktop"
    (d / "manifest.json").write_text(json.dumps({
        "version": ver,
        "mac": {"version": ver, "arm64": f"{sd}/Echo-{ver}-arm64.tgz",
                "x64": f"{sd}/Echo-{ver}-x64.tgz",
                "neo": {"arm64": f"{sd}/Neo-{ver}-arm64.tgz", "x64": f"{sd}/Neo-{ver}-x64.tgz"}},
        "win": {"version": ver, "x64": f"{sd}/Echo-{ver}-win-x64.tgz",
                "neo": {"x64": f"{sd}/Neo-{ver}-win-x64.tgz"}},
    }))
    return d


def served(tmp_path: Path, ver: str = "0.6.6") -> Path:
    s = fake_build(tmp_path / "static" / "desktop", ver)
    for f in UNTOUCHED:
        (s / f).write_text(f"keep {f}")
    return s


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    for k in ("NEO_FEED_DIR", "NEO_RELEASE_OUT", "NEO_PUBLISHER_JOBS", "NEO_DETACH_NO_CRON"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_DESKTOP_STATIC_DIR", str(tmp_path / "static" / "desktop"))
    monkeypatch.setenv("NEO_PUBLIC_BASE_URL", "https://neo.example.test")
    monkeypatch.setenv("NEO_DESKTOP_REG_VENDOR", "Example Org")
    return tmp_path


def put_stable(desktop: str | None, release: str = "2026.11.21.1",
               sha: str = "a" * 40) -> None:
    ch = rj.feed_dir() / "v1" / "channels"
    ch.mkdir(parents=True, exist_ok=True)
    (ch / "stable.json").write_text(json.dumps({"version": release}))
    rj.out_dir().mkdir(parents=True, exist_ok=True)
    (rj.out_dir() / f"neo-{release}.manifest.json").write_text(json.dumps({
        "version": release, "source_sha": sha,
        "desktop": {"version": desktop, "files": []} if desktop else None}))


# ------------------------------------------------------------ install()

def test_install_swaps_assets_then_manifest_last(env, monkeypatch):
    dest = served(env)
    src = fake_build(env / "build", "0.8.1")
    order = []
    real = dl._replace

    def rec(a, b):
        order.append(Path(b).name)
        # the manifest must not land while an asset it names is missing
        if Path(b).name == "manifest.json":
            new = json.loads(Path(a).read_text())
            assert all((dest / f).is_file() for f in dl._manifest_files(new))
        real(a, b)
    monkeypatch.setattr(dl, "_replace", rec)
    r = dl.install(src, dest)
    assert r["state"] == "updated" and r["from"] == "0.6.6" and r["to"] == "0.8.1"
    assert order[-1] == "manifest.json" and order.count("manifest.json") == 1
    assert json.loads((dest / "manifest.json").read_text())["version"] == "0.8.1"
    # staging is gone, nothing half-written left behind
    assert not [p for p in dest.iterdir() if p.name.startswith(".sync-")]


def test_install_keeps_aliases_older_archives_and_scripts(env):
    dest = served(env)
    r = dl.install(fake_build(env / "build", "0.8.1"), dest)
    assert r["state"] == "updated"
    for alias in ("Echo-mac-AppleSilicon.tgz", "Echo-mac-Intel.tgz", "Echo-windows-x64.tgz",
                  "Echo-Setup.exe", "Neo-mac-AppleSilicon.tgz", "Neo-windows-x64.tgz",
                  "Neo-Setup.exe"):
        assert (dest / alias).read_text().endswith(("0.8.1 arm64", "0.8.1 x64",
                                                   "0.8.1 win-x64", "setup 0.8.1")), alias
    # Neo-* is primary in the manifest's neo key; Echo-* plain keys for 0.6.x
    m = json.loads((dest / "manifest.json").read_text())
    assert m["mac"]["neo"]["arm64"].endswith("Neo-0.8.1-arm64.tgz")
    assert m["mac"]["arm64"].endswith("Echo-0.8.1-arm64.tgz")
    # the previous version's archives stay (a device mid-download keeps its file)
    assert (dest / "Echo-0.6.6-arm64.tgz").is_file() and (dest / "Neo-Setup-0.6.6.exe").is_file()
    for f in UNTOUCHED:
        assert (dest / f).read_text() == f"keep {f}"


def test_install_prunes_beyond_three_versions(env):
    dest = served(env, "0.6.4")
    for v in ("0.6.6", "0.8.0", "0.8.1"):
        assert dl.install(fake_build(env / f"b{v}", v), dest)["state"] == "updated"
    assert not list(dest.glob("*-0.6.4-*")) and not (dest / "Neo-Setup-0.6.4.exe").exists()
    assert (dest / "Echo-0.6.6-arm64.tgz").is_file()


def test_install_never_downgrades_or_repeats(env):
    dest = served(env, "0.8.1")
    before = {p.name: p.read_text() for p in dest.iterdir()}
    for v in ("0.8.0", "0.8.1"):
        r = dl.install(fake_build(env / f"b{v}", v), dest)
        assert r == {"state": "skipped", "reason": "not_newer", "served": "0.8.1", "built": v}
    assert {p.name: p.read_text() for p in dest.iterdir()} == before


def test_install_drops_a_stale_signed_zip(env):
    dest = served(env)
    dl.install(fake_build(env / "build", "0.8.1", zips=False), dest)
    assert not (dest / "Neo-mac-AppleSilicon.zip").exists()


def test_install_refuses_a_manifest_naming_missing_files(env):
    dest = served(env)
    src = fake_build(env / "build", "0.8.1")
    (src / "Neo-0.8.1-x64.tgz").unlink()
    with pytest.raises(dl.SyncError, match="not there"):
        dl.install(src, dest)
    assert json.loads((dest / "manifest.json").read_text())["version"] == "0.6.6"


def test_semver_compare():
    assert dl.newer("0.10.0", "0.9.9") and dl.newer("0.8.1", "0.8.0")
    assert not dl.newer("0.8.0", "0.8.0") and not dl.newer("0.6.6", "0.8.1")
    assert dl.newer("0.6.6", None) and not dl.newer(None, "0.6.6")


def test_asset_names_match_the_release_builder():
    import neo_release
    assert dl.ASSET_RE.pattern == neo_release.DESKTOP_ASSET_RE.pattern
    assert dl.BUILD_INFO == neo_release.DESKTOP_BUILD_INFO


# ------------------------------------------------------------ build_stamped()

def test_stamped_build_names_this_server(env, monkeypatch):
    seen = {}

    def fake(sha, *, neutral=True, cache_suffix="", env_extra=None):
        seen.update(sha=sha, neutral=neutral, suffix=cache_suffix, env=env_extra)
        return env / "build", False
    monkeypatch.setattr(rj, "build_desktop", fake)
    assert dl.build_stamped("b" * 40) == env / "build"
    assert seen["neutral"] is False and seen["suffix"].startswith("stamped-")
    # This server's own fleet build carries the unsigned opt-in.
    assert seen["env"] == {"NEO_PUBLIC_BASE_URL": "https://neo.example.test",
                           "NEO_DESKTOP_REG_VENDOR": "Example Org",
                           "NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES": "1"}


def test_stamped_build_opt_in_can_be_turned_off(env, monkeypatch):
    seen = {}

    def fake(sha, *, neutral=True, cache_suffix="", env_extra=None):
        seen.update(env=env_extra, suffix=cache_suffix)
        return env / "build", False
    monkeypatch.setattr(rj, "build_desktop", fake)
    dl.build_stamped("b" * 40)
    on = seen["suffix"]
    monkeypatch.setenv("NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES", "0")
    dl.build_stamped("b" * 40)
    assert seen["env"]["NEO_DESKTOP_ALLOW_UNSIGNED_UPDATES"] == "0"
    assert seen["suffix"] != on  # never reuses a cached build with the other policy


def test_stamped_build_refuses_with_no_public_url(env, monkeypatch):
    monkeypatch.setenv("NEO_PUBLIC_BASE_URL", "")
    monkeypatch.setattr("neo.core.org_config.public_base_url", lambda **_: "")
    monkeypatch.setattr(rj, "build_desktop", lambda *a, **k: pytest.fail("built"))
    with pytest.raises(dl.SyncError, match="public_base_url"):
        dl.build_stamped("b" * 40)


# ------------------------------------------------------------ sync() / jobs

def test_sync_skips_without_building_when_not_newer(env, monkeypatch):
    served(env, "0.8.1")
    put_stable("0.8.1")
    monkeypatch.setattr(dl, "build_stamped", lambda sha: pytest.fail("built"))
    r = dl.sync()
    assert r["state"] == "skipped" and r["reason"] == "not_newer"


def test_sync_skips_when_stable_has_no_desktop(env, monkeypatch):
    served(env)
    put_stable(None)
    monkeypatch.setattr(dl, "build_stamped", lambda sha: pytest.fail("built"))
    assert dl.sync()["reason"] == "stable_has_no_desktop"


def test_publish_stable_success_queues_the_desktop_sync(env, monkeypatch):
    monkeypatch.setattr(rj, "check_gates", lambda: {})
    monkeypatch.setattr(rj, "_run_cli", lambda args, timeout=1800: {
        "rc": 0, "result": {"version": "2026.11.21.1"}, "stderr": ""})
    launched = []

    def fake_launch(action, **kw):
        launched.append((action, kw))
        return {"job": "sync-desktop-x", "state": "queued"}
    monkeypatch.setattr(rj, "launch_detached", fake_launch)
    job = rj.run("publish-stable", version="2026.11.21.1", by="a@example.org",
                 job_id="publish-stable-t1")
    assert job["state"] == "done"
    assert launched == [("sync-desktop", {"by": "a@example.org", "via": None,
                                          "parent": "publish-stable-t1"})]
    assert job["desktop_local"] == {"state": "queued", "job": "sync-desktop-x"}
    assert rj.read_job("publish-stable-t1")["desktop_local"]["state"] == "queued"


def test_publish_stable_still_succeeds_when_the_desktop_sync_cannot_start(env, monkeypatch):
    monkeypatch.setattr(rj, "check_gates", lambda: {})
    monkeypatch.setattr(rj, "_run_cli", lambda args, timeout=1800: {
        "rc": 0, "result": {"version": "2026.11.21.1"}, "stderr": ""})

    def boom(action, **kw):
        raise RuntimeError("detach is down")
    monkeypatch.setattr(rj, "launch_detached", boom)
    job = rj.run("publish-stable", version="2026.11.21.1", job_id="publish-stable-t2")
    assert job["state"] == "done" and job["error"] is None
    assert job["desktop_local"]["state"] == "failed"
    assert "detach is down" in job["desktop_local"]["error"]


def test_failed_publish_does_not_touch_the_desktop(env, monkeypatch):
    monkeypatch.setattr(rj, "check_gates", lambda: {})
    monkeypatch.setattr(rj, "_run_cli", lambda args, timeout=1800: {
        "rc": 2, "result": {"error": "nope"}, "stderr": ""})
    monkeypatch.setattr(rj, "launch_detached", lambda *a, **k: pytest.fail("launched"))
    job = rj.run("publish-stable", version="2026.11.21.1", job_id="publish-stable-t3")
    assert job["state"] == "failed" and "desktop_local" not in job


def test_sync_job_updates_served_dir_and_reports_to_the_publish(env, monkeypatch):
    dest = served(env)
    put_stable("0.8.1")
    rj._write_job("publish-stable-p", {"id": "publish-stable-p", "action": "publish-stable",
                                       "state": "done", "desktop_local": {"state": "queued"}})
    monkeypatch.setattr(dl, "build_stamped", lambda sha: fake_build(env / "build", "0.8.1"))
    job = rj.run("sync-desktop", job_id="sync-desktop-s1", parent="publish-stable-p")
    assert job["state"] == "done" and job["desktop_local"]["state"] == "updated"
    assert dl.served_version(dest) == "0.8.1"
    parent = rj.read_job("publish-stable-p")
    assert parent["state"] == "done"
    assert parent["desktop_local"] == {"job": "sync-desktop-s1", "state": "updated",
                                       "from": "0.6.6", "to": "0.8.1", "served": "0.8.1",
                                       "stable": "0.8.1"}


def test_sync_job_failure_is_recorded_and_the_publish_stays_done(env, monkeypatch):
    dest = served(env)
    put_stable("0.8.1")
    rj._write_job("publish-stable-p", {"id": "publish-stable-p", "action": "publish-stable",
                                       "state": "done"})

    def broken(sha):
        raise dl.SyncError("desktop build failed: publish_desktop.sh rc=1: /root/x/y.sh: boom")  # install-path-ok: redaction canary under an OS home dir, not an install path
    monkeypatch.setattr(dl, "build_stamped", broken)
    job = rj.run("sync-desktop", job_id="sync-desktop-s2", parent="publish-stable-p")
    assert job["state"] == "failed" and "boom" in job["error"]
    parent = rj.read_job("publish-stable-p")
    assert parent["state"] == "done" and parent["desktop_local"]["state"] == "failed"
    assert dl.served_version(dest) == "0.6.6"
    shown = nrr._explain_job(parent)
    assert "NOT updated" in shown["desktop_summary"]
    assert "/root/" not in json.dumps(shown)  # install-path-ok: redaction canary under an OS home dir, not an install path


def test_sync_desktop_launch_runs_on_cron_with_its_parent(env, monkeypatch):
    monkeypatch.setenv("NEO_DETACH_NO_CRON", "1")   # as inside a publish-stable job
    calls = []

    class P:
        returncode, stdout, stderr = 0, "", ""
    monkeypatch.setattr(rj.subprocess, "run", lambda argv, **kw: calls.append((argv, kw)) or P())
    r = rj.launch_detached("sync-desktop", by="a@example.org", parent="publish-stable-p")
    argv, kw = calls[0]
    assert argv[argv.index("--parent") + 1] == "publish-stable-p"
    assert "sync-desktop" in argv
    assert "NEO_DETACH_NO_CRON" not in kw["env"]
    assert kw["env"]["NEO_DESKTOP_STATIC_DIR"].endswith("static/desktop")
    assert rj.read_job(r["job"])["parent"] == "publish-stable-p"


# ------------------------------------------------------------ the API

@pytest.fixture()
def api(env, monkeypatch):
    state = {"enabled": True, "key": True, "role": "super_admin", "launched": []}
    monkeypatch.setattr(rj, "publisher_enabled", lambda: state["enabled"])
    monkeypatch.setattr(rj, "signing_key_entry", lambda: {"id": 1} if state["key"] else None)

    def fake_super(request):
        if state["role"] != "super_admin":
            return None, JSONResponse({"error": "super_admin_required"}, status_code=403)
        return {"email": "admin@example.org"}, None
    monkeypatch.setattr(nrr, "_require_super", fake_super)

    def fake_launch(action, *, sha=None, version=None, by="", via=None, parent=None):
        if state.get("busy"):
            raise rj.AlreadyRunning("sync-desktop-busy", action)
        state["launched"].append((action, by))
        return {"job": "sync-desktop-j", "state": "queued"}
    monkeypatch.setattr(rj, "launch_detached", fake_launch)
    monkeypatch.setattr(nrr, "_safe_release_state", lambda ch: {})
    app = FastAPI()
    nrr.register_router(app)
    state["client"] = TestClient(app)
    return state


def test_sync_desktop_is_super_admin_only(api):
    api["role"] = "member"
    r = api["client"].post("/api/neo/releases/sync-desktop")
    assert r.status_code == 403 and not api["launched"]


def test_sync_desktop_launches_for_a_super_admin(api):
    r = api["client"].post("/api/neo/releases/sync-desktop")
    assert r.status_code == 202 and r.json() == {"job": "sync-desktop-j", "state": "queued"}
    assert api["launched"] == [("sync-desktop", "admin@example.org")]


def test_sync_desktop_refused_unless_publisher_ready(api):
    api["enabled"] = False
    r = api["client"].post("/api/neo/releases/sync-desktop")
    assert r.status_code == 409 and r.json()["error"] == "publisher_disabled"
    assert not api["launched"]


def test_sync_desktop_refuses_a_second_concurrent_run(api):
    api["busy"] = True
    r = api["client"].post("/api/neo/releases/sync-desktop")
    assert r.status_code == 409 and r.json()["error"] == "already_running"
    assert "desktop app update" in r.json()["detail"]


def test_status_reports_served_vs_stable(api, env):
    served(env)
    put_stable("0.8.1")
    d = api["client"].get("/api/neo/releases").json()["desktop"]
    assert d["served"] == "0.6.6" and d["stable"] == "0.8.1"
    assert d["differs"] is True and d["update_available"] is True
    assert d["last_sync"] is None


def test_status_when_in_step_and_shows_the_last_sync(api, env):
    served(env, "0.8.1")
    put_stable("0.8.1")
    rj._write_job("sync-desktop-20261121T010101Z-1", {
        "id": "sync-desktop-20261121T010101Z-1", "action": "sync-desktop", "state": "done",
        "desktop_local": {"state": "updated", "from": "0.6.6", "to": "0.8.1"}})
    d = api["client"].get("/api/neo/releases").json()["desktop"]
    assert d["differs"] is False and d["update_available"] is False
    assert d["last_sync"]["desktop_summary"] == \
        "Desktop app on this server updated 0.6.6 -> 0.8.1."


# ------------------------------------------------------------ promotions
# Avery: the 0.8 update reached the Macs only after a manual sync,
# "not after the last promotion". A promotion that ships a newer desktop app
# now moves this server's served copy too, built from the PROMOTED commit.

def test_sync_from_a_promoted_commit_builds_that_commit(env, monkeypatch):
    dest = served(env, "0.8.0")
    put_stable("0.8.0")                       # stable lags: the promotion leads
    monkeypatch.setattr(dl, "desktop_version_at", lambda sha: "0.8.3")
    built = []
    monkeypatch.setattr(dl, "build_stamped",
                        lambda sha: built.append(sha) or fake_build(env / "build", "0.8.3"))
    r = dl.sync(sha="b" * 40)
    assert built == ["b" * 40], "built from the promoted commit, not stable's"
    assert r["state"] == "updated" and r["source"] == "promotion"
    assert dl.served_version(dest) == "0.8.3"
    # Stable is now BEHIND what is served: that is not a warning, and the
    # stable button never downgrades it.
    st = dl.status()
    assert st["ahead"] is True and st["update_available"] is False
    monkeypatch.setattr(dl, "build_stamped", lambda sha: pytest.fail("downgrade"))
    assert dl.sync()["reason"] == "not_newer"


def test_sync_job_passes_the_promoted_sha(env, monkeypatch):
    served(env, "0.8.0")
    seen = []
    monkeypatch.setattr(dl, "sync", lambda **kw: seen.append(kw) or {"state": "skipped"})
    rj.run("sync-desktop", sha="c" * 40, job_id="sync-desktop-p1")
    assert seen == [{"sha": "c" * 40}]


def test_sync_job_refuses_a_malformed_sha(env, monkeypatch):
    served(env, "0.8.0")
    monkeypatch.setattr(dl, "build_stamped", lambda sha: pytest.fail("built"))
    job = rj.run("sync-desktop", sha="HEAD; rm -rf /", job_id="sync-desktop-p2")
    assert job["state"] == "failed" and "bad commit sha" in job["error"]


def test_follow_promotion_queues_only_when_newer(env, monkeypatch):
    served(env, "0.8.0")
    launched = []
    monkeypatch.setattr(rj, "launch_detached",
                        lambda action, **kw: launched.append((action, kw)) or {"job": "j1"})
    monkeypatch.setattr(dl, "desktop_version_at", lambda sha: "0.8.0")
    assert dl.follow_promotion("d" * 40)["reason"] == "not_newer"
    assert launched == [], "an ordinary promotion must not build anything"
    monkeypatch.setattr(dl, "desktop_version_at", lambda sha: "0.8.3")
    r = dl.follow_promotion("d" * 40, by="a@example.org")
    assert r == {"state": "queued", "job": "j1", "to": "0.8.3", "served": "0.8.0"}
    assert launched == [("sync-desktop", {"sha": "d" * 40, "by": "a@example.org",
                                          "via": "promotion"})]


def test_follow_promotion_never_raises(env, monkeypatch):
    served(env, "0.8.0")
    monkeypatch.setattr(dl, "desktop_version_at", lambda sha: "0.8.3")

    def boom(*a, **k):
        raise RuntimeError("detach down")
    monkeypatch.setattr(rj, "launch_detached", boom)
    r = dl.follow_promotion("d" * 40)
    assert r["state"] == "failed" and "detach down" in r["error"]
    monkeypatch.setenv("NEO_RELEASE_DESKTOP", "off")
    assert dl.follow_promotion("d" * 40)["state"] == "skipped"


def test_desktop_version_at_reads_the_commit(env):
    head = __import__("subprocess").run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        capture_output=True, text=True).stdout.strip()
    want = json.loads((REPO_ROOT / "desktop" / "package.json").read_text())["version"]
    if __import__("subprocess").run(["git", "-C", str(REPO_ROOT), "diff", "--quiet", "HEAD",
                                     "--", "desktop/package.json"]).returncode != 0:
        pytest.skip("desktop/package.json has uncommitted edits")
    assert dl.desktop_version_at(head) == want
    assert dl.desktop_version_at("0" * 40) is None


def test_promotion_engine_follows_the_desktop_on_every_healthy_path():
    src = (REPO_ROOT / "tools" / "neo_promote.py").read_text()
    # single promote, combined batch, and the recovered finish
    assert src.count("_follow_desktop(") >= 4, "def + three healthy call sites"
    assert '"-m", "neo.release.desktop_local", "follow"' in src
