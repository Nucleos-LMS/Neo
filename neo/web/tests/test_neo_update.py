"""neo_update state machine: install, update, automatic rollback, pause.

Everything happens in tmp dirs with a fake SystemOps (no systemctl, no
network, no root). Artifacts are real tarballs signed with a throwaway
ed25519 key, so signature verification and unpacking are exercised for real.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("neo_update", ROOT / "neo" / "install" / "neo_update.py")
nu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nu)

ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
from cryptography.hazmat.primitives import serialization  # noqa: E402


class FakeOps:
    """Records calls; health is decided by the CURRENT release's marker file."""

    def __init__(self, layout):
        self.layout = layout
        self.calls: list[str] = []
        self.inflight = 0
        self.localmods = {"ok": True, "mods": [], "tree": None}
        self.migrations_fail = False

    def watch_requests(self):
        self.watching = True

    def secure_app_units(self):
        self.app_units_secured = True

    def stop_private_network_apps(self):
        self.net_apps_stopped = True

    def check_wide_unit_right(self):
        self.wide_right_checked = True

    def stop_units(self):
        self.calls.append("stop")

    def start_units(self):
        self.calls.append(f"start:{self.layout.current_release().name}")

    def inflight_turns(self):
        return self.inflight

    def health(self, timeout=0):
        rel = self.layout.current_release()
        bad = (rel / "BROKEN").exists()
        self.calls.append(f"health:{rel.name}:{'bad' if bad else 'ok'}")
        return (not bad, "broken release" if bad else '{"ok": true}')

    def run_migrations(self, release, manifest):
        self.calls.append(f"migrate:{release.name}")
        for m in manifest.get("migrations") or []:
            if m == "migrations/break_db.py":
                # simulate a migration that mutates the DB then the release fails
                c = sqlite3.connect(self.layout.data / "state.db")
                c.execute("UPDATE kv SET v='mutated'")
                c.commit()
                c.close()
        if self.migrations_fail:
            raise nu.UpdateError("migration boom")
        return []

    def localmods_replay(self, release):
        self.calls.append("localmods")
        return self.localmods


@pytest.fixture
def env(tmp_path, monkeypatch):
    # The shipped table is empty (every runtime path lives under NEO_DATA);
    # plant one link so the link-and-seed mechanism stays exercised.
    monkeypatch.setattr(nu, "DATA_LINKS", {"data": "data"})
    monkeypatch.setattr(nu, "DRAIN_SECS", 0)
    # Only root can read every process, so on the real /proc nothing is pruned.
    (tmp_path / "proc" / "1").mkdir(parents=True)
    monkeypatch.setattr(nu, "PROC", tmp_path / "proc")
    L = nu.Layout(str(tmp_path / "opt"), str(tmp_path / "var"), str(tmp_path / "etc"))
    L.etc.mkdir(parents=True)
    L.data.mkdir(parents=True)
    key = ed25519.Ed25519PrivateKey.generate()
    L.pubkey.write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    c = sqlite3.connect(L.data / "state.db")
    c.execute("CREATE TABLE kv (k TEXT, v TEXT)")
    c.execute("INSERT INTO kv VALUES ('x', 'original')")
    c.execute("CREATE TABLE org_kv (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT, updated_by TEXT)")
    c.commit()
    c.close()
    ops = FakeOps(L)
    up = nu.Updater(L, ops=ops, log=lambda m: None)

    def build(ver, *, broken=False, migrations=None, sign_with=None, extra=None, manifest_extra=None):
        src = tmp_path / "build" / f"neo-{ver}"
        (src / "neo" / "web").mkdir(parents=True)
        (src / "neo" / "web" / "app.py").write_text(f"VERSION = {ver!r}\n")
        (src / "data").mkdir()
        (src / "data" / "seed.txt").write_text("seed")
        if broken:
            (src / "BROKEN").write_text("1")
        for k, v in (extra or {}).items():
            (src / k).write_text(v)
        manifest = {"name": "neo", "version": ver, "migrations": migrations or [],
                    "files_sha256": {"neo/web/app.py": hashlib.sha256(
                        (src / "neo" / "web" / "app.py").read_bytes()).hexdigest()}}
        manifest.update(manifest_extra or {})
        (src / "MANIFEST.json").write_text(json.dumps(manifest))
        tar = tmp_path / "build" / f"neo-{ver}.tar.gz"
        with tarfile.open(tar, "w:gz") as tf:
            tf.add(src, arcname=f"neo-{ver}")
        sig = Path(str(tar) + ".sig")
        digest = hashlib.sha256(tar.read_bytes()).digest()
        sig.write_bytes((sign_with or key).sign(digest))
        return tar, sig

    def kv():
        c = sqlite3.connect(L.data / "state.db")
        try:
            return c.execute("SELECT v FROM kv").fetchone()[0]
        finally:
            c.close()

    def setting(k, v):
        c = sqlite3.connect(L.data / "state.db")
        c.execute("INSERT OR REPLACE INTO org_kv(key, value) VALUES (?, ?)", (k, json.dumps(v)))
        c.commit()
        c.close()

    def sign_pointer(raw: bytes) -> str:
        return base64.b64encode(key.sign(hashlib.sha256(raw).digest())).decode()

    return type("E", (), dict(L=L, ops=ops, up=up, build=staticmethod(build),
                              kv=staticmethod(kv), setting=staticmethod(setting),
                              sign_pointer=staticmethod(sign_pointer)))


def first(env, ver="2026.11.09.1"):
    tar, sig = env.build(ver)
    return env.up.install_artifact(tar, sig, first_install=True, venvs=False)


def test_first_install_flips_and_records(env):
    res = first(env)
    assert res["ok"] and env.L.current_version() == "2026.11.09.1"
    st = nu.Status(env.L).read()
    assert st["state"] == "idle" and st["last_result"]["ok"] is True
    assert st["history"][0]["result"] == "success"
    # in-tree mutable dir became a link into the data dir, seeded once
    rel = env.L.current_release()
    assert (rel / "data").is_symlink() and (env.L.data / "data" / "seed.txt").read_text() == "seed"


def test_update_success_order(env):
    first(env)
    env.ops.calls.clear()
    tar, sig = env.build("2026.11.09.2")
    res = env.up.install_artifact(tar, sig, venvs=False)
    assert res["ok"] and res["previous"] == "2026.11.09.1"
    assert env.L.current_version() == "2026.11.09.2"
    assert env.ops.calls == ["stop", "migrate:2026.11.09.2", "start:2026.11.09.2",
                             "health:2026.11.09.2:ok"]
    assert nu.Status(env.L).read()["previous_version"] == "2026.11.09.1"
    assert env.ops.app_units_secured        # by the update itself, not an hour later


def test_broken_release_rolls_back_and_restores_db(env):
    first(env)
    tar, sig = env.build("2026.11.09.3", broken=True, migrations=["migrations/break_db.py"])
    env.ops.calls.clear()
    res = env.up.install_artifact(tar, sig, venvs=False)
    assert res["ok"] is False and res["rolled_back"] is True
    assert env.L.current_version() == "2026.11.09.1"          # flipped back
    assert env.kv() == "original"                             # snapshot restored
    assert env.ops.calls[-2:] == ["start:2026.11.09.1", "health:2026.11.09.1:ok"]
    st = nu.Status(env.L).read()
    assert st["state"] == "idle" and st["last_result"]["ok"] is False
    assert st["history"][0] == {**st["history"][0], "version": "2026.11.09.3",
                                "result": "rolled_back", "rolled_back": True}
    assert "broken release" in st["history"][0]["error"]


def test_migration_failure_rolls_back(env):
    first(env)
    env.ops.migrations_fail = True
    tar, sig = env.build("2026.11.09.2")
    res = env.up.install_artifact(tar, sig, venvs=False)
    assert res["rolled_back"] and env.L.current_version() == "2026.11.09.1"
    assert "migration boom" in res["error"]


def test_rollback_that_is_also_unhealthy_reports_failed(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True)
    monkeypatch.setattr(env.ops, "health", lambda timeout=0: (False, "everything down"))
    with pytest.raises(nu.UpdateError, match="ROLLBACK ALSO UNHEALTHY"):
        env.up.install_artifact(tar, sig, venvs=False)
    assert nu.Status(env.L).read()["state"] == "failed"


def test_bad_signature_refused_before_touching_anything(env):
    first(env)
    other = ed25519.Ed25519PrivateKey.generate()
    tar, sig = env.build("2026.11.09.2", sign_with=other)
    env.ops.calls.clear()
    with pytest.raises(nu.UpdateError, match="signature verification FAILED"):
        env.up.install_artifact(tar, sig, venvs=False)
    assert env.ops.calls == [] and not (env.L.releases / "2026.11.09.2").exists()
    assert env.L.current_version() == "2026.11.09.1"


def test_tampered_tarball_refused(env):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    tar.write_bytes(tar.read_bytes() + b"\0")
    with pytest.raises(nu.UpdateError, match="signature"):
        env.up.install_artifact(tar, sig, venvs=False)


def test_path_traversal_refused(env, tmp_path):
    first(env)
    tar = tmp_path / "evil.tar.gz"
    payload = tmp_path / "p.txt"
    payload.write_text("x")
    with tarfile.open(tar, "w:gz") as tf:
        tf.add(payload, arcname="neo-9/../../etc/evil")
    with pytest.raises(nu.UpdateError, match="unsafe path|one top dir"):
        nu.unpack(tar, env.L)


@pytest.mark.parametrize("kind,target", [
    (tarfile.SYMTYPE, "/etc/passwd"),
    (tarfile.SYMTYPE, "../../outside"),
    (tarfile.LNKTYPE, "/etc/shadow"),
    (tarfile.LNKTYPE, "neo-9/../../x"),
])
def test_escaping_link_refused_on_every_python(env, tmp_path, monkeypatch, kind, target):
    """The pre-3.12 extractall fallback has no link filter, so
    the link check must run before extraction regardless of the filter."""
    first(env)
    tar = tmp_path / "links.tar.gz"
    with tarfile.open(tar, "w:gz") as tf:
        d = tarfile.TarInfo("neo-9"); d.type = tarfile.DIRTYPE
        tf.addfile(d)
        ln = tarfile.TarInfo("neo-9/evil"); ln.type = kind; ln.linkname = target
        tf.addfile(ln)
    # Simulate python < 3.12: extractall has no filter= keyword.
    real = tarfile.TarFile.extractall
    def old_extractall(self, path=".", members=None, *, numeric_owner=False, **kw):
        if "filter" in kw:
            raise TypeError("unexpected keyword argument 'filter'")
        return real(self, path, members, numeric_owner=numeric_owner)
    monkeypatch.setattr(tarfile.TarFile, "extractall", old_extractall)
    with pytest.raises(nu.UpdateError, match="link escapes"):
        nu.unpack(tar, env.L)


def test_internal_relative_symlink_still_allowed_past_link_check(env, tmp_path):
    """The check is narrow: a link that stays inside the tree is not refused by
    it (the manifest check fails later instead, which is fine)."""
    first(env)
    tar = tmp_path / "ok.tar.gz"
    with tarfile.open(tar, "w:gz") as tf:
        d = tarfile.TarInfo("neo-9"); d.type = tarfile.DIRTYPE
        tf.addfile(d)
        ln = tarfile.TarInfo("neo-9/a"); ln.type = tarfile.SYMTYPE; ln.linkname = "b"
        tf.addfile(ln)
    with pytest.raises(nu.UpdateError) as ei:
        nu.unpack(tar, env.L)
    assert "link escapes" not in str(ei.value)


def test_localmods_conflict_pauses_without_flip(env):
    first(env)
    env.setting("allow_neo_mods", True)
    env.ops.localmods = {"ok": False, "mods": [{"name": "my-tweak", "state": "conflict"}]}
    tar, sig = env.build("2026.11.09.2")
    env.ops.calls.clear()
    with pytest.raises(nu.Paused, match="my-tweak"):
        env.up.install_artifact(tar, sig, venvs=False)
    assert env.ops.calls == ["localmods"]                     # never stopped/flipped
    assert env.L.current_version() == "2026.11.09.1"
    st = nu.Status(env.L).read()
    assert st["state"] == "paused" and "my-tweak" in st["paused_reason"]


def test_a_paused_update_still_says_why_when_its_release_is_in_use(env, tmp_path):
    first(env)
    env.setting("allow_neo_mods", True)
    env.ops.localmods = {"ok": False, "mods": [{"name": "my-tweak", "state": "conflict"}]}
    pkg = env.build("2026.11.09.2")
    with pytest.raises(nu.Paused) as why:
        env.up.install_artifact(*pkg, venvs=False)
    proc = tmp_path / "proc" / "4242"
    proc.mkdir()
    (proc / "cmdline").write_text(str(env.L.releases / "2026.11.09.2"))
    for _ in range(2):                                        # and it stays so
        with pytest.raises(nu.Paused) as e:
            env.up.install_artifact(*pkg, venvs=False)
        said = nu.user_message(err=e.value, current="2026.11.09.1")
        assert "my-tweak" in said and "process 4242" in said and "Nothing was changed" in said
        st = nu.Status(env.L).read()
        assert st["state"] == "paused" and st["paused_reason"] == str(why.value)
        assert st["available_version"] == "2026.11.09.2"
        assert [h["result"] for h in st["history"]] == ["paused", "success"]
    # an update that was paused before something else happened is not "paused" now
    env.up.status.record("2026.11.09.1+local.1", "success")
    with pytest.raises(nu.UpdateError) as e:
        env.up.install_artifact(*pkg, venvs=False)
    assert e.value.kind == "in-use" and not isinstance(e.value, nu.Paused)


def test_localmods_skipped_when_setting_off(env):
    first(env)
    env.ops.localmods = {"ok": False, "mods": []}
    tar, sig = env.build("2026.11.09.2")
    assert env.up.install_artifact(tar, sig, venvs=False)["ok"]
    assert "localmods" not in env.ops.calls


def test_keeps_last_three_releases(env):
    first(env, "2026.11.09.1")
    for n in (2, 3, 4, 5):
        tar, sig = env.build(f"2026.11.09.{n}")
        assert env.up.install_artifact(tar, sig, venvs=False)["ok"]
    left = sorted(p.name for p in env.L.releases.iterdir() if not p.name.startswith("."))
    assert left == ["2026.11.09.3", "2026.11.09.4", "2026.11.09.5"]
    assert env.L.current_version() == "2026.11.09.5"


def test_data_survives_update_and_rollback(env):
    first(env)
    (env.L.current_release() / "data" / "user.txt").write_text("mine")
    tar, sig = env.build("2026.11.09.2", broken=True)
    env.up.install_artifact(tar, sig, venvs=False)
    assert (env.L.current_release() / "data" / "user.txt").read_text() == "mine"
    tar, sig = env.build("2026.11.09.4")
    env.up.install_artifact(tar, sig, venvs=False)
    assert (env.L.current_release() / "data" / "user.txt").read_text() == "mine"


def test_min_upgrade_from_enforced(env):
    first(env, "2026.11.09.1")
    tar, sig = env.build("2026.12.01.1", manifest_extra={"min_upgrade_from": "2026.11.20.1"})
    env.ops.calls.clear()
    with pytest.raises(nu.UpdateError, match="requires upgrading from"):
        env.up.install_artifact(tar, sig, venvs=False)
    assert env.ops.calls == [] and env.L.current_version() == "2026.11.09.1"
    assert not (env.L.releases / "2026.12.01.1").exists()


def test_concurrent_update_refused(env):
    first(env)
    import fcntl, os
    fd = os.open(env.L.lock_file, os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        tar, sig = env.build("2026.11.09.2")
        with pytest.raises(nu.UpdateError, match="already running"):
            env.up.install_artifact(tar, sig, venvs=False)
    finally:
        os.close(fd)


def test_no_current_requires_first_install(env):
    tar, sig = env.build("2026.11.09.1")
    with pytest.raises(nu.UpdateError, match="first-install"):
        env.up.install_artifact(tar, sig, venvs=False)


def test_feed_auto_respects_mode_and_window(env, tmp_path, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    feed = tmp_path / "feed"
    (feed / "v1" / "channels").mkdir(parents=True)
    body = json.dumps({"version": "2026.11.09.2", "url": str(tar),
                       "sha256": nu.sha256_file(tar)}).encode()
    (feed / "v1" / "channels" / "stable.json").write_bytes(body)
    (feed / "v1" / "channels" / "stable.json.sig").write_text(env.sign_pointer(body))
    monkeypatch.setenv("NEO_FEED_URL", feed.as_uri())
    monkeypatch.setattr(nu.Updater, "download", lambda self, p: (tar, sig))
    # manual (default): auto only checks
    res = env.up.run_feed_update(honour_settings=True)
    assert res["action"] == "checked" and res["available"] == "2026.11.09.2"
    assert env.L.current_version() == "2026.11.09.1"
    # auto but outside the window: nothing
    env.setting("update_mode", "auto")
    monkeypatch.setattr(nu, "in_window", lambda w, now=None: False)
    assert env.up.run_feed_update(honour_settings=True)["action"] == "outside-window"
    # install-now ignores mode/window
    res = env.up.run_feed_update(honour_settings=False)
    assert res["ok"] and env.L.current_version() == "2026.11.09.2"
    assert env.up.run_feed_update(honour_settings=False)["action"] == "up-to-date"


def test_feed_pointer_signature_checked(env, tmp_path, monkeypatch):
    first(env)
    feed = tmp_path / "feed"
    (feed / "v1" / "channels").mkdir(parents=True)
    (feed / "v1" / "channels" / "stable.json").write_text('{"version": "2026.11.09.9", "url": "x"}')
    (feed / "v1" / "channels" / "stable.json.sig").write_text("00" * 64)
    monkeypatch.setenv("NEO_FEED_URL", feed.as_uri())
    with pytest.raises(nu.UpdateError, match="signature"):
        env.up.check_feed()


def test_in_window_wraps_midnight():
    import datetime as dt
    t = lambda h, m=0: dt.datetime(2026, 11, 9, h, m)
    assert nu.in_window("02:00-05:00", t(3))
    assert not nu.in_window("02:00-05:00", t(5))
    assert nu.in_window("23:00-01:00", t(0, 30))
    assert not nu.in_window("23:00-01:00", t(12))
    assert nu.in_window("", t(12))


def test_version_ordering():
    k = nu.version_key
    assert k("2026.11.09.10") > k("2026.11.09.9") > k("2026.11.09.1")
    assert k("2026.12.01.1") > k("2026.11.30.99")


def test_request_install_as_non_root(env):
    res = nu.request_install(env.L, by="admin@example.com")
    assert res["requested"] and json.loads(env.L.request_file.read_text())["by"] == "admin@example.com"
    assert nu.Status(env.L).read()["state"] == "requested"


def test_snapshot_restore_roundtrip(env):
    snap = nu.snapshot_dbs(env.L, "t")
    c = sqlite3.connect(env.L.data / "state.db")
    c.execute("UPDATE kv SET v='changed'")
    c.commit()
    c.close()
    assert nu.restore_snapshot(env.L, snap) == ["state.db"]
    assert env.kv() == "original"


@pytest.mark.parametrize("harm", ["cut short", "one byte", "gone", "empty index", "no index"])
def test_damaged_snapshot_is_never_put_back(env, harm):
    """Not even the copies before the damaged one: the state is one set."""
    shutil.copy(env.L.data / "state.db", env.L.data / "zz.db")
    snap = nu.snapshot_dbs(env.L, "t")
    index = json.loads((snap / "index.json").read_text())
    assert list(index) == ["state.db", "zz.db"]
    copy = snap / index["zz.db"]["file"]
    if harm == "cut short":
        os.truncate(copy, copy.stat().st_size // 2)
    elif harm == "one byte":
        raw = bytearray(copy.read_bytes())
        raw[-1] ^= 1
        copy.write_bytes(raw)
    elif harm == "gone":
        copy.unlink()
    elif harm == "empty index":
        os.truncate(snap / "index.json", 0)
    else:
        (snap / "index.json").unlink()
    c = sqlite3.connect(env.L.data / "state.db")
    c.execute("UPDATE kv SET v='changed'")
    c.commit()
    c.close()
    before = {n: (env.L.data / n).read_bytes() for n in index}
    with pytest.raises(nu.UpdateError, match="damaged, so nothing was put back"):
        nu.restore_snapshot(env.L, snap)
    assert {n: (env.L.data / n).read_bytes() for n in index} == before


def test_snapshot_of_an_older_updater_is_still_put_back(env):
    snap = nu.snapshot_dbs(env.L, "t")
    index = json.loads((snap / "index.json").read_text())
    for meta in index.values():
        del meta["size"], meta["sha256"]
    (snap / "index.json").write_text(json.dumps(index))
    assert nu.restore_snapshot(env.L, snap) == ["state.db"]


def test_journal_is_on_disk_only_after_what_it_tells_of(env, monkeypatch):
    env.L.journal_file.parent.mkdir(parents=True, exist_ok=True)
    seen = []
    fsync, replace = os.fsync, os.replace
    monkeypatch.setattr(os, "sync", lambda: seen.append("sync"))
    monkeypatch.setattr(os, "fsync", lambda fd: (seen.append(os.readlink(f"/proc/self/fd/{fd}")), fsync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda a, b: (seen.append("replace"), replace(a, b))[1])
    env.up._journal("activated")
    root = env.L.journal_file.parent.resolve()
    assert seen == ["sync", str(root / "update-journal.tmp"), "replace", str(root)]


def test_service_user_code_never_gets_the_terminal_of_root(env, monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.append(kw))
    ops = nu.SystemOps(env.L)
    ops.as_service_user(["true"], timeout=5)
    ops.as_service_user(["true"], timeout=5, input="x")
    assert seen[0]["stdin"] == subprocess.DEVNULL and "stdin" not in seen[1]


class _FakeSystemd:
    """subprocess.run stand-in modelling StartLimitBurst: once a unit is
    'failed', `start` is refused until `reset-failed` clears it."""

    def __init__(self):
        self.failed = {"neo-web.service"}
        self.calls = []

    def __call__(self, cmd, **kw):
        import subprocess as sp
        self.calls.append(cmd[1:])
        verb, unit = cmd[1], cmd[-1]
        rc, out = 0, ""
        if verb == "reset-failed":
            self.failed.discard(unit)
        elif verb == "start" and unit in self.failed:
            rc, out = 1, "Start request repeated too quickly."
        elif verb == "is-failed":
            out = "failed\n" if unit in self.failed else "active\n"
        return sp.CompletedProcess(cmd, rc, stdout=out, stderr="")


def test_start_units_clears_start_limit_so_rollback_can_start(tmp_path, monkeypatch):
    # Droplet proof: a crash-looping release tripped the start
    # limit and the rollback's own `systemctl start` was refused.
    fake = _FakeSystemd()
    monkeypatch.setattr(nu.subprocess, "run", fake)
    nu.SystemOps(nu.Layout(tmp_path, tmp_path / "d", tmp_path / "e")).start_units()
    assert ["reset-failed", "neo-web.service"] in fake.calls
    assert fake.calls.index(["reset-failed", "neo-web.service"]) < fake.calls.index(["start", "neo-web.service"])


def test_health_fails_fast_when_systemd_gave_up(tmp_path, monkeypatch):
    fake = _FakeSystemd()
    monkeypatch.setattr(nu.subprocess, "run", fake)
    monkeypatch.setattr(nu, "HEALTH_URL", "http://127.0.0.1:9/healthz")  # refused, no network
    t0 = __import__("time").monotonic()
    ok, why = nu.SystemOps(nu.Layout(tmp_path, tmp_path / "d", tmp_path / "e")).health(timeout=60)
    assert not ok and "neo-web failed" in why
    assert __import__("time").monotonic() - t0 < 15


# --- integration: updater <-> C's FeedClient (neo-distribution) ---

class FakeClient:
    """Stands in for an ENROLLED neo_feed_client.FeedClient."""

    def __init__(self, tar=None, sig=None, pointer=None, signer=None):
        self.calls: list[tuple] = []
        self.tar, self.sig, self.pointer = tar, sig, pointer or {}
        self.signer = signer

    def status(self):
        return {"enrolled": True}

    def check(self, channel=None):
        self.calls.append(("check", channel))
        raw = json.dumps(self.pointer).encode()
        psig = self.signer(raw) if self.signer else None
        return {"pointer": dict(self.pointer), "raw": raw, "pointer_sig": psig}

    def download(self, url, dest):
        self.calls.append(("download", url))
        Path(dest).write_bytes(self.tar.read_bytes())
        Path(str(dest) + ".sig").write_bytes(self.sig.read_bytes())
        return Path(dest)

    def report(self, version, health, update_result=None):
        self.calls.append(("report", version, health, update_result))
        return True


def test_feed_client_constructs_with_the_real_signature(env):
    """Regression: the updater called FeedClient(data_dir=...) — a TypeError
    the old bare except swallowed, so an enrolled box silently fell back to
    UNSIGNED fetches the publisher refuses. Not enrolled -> None, no raise."""
    assert env.up._feed_client() is None
    fc = pytest.importorskip("neo.core.neo_feed_client")
    d = env.L.data / "feed-client"
    d.mkdir()
    (d / "instance.json").write_text(json.dumps({"instance_id": "i1", "feed_url": "https://p.test/f"}))
    (d / "instance.key").write_bytes(b"x")
    client = env.up._feed_client()
    assert isinstance(client, fc.FeedClient) and client.dir == d


def test_enrolled_feed_update_uses_signed_client_for_pointer_and_artifact(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    client = FakeClient(tar, sig, {"version": "2026.11.09.2", "sha256": nu.sha256_file(tar),
                                   "url": "/api/neo/feed/v1/artifacts/neo-2026.11.09.2.tar.gz"},
                        signer=env.sign_pointer)
    monkeypatch.setenv("NEO_FEED_URL", "https://pub.test/api/neo/feed")
    monkeypatch.setattr(nu.Updater, "_feed_client", lambda self: client)
    monkeypatch.setattr(nu, "_fetch", lambda *a, **k: pytest.fail("unsigned fetch on an enrolled box"))
    res = env.up.run_feed_update(honour_settings=False)
    assert res["ok"] and env.L.current_version() == "2026.11.09.2"
    assert [c[0] for c in client.calls] == ["check", "download"]


def test_report_result_is_off_by_default_and_maps_outcomes(env, monkeypatch):
    first(env)
    client = FakeClient()
    monkeypatch.setattr(nu.Updater, "_feed_client", lambda self: client)
    assert env.up.report_result({"ok": True}) is False          # share_usage_stats default off
    assert client.calls == []
    env.setting("share_usage_stats", True)
    assert env.up.report_result({"ok": True, "action": "up-to-date"}) is False
    assert env.up.report_result({"ok": True}) is True
    assert env.up.report_result({"ok": False, "rolled_back": True}) is True
    assert env.up.report_result({"ok": False, "paused": True}) is True
    assert [c[2:] for c in client.calls] == [("ok", "success"), ("degraded", "rolled_back"),
                                             ("ok", "paused_conflict")]


def test_downgrade_to_older_signed_release_refused(env):
    first(env, "2026.11.09.5")
    tar, sig = env.build("2026.11.09.2")  # validly signed, but older
    env.ops.calls.clear()
    with pytest.raises(nu.UpdateError, match="refusing downgrade"):
        env.up.install_artifact(tar, sig, venvs=False)
    assert env.ops.calls == [] and env.L.current_version() == "2026.11.09.5"
    assert not (env.L.releases / "2026.11.09.2").exists()
    res = env.up.install_artifact(tar, sig, venvs=False, allow_downgrade=True)
    assert res["ok"] and env.L.current_version() == "2026.11.09.2"


@pytest.mark.parametrize("ver,extra,kind", [
    ("2026.11.09.2", {}, "downgrade"),
    ("2026.12.01.1", {"min_upgrade_from": "2026.11.20.1"}, "min-upgrade"),
])
def test_a_refused_package_deletes_nothing_that_was_here(env, ver, extra, kind):
    """An unused copy of that version may be the one to go back to."""
    first(env, "2026.11.09.5")
    here = env.L.releases / ver
    here.mkdir()
    (here / "MANIFEST.json").write_text(json.dumps({"version": ver}))
    (here / "mine.txt").write_text("kept")
    before = sorted(p.name for p in env.L.releases.iterdir())
    tar, sig = env.build(ver, manifest_extra=extra)
    with pytest.raises(nu.UpdateError) as e:
        env.up.install_artifact(tar, sig, venvs=False)
    assert e.value.kind == kind
    assert (here / "mine.txt").read_text() == "kept"
    assert sorted(p.name for p in env.L.releases.iterdir()) == before


def test_unsigned_feed_pointer_refused(env, tmp_path, monkeypatch):
    """A mirror/MITM that drops the .sig must not get to pick the release."""
    first(env)
    feed = tmp_path / "feed"
    (feed / "v1" / "channels").mkdir(parents=True)
    (feed / "v1" / "channels" / "stable.json").write_text('{"version": "2026.11.09.9", "url": "x"}')
    monkeypatch.setenv("NEO_FEED_URL", feed.as_uri())
    monkeypatch.setattr(nu.Updater, "download", lambda self, p: pytest.fail("downloaded"))
    with pytest.raises(nu.UpdateError, match="UNSIGNED"):
        env.up.check_feed()
    with pytest.raises(nu.UpdateError, match="UNSIGNED"):
        env.up.run_feed_update(honour_settings=False)
    assert env.L.current_version() == "2026.11.09.1"


def test_enrolled_client_unsigned_pointer_refused(env, monkeypatch):
    first(env)
    client = FakeClient(pointer={"version": "2026.11.09.9", "url": "x"})
    monkeypatch.setenv("NEO_FEED_URL", "https://pub.test/api/neo/feed")
    monkeypatch.setattr(nu.Updater, "_feed_client", lambda self: client)
    with pytest.raises(nu.UpdateError, match="UNSIGNED"):
        env.up.check_feed()


def test_shipped_release_links_nothing_into_the_tree():
    """No mutable dir lives inside the code tree: runtime state is NEO_DATA's
    by construction, so a release needs no in-tree links or env links."""
    assert nu.DATA_LINKS == {} and nu.ENV_LINKS == ()


def test_install_now_without_feed_says_so_not_up_to_date(env, monkeypatch):
    monkeypatch.delenv("NEO_FEED_URL", raising=False)
    first(env)
    res = env.up.run_feed_update(honour_settings=False)
    assert res["ok"] is False and res["action"] == "no-feed"
    assert "--artifact" in res["error"]
    # the hourly timer path stays quiet
    assert env.up.run_feed_update(honour_settings=True)["action"] != "no-feed"
    assert env.L.current_version() == "2026.11.09.1"


@pytest.mark.parametrize("over,said", [({"channel": "beta"}, "channel 'beta'"),
                                       ({"expires_at": 1}, "expired")])
def test_a_signed_pointer_for_another_channel_or_time_is_refused(env, tmp_path, monkeypatch, over, said):
    """The signature says who wrote it, not that it answers this question."""
    first(env)
    d = tmp_path / "feed" / "v1" / "channels"
    d.mkdir(parents=True)
    monkeypatch.setenv("NEO_FEED_URL", (tmp_path / "feed").as_uri())

    def serve(**kw):
        raw = json.dumps({"version": "2026.11.09.9", "url": "x", "channel": "stable",
                          "expires_at": 4102444800, **kw}).encode()
        (d / "stable.json").write_bytes(raw)
        (d / "stable.json.sig").write_text(env.sign_pointer(raw))
    serve()
    assert env.up.check_feed()["version"] == "2026.11.09.9"
    serve(**over)
    with pytest.raises(nu.UpdateError, match=said):
        env.up.check_feed()
    assert nu.Status(env.L).read()["available_version"] is None   # not offered any more
