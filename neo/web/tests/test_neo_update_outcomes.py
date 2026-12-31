"""What a person is told, and what state the box is left in, for every way an
update can end: no feed, wrong key, same/older version, failed health check
(rollback), and an updater killed part way (crash journal + recovery).

Reuses the fake-ops harness from test_neo_update.py (real tarballs, real
ed25519 signatures, no systemd)."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from neo.web.tests.test_neo_update import ed25519, env, first, nu  # noqa: F401


REPO = Path(__file__).resolve().parents[3]


class Killed(BaseException):
    """The updater process dying (not an Exception: no rollback handler runs)."""


def _status(env):
    return nu.Status(env.L).read()


# -- refusals: nothing may change, the message says so ----------------------

def test_no_feed_message(env, monkeypatch):
    monkeypatch.delenv("NEO_FEED_URL", raising=False)
    first(env)
    res = env.up.run_feed_update(honour_settings=False)
    msg = nu.user_message(res)
    assert "No update feed is set up" in msg and "--artifact" in msg


def test_wrong_key_refused_with_plain_message(env):
    first(env)
    tar, sig = env.build("2026.11.09.2", sign_with=ed25519.Ed25519PrivateKey.generate())
    env.ops.calls.clear()
    with pytest.raises(nu.UpdateError) as ei:
        env.up.install_artifact(tar, sig, venvs=False)
    msg = nu.user_message(err=ei.value, current=env.L.current_version())
    assert "not signed by the key this Neo trusts" in msg
    assert "Nothing was changed" in msg and "2026.11.09.1" in msg
    assert env.ops.calls == [] and env.L.current_version() == "2026.11.09.1"
    assert not env.L.journal_file.exists()


def test_same_version_refused_with_plain_message(env):
    tar, sig = env.build("2026.11.09.4")
    env.up.install_artifact(tar, sig, first_install=True, venvs=False)
    env.ops.calls.clear()
    with pytest.raises(nu.UpdateError) as ei:
        env.up.install_artifact(tar, sig, venvs=False)
    assert ei.value.kind == "already-running"
    assert "already installed" in nu.user_message(err=ei.value)
    assert env.ops.calls == []
    assert env.L.current_release().name == "2026.11.09.4"  # running tree untouched


def test_older_version_refused_with_plain_message(env):
    t5, s5 = env.build("2026.11.09.5")
    env.up.install_artifact(t5, s5, first_install=True, venvs=False)
    tar, sig = env.build("2026.11.09.2")
    with pytest.raises(nu.UpdateError) as ei:
        env.up.install_artifact(tar, sig, venvs=False)
    msg = nu.user_message(err=ei.value, current="2026.11.09.5")
    assert "older than the running version" in msg and "Nothing was changed" in msg


def test_cli_refusal_prints_and_records_the_message(env, tmp_path, monkeypatch, capsys):
    first(env)
    tar, sig = env.build("2026.11.09.2", sign_with=ed25519.Ed25519PrivateKey.generate())
    monkeypatch.setenv("NEO_ROOT", str(env.L.root))
    monkeypatch.setenv("NEO_DATA", str(env.L.data))
    monkeypatch.setenv("NEO_ETC", str(env.L.etc))
    monkeypatch.setattr(nu, "Updater", lambda L, voice=None: env.up)
    rc = nu.main(["--artifact", str(tar), "--sig", str(sig), "--no-venvs"])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 2 and out["ok"] is False
    assert "not signed by the key this Neo trusts" in out["message"]
    assert _status(env)["last_message"] == out["message"]


# -- failed health check: rolled back, told so ------------------------------

def test_failed_health_check_rolls_back_and_says_so(env):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=["migrations/break_db.py"])
    res = env.up.install_artifact(tar, sig, venvs=False)
    assert res["rolled_back"] and env.kv() == "original"
    assert "failed its health check" in res["message"]
    assert "went back to 2026.11.09.1" in res["message"] and "data was restored" in res["message"]
    assert _status(env)["last_message"] == res["message"]
    assert not env.L.journal_file.exists()           # a finished rollback leaves no journal


def test_success_clears_journal_and_says_so(env):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    res = env.up.install_artifact(tar, sig, venvs=False)
    assert res["ok"] and "Updated to 2026.11.09.2" in res["message"]
    assert not env.L.journal_file.exists()


# -- interrupted updates ----------------------------------------------------

def test_recover_is_a_noop_without_a_journal(env):
    first(env)
    assert env.up.recover_interrupted() == {"ok": True, "action": "none"}


def test_killed_while_stopping_units_restarts_old_release(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    monkeypatch.setattr(env.ops, "stop_units", lambda: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        env.up.install_artifact(tar, sig, venvs=False)
    assert json.loads(env.L.journal_file.read_text())["stage"] == "stopped"
    monkeypatch.undo()
    env.ops.calls.clear()
    res = env.up.recover_interrupted()
    assert not res["ok"] and res["action"] == "recovered" and "needs_person" not in res
    assert "interrupted before anything changed" in res["message"]
    assert env.ops.calls[0] == "start:2026.11.09.1"
    assert env.L.current_version() == "2026.11.09.1" and not env.L.journal_file.exists()


def test_killed_mid_migration_restores_db_and_old_release(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2", migrations=["migrations/break_db.py"])
    real = env.ops.run_migrations

    def die_after_migrating(release, manifest):
        real(release, manifest)          # mutates the DB
        raise Killed()

    monkeypatch.setattr(env.ops, "run_migrations", die_after_migrating)
    with pytest.raises(Killed):
        env.up.install_artifact(tar, sig, venvs=False)
    assert env.kv() == "mutated"                         # the half-done state
    assert json.loads(env.L.journal_file.read_text())["stage"] == "snapshotted"
    monkeypatch.undo()
    res = env.up.recover_interrupted()
    assert res["rolled_back"] and "went back to 2026.11.09.1" in res["message"]
    assert env.kv() == "original" and env.L.current_version() == "2026.11.09.1"
    assert not env.L.journal_file.exists()
    assert _status(env)["state"] == "idle"


def test_killed_after_flip_keeps_a_healthy_new_release(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    monkeypatch.setattr(env.ops, "start_units", lambda: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        env.up.install_artifact(tar, sig, venvs=False)
    assert env.L.current_version() == "2026.11.09.2"
    assert json.loads(env.L.journal_file.read_text())["stage"] == "activated"
    monkeypatch.undo()
    res = env.up.recover_interrupted()
    assert res["ok"] and "Neo is healthy on 2026.11.09.2" in res["message"]
    assert env.L.current_version() == "2026.11.09.2" and not env.L.journal_file.exists()
    assert _status(env)["last_result"]["ok"] is True


def test_power_cut_after_flip_to_a_broken_release_starts_the_old_neo(env, monkeypatch):
    """A power cut keeps the journal (it is fsynced) and may empty a file nobody
    flushed, as a staging server did to the backup's index."""
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True)
    flushed = []
    monkeypatch.setattr(os, "sync", lambda: flushed.extend(env.L.snapshots.glob("*/index.json")))
    monkeypatch.setattr(env.ops, "start_units", lambda: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        env.up.install_artifact(tar, sig, venvs=False)
    monkeypatch.undo()
    index = nu.Path(json.loads(env.L.journal_file.read_text())["snap"]) / "index.json"
    if index not in flushed:
        os.truncate(index, 0)
    env.ops.calls.clear()
    res = env.up.recover_interrupted()
    assert res["rolled_back"] and env.kv() == "original"
    assert "start:2026.11.09.1" in env.ops.calls


def test_killed_after_flip_to_a_broken_release_rolls_back(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=["migrations/break_db.py"])
    monkeypatch.setattr(env.ops, "start_units", lambda: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        env.up.install_artifact(tar, sig, venvs=False)
    monkeypatch.undo()
    res = env.up.recover_interrupted()
    assert res["rolled_back"] and env.kv() == "original"
    assert env.L.current_version() == "2026.11.09.1"


def test_next_install_recovers_first(env, monkeypatch):
    """A new install never starts on top of a half-finished one."""
    first(env)
    tar, sig = env.build("2026.11.09.2", migrations=["migrations/break_db.py"])
    real = env.ops.run_migrations
    monkeypatch.setattr(env.ops, "run_migrations",
                        lambda r, m: (real(r, m), (_ for _ in ()).throw(Killed()))[0])
    with pytest.raises(Killed):
        env.up.install_artifact(tar, sig, venvs=False)
    monkeypatch.undo()
    tar3, sig3 = env.build("2026.11.09.3")
    res = env.up.install_artifact(tar3, sig3, venvs=False)
    assert res["ok"] and env.kv() == "original" and env.L.current_version() == "2026.11.09.3"


def test_unreadable_journal_is_dropped_not_fatal(env):
    first(env)
    env.L.journal_file.write_text("{not json")
    assert env.up.recover_interrupted()["action"] == "none"
    assert not env.L.journal_file.exists()


def test_concurrent_updater_is_not_recovered_under(env):
    """A LIVE updater holds the lock: recovery must not touch its work."""
    first(env)
    env.up._journal("stopped", prev="x")
    with env.up.lock():
        with pytest.raises(nu.Busy):
            nu.Updater(env.L, ops=env.ops, log=lambda m: None).recover_interrupted()


# -- the package root checks is the package root installs --------------------

def test_package_swapped_after_the_check_is_not_installed(env, monkeypatch):
    """The pending folder is writable by the service user. Swapping the file
    after the signature check must change nothing."""
    first(env)
    good, sig = env.build("2026.11.09.2")
    evil, _ = env.build("2026.11.09.3", extra={"evil.txt": "x"},
                        sign_with=ed25519.Ed25519PrivateKey.generate())
    real = nu.verify_artifact

    def verify_then_swap(tarball, *a, **k):
        out = real(tarball, *a, **k)
        shutil.copyfile(evil, good)
        return out

    monkeypatch.setattr(nu, "verify_artifact", verify_then_swap)
    res = env.up.install_artifact(good, sig, venvs=False)
    assert res["ok"] and env.L.current_version() == "2026.11.09.2"
    assert not (env.L.current_release() / "evil.txt").exists()
    assert not list(env.L.releases.glob(".artifact-*"))      # private copy cleaned up


def test_private_copy_is_removed_after_a_refusal_and_after_a_kill(env):
    first(env)
    tar, sig = env.build("2026.11.09.2", sign_with=ed25519.Ed25519PrivateKey.generate())
    (env.L.releases / ".artifact-dead").mkdir()
    with pytest.raises(nu.UpdateError):
        env.up.install_artifact(tar, sig, venvs=False)
    assert not list(env.L.releases.glob(".artifact-*"))


def test_missing_package_or_pipe_is_a_plain_refusal(env, tmp_path):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    with pytest.raises(nu.UpdateError, match="cannot read"):
        env.up.install_artifact(tmp_path / "nope.tar.gz", sig, venvs=False)
    os.mkfifo(tmp_path / "neo-pipe.tar.gz")
    with pytest.raises(nu.UpdateError, match="not a regular file"):
        env.up.install_artifact(tmp_path / "neo-pipe.tar.gz", sig, venvs=False)


def test_journal_is_out_of_the_service_users_reach(env, tmp_path):
    assert env.L.journal_file.parent == env.L.root          # root-owned prefix, not the data dir
    first(env)
    rogue = tmp_path / "rogue"
    rogue.mkdir()
    env.L.journal_file.write_text(json.dumps({"stage": "snapshotted", "prev": str(rogue),
                                              "prev_ver": "x", "snap": str(rogue)}))
    env.ops.calls.clear()
    assert env.up.recover_interrupted()["ok"] is False
    assert env.L.current_version() == "2026.11.09.1" and env.ops.calls == []


def test_failed_rollback_is_not_retried_over_a_persons_repair(env, monkeypatch):
    """Both releases unhealthy: a person is needed. A later run must not put
    the old snapshot back over what they repaired."""
    first(env)
    tar, sig = env.build("2026.11.09.2")
    monkeypatch.setattr(env.ops, "health", lambda timeout=0: (False, "down"))
    with pytest.raises(nu.UpdateError, match="ROLLBACK ALSO UNHEALTHY"):
        env.up.install_artifact(tar, sig, venvs=False)
    assert not env.L.journal_file.exists()
    env.ops.calls.clear()
    assert env.up.recover_interrupted()["action"] == "none" and env.ops.calls == []


def test_killed_between_flip_and_activate_activates_before_keeping(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    real = nu.flip
    monkeypatch.setattr(nu, "flip", lambda *a: (real(*a), (_ for _ in ()).throw(Killed())))
    with pytest.raises(Killed):
        env.up.install_artifact(tar, sig, venvs=False)
    monkeypatch.setattr(nu, "flip", real)
    assert env.L.current_version() == "2026.11.09.2"
    assert env.L.vendor.resolve().name == "2026.11.09.1"      # half switched
    assert env.up.recover_interrupted()["ok"]
    assert env.L.vendor.resolve().name == "2026.11.09.2"


def test_killed_during_rollback_finishes_the_rollback(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=["migrations/break_db.py"])
    real = nu.restore_snapshot
    monkeypatch.setattr(nu, "restore_snapshot", lambda *a: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        env.up.install_artifact(tar, sig, venvs=False)
    monkeypatch.setattr(nu, "restore_snapshot", real)
    assert env.kv() == "mutated" and env.L.current_version() == "2026.11.09.1"
    assert env.up.recover_interrupted()["rolled_back"]
    assert env.kv() == "original"


def test_an_undone_migration_runs_again_in_the_next_update(env):
    """The databases went back to before it, so the list of what ran must too."""
    first(env)
    env.ops.run_migrations = nu.SystemOps(env.L, "svc").run_migrations
    listed = env.L.data / "migrations-applied.json"
    more = {"migrations": ["change.py"], "extra": {"change.py": (
        "import os, sqlite3\nc = sqlite3.connect(os.environ['NEO_DATA'] + '/state.db')\n"
        "c.execute(\"UPDATE kv SET v = 'mutated'\")\nc.commit()\n")}}
    tar, sig = env.build("2026.11.09.2", broken=True, **more)
    assert env.up.install_artifact(tar, sig, venvs=False)["rolled_back"]
    assert env.kv() == "original" and json.loads(listed.read_text()) == []
    tar, sig = env.build("2026.11.09.3", **more)
    assert env.up.install_artifact(tar, sig, venvs=False)["ok"]
    assert env.kv() == "mutated" and json.loads(listed.read_text()) == ["change.py"]


def _set_kv(env, v):
    c = sqlite3.connect(env.L.data / "state.db")
    c.execute("UPDATE kv SET v=?", (v,))
    c.commit()
    c.close()


def _no_room(*a, **k):
    raise OSError(28, "No space left on device")


@pytest.mark.parametrize("fails", ["stop", "snapshot", "journal"])
def test_a_failure_before_anything_changed_starts_neo_again(env, monkeypatch, fails):
    first(env)
    tar, sig = env.build("2026.11.09.2", migrations=["migrations/break_db.py"])
    env.ops.calls.clear()
    if fails == "stop":
        monkeypatch.setattr(env.ops, "stop_units", _no_room)
    elif fails == "snapshot":
        os.mkfifo(env.L.data / "junk.db-wal")
        (env.L.data / "junk.db").touch()    # there, and cannot be copied
    else:
        real = env.up._journal
        monkeypatch.setattr(env.up, "_journal", lambda stage, **f: _no_room() if stage == "snapshotted"
                            else real(stage, **f))
    with pytest.raises(nu.UpdateError):
        env.up.install_artifact(tar, sig, venvs=False)
    assert env.ops.calls[-2:] == ["start:2026.11.09.1", "health:2026.11.09.1:ok"]
    assert env.kv() == "original" and not env.L.journal_file.exists()
    st = _status(env)
    assert st["state"] == "idle" and st["last_result"]["result"] == "failed"


def test_a_failure_before_anything_changed_says_when_neo_did_not_start(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    monkeypatch.setattr(nu, "snapshot_dbs", _no_room)
    monkeypatch.setattr(env.ops, "start_units", _no_room)
    with pytest.raises(nu.UpdateError, match="did not start again") as e:
        env.up.install_artifact(tar, sig, venvs=False)
    said = nu.user_message(err=e.value, current="2026.11.09.1")
    assert "did not come back healthy" in said and "still running" not in said
    assert _status(env)["state"] == "failed"
    monkeypatch.undo()
    _set_kv(env, "written since")
    env.ops.calls.clear()
    assert "started again on 2026.11.09.1" in env.up.recover_interrupted()["message"]
    assert env.ops.calls[0] == "start:2026.11.09.1" and env.kv() == "written since"


@pytest.mark.parametrize("migrations", [[], ["migrations/break_db.py"]])
def test_a_damaged_backup_stops_neo_only_when_the_data_changed(env, monkeypatch, migrations):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=migrations)
    real = nu.snapshot_dbs

    def damaged(*a):
        snap = real(*a)
        os.truncate(snap / "index.json", 0)
        return snap
    monkeypatch.setattr(nu, "snapshot_dbs", damaged)
    env.ops.calls.clear()
    if migrations:
        with pytest.raises(nu.UpdateError, match="Neo is stopped and its data was NOT put back") as e:
            env.up.install_artifact(tar, sig, venvs=False)
        assert "start:2026.11.09.1" not in env.ops.calls and env.kv() == "mutated"
        said = nu.user_message(err=e.value, current="2026.11.09.1")
        assert "/snapshots/" in said and "systemctl start" not in said and "still running" not in said
    else:
        res = env.up.install_artifact(tar, sig, venvs=False)
        assert res["rolled_back"] and env.ops.calls[-1] == "health:2026.11.09.1:ok"
        assert "data was left as it is" in res["message"] and "restored" not in res["message"]


def test_a_backup_put_back_once_is_not_put_back_over_newer_work(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=["migrations/break_db.py"])
    real = env.ops.health

    def health(timeout=0):
        if env.L.current_version() == "2026.11.09.1":
            raise Killed()
        return real(timeout)
    monkeypatch.setattr(env.ops, "health", health)
    with pytest.raises(Killed):
        env.up.install_artifact(tar, sig, venvs=False)
    monkeypatch.undo()
    assert env.kv() == "original"
    _set_kv(env, "written since")
    res = env.up.recover_interrupted()
    assert res["rolled_back"] and "started again on 2026.11.09.1" in res["message"]
    assert env.kv() == "written since" and not env.L.journal_file.exists()
    assert _status(env)["last_result"]["result"] == "rolled_back"


def test_a_full_disk_during_the_undo_still_starts_neo(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True)
    real = env.up._journal
    monkeypatch.setattr(env.up, "_journal", lambda stage, **f: _no_room() if stage == "restored"
                        else real(stage, **f))
    assert env.up.install_artifact(tar, sig, venvs=False)["rolled_back"]


@pytest.mark.parametrize("migrations", [[], ["migrations/break_db.py"]])
def test_a_disk_that_stays_full_never_keeps_neo_stopped(env, monkeypatch, migrations):
    """No status and no journal can be written from the backup on."""
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=migrations)
    real, journal, full = nu.snapshot_dbs, env.up._journal, []
    monkeypatch.setattr(nu, "snapshot_dbs", lambda *a: (real(*a), full.append(1))[0])
    monkeypatch.setattr(nu, "write_in_data", lambda *a, **k: _no_room())
    monkeypatch.setattr(env.up, "_journal", lambda *a, **k: _no_room() if full else journal(*a, **k))
    env.ops.calls.clear()
    with pytest.raises(nu.UpdateError, match="No space left"):
        env.up.install_artifact(tar, sig, venvs=False)
    assert env.ops.calls[-1] == "health:2026.11.09.1:ok" and env.kv() == "original"
    assert not env.L.journal_file.exists()


def test_a_full_disk_while_undoing_a_local_change_undoes_it_once(local, monkeypatch):
    real, health = local.up._journal, local.ops.health
    monkeypatch.setattr(local.ops, "health", lambda timeout=0: health(timeout) if
                        local.L.current_version() == "2026.11.09.1" else (False, "down"))
    monkeypatch.setattr(local.up, "_journal", lambda stage, **f: _no_room() if
                        stage in ("rolling_back", "restored", "done") else real(stage, **f))
    out = local.up.apply_local(local.req)
    assert out["rolled_back"] and local.L.current_version() == "2026.11.09.1"
    assert not local.L.journal_file.exists() and len(local.finished) == 1


def test_a_local_change_that_leaves_neo_stopped_is_tried_again(local, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(nu, "snapshot_dbs", _no_room)
        m.setattr(local.ops, "start_units", _no_room)
        out = local.up.apply_local(local.req)
    assert "did not come back healthy" in out["message"] and "still running" not in out["message"]
    local.ops.calls.clear()
    assert "started again" in local.up.recover_interrupted()["message"]
    assert local.ops.calls[0].startswith("start:") and len(local.finished) == 1
    assert not local.L.journal_file.exists()


def test_a_local_change_killed_after_a_failed_undo_tells_the_truth(local, monkeypatch):
    monkeypatch.setattr(local.ops, "health", lambda timeout=0: (False, "down"))
    monkeypatch.setattr(local.up, "_apply_local", lambda *a, real=local.up._apply_local: (
        real(*a), (_ for _ in ()).throw(Killed())))
    with pytest.raises(Killed):
        local.up.apply_local(local.req)
    said = local.up.recover_interrupted()["message"]
    assert "did not come back healthy" in said and "restored" not in said


def test_a_reboot_before_the_migrations_keeps_what_was_written_since(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2", migrations=["migrations/break_db.py"])
    real = env.up.status.state
    monkeypatch.setattr(env.up.status, "state", lambda s, **k: (_ for _ in ()).throw(Killed())
                        if s == "migrating" else real(s, **k))
    with pytest.raises(Killed):
        env.up.install_artifact(tar, sig, venvs=False)
    monkeypatch.undo()
    _set_kv(env, "written since")
    assert "before anything changed" in env.up.recover_interrupted()["message"]
    assert env.kv() == "written since"


def test_a_web_app_that_cannot_be_published_does_not_stop_the_undo(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=["migrations/break_db.py"])
    monkeypatch.setattr(nu, "publish_spa", _no_room)
    res = env.up.install_artifact(tar, sig, venvs=False)
    assert res["rolled_back"] and env.kv() == "original"
    assert env.ops.calls[-1] == "health:2026.11.09.1:ok"


def _cli(env, monkeypatch, capsys, *args):
    for k, v in {"NEO_ROOT": env.L.root, "NEO_DATA": env.L.data, "NEO_ETC": env.L.etc}.items():
        monkeypatch.setenv(k, str(v))
    monkeypatch.setattr(nu, "Updater", lambda L, voice=None: env.up)
    nu.main(list(args))
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])["message"]


@pytest.mark.parametrize("full", [True, False])
def test_an_undo_that_left_the_web_pages_says_so(env, monkeypatch, capsys, full):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True)
    if full:
        monkeypatch.setattr(nu, "publish_spa", _no_room)
    said = _cli(env, monkeypatch, capsys, "--artifact", str(tar), "--sig", str(sig), "--no-venvs")
    assert "Neo went back to 2026.11.09.1" in said and _status(env)["last_message"] == said
    assert ("web pages may still be those of the failed version" in said) is full


@pytest.mark.parametrize("dies_at", ["switched", "restored"])
def test_a_recovered_undo_that_left_the_web_pages_says_so(env, monkeypatch, dies_at):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True)
    with monkeypatch.context() as m:
        on, what, at = ((env.up, "_activate", "2026.11.09.2") if dies_at == "switched" else
                        (env.ops, "start_units", "2026.11.09.1"))
        real = getattr(on, what)

        def die(*a, **k):
            if env.L.current_version() == at:
                raise Killed()
            return real(*a, **k)
        m.setattr(on, what, die)
        with pytest.raises(Killed):
            env.up.install_artifact(tar, sig, venvs=False)
    pub = nu.publish_spa
    monkeypatch.setattr(nu, "publish_spa", lambda rel, *a, **k: _no_room() if
                        env.L.current_version() == "2026.11.09.1" else pub(rel, *a, **k))
    said = env.up.recover_interrupted()["message"]
    assert "2026.11.09.1" in said and "web pages may still be those of the failed version" in said


def test_a_local_change_undone_without_its_web_pages_says_so(local, monkeypatch):
    health = local.ops.health
    monkeypatch.setattr(local.ops, "health", lambda timeout=0: health(timeout) if
                        local.L.current_version() == "2026.11.09.1" else (False, "down"))
    pub = nu.publish_spa
    monkeypatch.setattr(nu, "publish_spa", lambda *a, **k: _no_room() if
                        local.L.current_version() == "2026.11.09.1" else pub(*a, **k))
    out = local.up.apply_local(local.req)
    assert out["rolled_back"] and "web pages may still be those" in out["message"]


def test_everything_is_on_disk_before_the_journal_goes(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    j, real = env.L.journal_file, env.up._journal
    wrote, seen = [], []
    monkeypatch.setattr(env.up, "_journal", lambda stage, **kw: (real(stage, **kw), wrote.append(stage))[0])
    monkeypatch.setattr(nu.os, "sync", lambda: seen.append(json.loads(j.read_text())["stage"] if j.exists() else None))
    assert env.up.install_artifact(tar, sig, venvs=False)["ok"]
    assert seen[-1] == wrote[-1] and not j.exists()       # once more after the last thing it wrote


def test_a_form_feed_in_a_value_makes_no_setting(tmp_path):
    f = tmp_path / "neo.env"
    f.write_text("A=1\x0cLD_PRELOAD=/tmp/x\nB=2\x85C=3\u2028D=4\nE=5\n")
    assert sorted(nu.read_env_file(f)) == ["A", "B", "E"]


def test_tidying_that_fails_leaves_no_journal(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    monkeypatch.setattr(nu, "prune", _no_room)
    assert env.up.install_artifact(tar, sig, venvs=False)["ok"]
    assert not env.L.journal_file.exists()


def test_a_failed_backup_leaves_no_folder(env):
    first(env)
    before = sorted(env.L.snapshots.iterdir())
    os.mkfifo(env.L.data / "junk.db-wal")
    (env.L.data / "junk.db").touch()        # there, and cannot be copied
    with pytest.raises(Exception):
        nu.snapshot_dbs(env.L, "t")
    assert sorted(env.L.snapshots.iterdir()) == before


def _knows_when_neo_is_stopped(ops, monkeypatch):
    """The fake says healthy without a running Neo; a real check does not."""
    up, start, stop, health = [True], ops.start_units, ops.stop_units, ops.health
    monkeypatch.setattr(ops, "start_units", lambda: (start(), up.__setitem__(0, True)))
    monkeypatch.setattr(ops, "stop_units", lambda: (stop(), up.__setitem__(0, False)))
    monkeypatch.setattr(ops, "health", lambda timeout=0: health(timeout) if up[0] else (False, "stopped"))


def _put_db_full(monkeypatch):
    monkeypatch.setattr(nu, "put_db", _no_room)


def test_a_backup_that_cannot_go_back_does_not_stop_neo_without_migrations(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True)
    _put_db_full(monkeypatch)
    res = env.up.install_artifact(tar, sig, venvs=False)
    assert res["rolled_back"] and env.ops.calls[-1] == "health:2026.11.09.1:ok"
    assert "was left as it is" in res["message"] and not env.L.journal_file.exists()


@pytest.mark.parametrize("fails", ["put_db", "flip"])
def test_an_undo_that_cannot_finish_is_tried_again(env, monkeypatch, fails):
    """The data is migrated: the old Neo must wait for its backup, and nothing may lose the note."""
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=["migrations/break_db.py"])
    real = nu.flip
    _knows_when_neo_is_stopped(env.ops, monkeypatch)
    with monkeypatch.context() as m:
        if fails == "put_db":
            _put_db_full(m)
        else:
            m.setattr(nu, "flip", lambda L, rel, link=None: _no_room() if rel.name == "2026.11.09.1"
                      else real(L, rel, link))
        env.ops.calls.clear()
        with pytest.raises(nu.UpdateError, match="--recover") as e:
            env.up.install_artifact(tar, sig, venvs=False)
        assert "--recover" in nu.user_message(err=e.value)
        assert "start:2026.11.09.1" not in env.ops.calls and env.L.journal_file.exists()
        with pytest.raises(nu.UpdateError, match="not undone yet"):
            env.up.install_artifact(tar, sig, venvs=False)
        with pytest.raises(nu.UpdateError, match="not undone yet"):
            env.up.run_feed_update(honour_settings=False)
        assert _status(env)["state"] == "failed" and env.L.journal_file.exists()
    assert env.up.recover_interrupted()["rolled_back"]
    assert env.kv() == "original" and env.ops.calls[-1] == "health:2026.11.09.1:ok"
    assert not env.L.journal_file.exists()
    env.up._refuse_undo_waits()


def test_a_local_change_that_cannot_be_undone_yet_is_settled_once(local, monkeypatch):
    compose = local.up._compose
    _knows_when_neo_is_stopped(local.ops, monkeypatch)

    def migrating(base, head):
        d, m = compose(base, head)
        (d / "BROKEN").write_text("1")
        return d, {**m, "migrations": ["migrations/break_db.py"]}
    monkeypatch.setattr(local.up, "_compose", migrating)
    with monkeypatch.context() as m:
        _put_db_full(m)
        assert not local.up.apply_local(local.req)["ok"]
        # The backup holds the approval as it was: settled now, it would come back open.
        assert local.finished == [] and local.L.journal_file.exists()
        assert _status(local)["local_change"]["approval_id"] == 7
        assert local.up.recover_interrupted()["needs_person"] and local.finished == []
    assert local.up.recover_interrupted()["rolled_back"]
    assert local.kv() == "original" and not local.L.journal_file.exists()
    assert [f["approval_id"] for f in local.finished] == [7]


@pytest.mark.parametrize("fails", ["put_db", "not a database"])
def test_a_reboot_before_the_data_is_back_keeps_what_was_written_since(env, monkeypatch, fails):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=["migrations/break_db.py"])
    with monkeypatch.context() as m:
        m.setattr(nu, "put_db", _no_room if fails == "put_db" else lambda *a: (_ for _ in ()).throw(
            nu.UpdateError("the copy is not a database", kind="damaged-backup")))
        with pytest.raises(nu.UpdateError) as e:
            env.up.install_artifact(tar, sig, venvs=False)
    assert "/snapshots/" in str(e.value) and env.L.journal_file.exists() is (fails == "put_db")
    env.ops.start_units()       # systemd does this at boot
    _set_kv(env, "written since")
    if fails == "put_db":
        res = env.up.recover_interrupted()
        assert res["needs_person"] and "/snapshots/" in res["message"]
        assert "not come back healthy" not in res["message"]
        assert "/snapshots/" in _status(env)["history"][0]["error"]  # a later update keeps it
    assert env.kv() == "written since" and not env.L.journal_file.exists()


def test_a_reboot_on_the_new_release_keeps_what_was_written_since(env, monkeypatch):
    first(env)
    _knows_when_neo_is_stopped(env.ops, monkeypatch)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=["migrations/break_db.py"])
    real = nu.flip
    with monkeypatch.context() as m:
        m.setattr(nu, "flip", lambda L, rel, *a: _no_room() if rel.name == "2026.11.09.1" else real(L, rel, *a))
        with pytest.raises(nu.UpdateError):
            env.up.install_artifact(tar, sig, venvs=False)
    (env.L.current_release() / "BROKEN").unlink()  # it works after the reboot
    env.ops.start_units()
    _set_kv(env, "written since")
    res = env.up.recover_interrupted()
    assert res["ok"] and "so it was kept" in res["message"] and env.kv() == "written since"
    assert env.L.current_version() == "2026.11.09.2" and not env.L.journal_file.exists()


@pytest.mark.parametrize("why", ["full", "killed"])
def test_keeping_the_new_release_never_stops_the_neo_people_use(env, monkeypatch, why):
    first(env)
    _knows_when_neo_is_stopped(env.ops, monkeypatch)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=["migrations/break_db.py"])
    real = nu.flip
    with monkeypatch.context() as m:
        m.setattr(nu, "flip", lambda L, rel, *a: _no_room() if rel.name == "2026.11.09.1" else real(L, rel, *a))
        with pytest.raises(nu.UpdateError):
            env.up.install_artifact(tar, sig, venvs=False)
    (env.L.current_release() / "BROKEN").unlink()  # it works after the reboot
    env.ops.start_units()
    _set_kv(env, "written since")

    def killed(*a):
        raise KeyboardInterrupt
    with monkeypatch.context() as m:
        m.setattr(nu, "publish_spa", _no_room if why == "full" else killed)
        with contextlib.suppress(KeyboardInterrupt):
            assert env.up.recover_interrupted()["ok"]
    assert env.ops.health()[0] and env.kv() == "written since"
    env.up.recover_interrupted()
    assert env.ops.health()[0] and env.kv() == "written since"
    assert env.L.current_version() == "2026.11.09.2" and not env.L.journal_file.exists()


def test_a_journal_that_cannot_be_removed_does_not_fail_a_settled_change(local, monkeypatch):
    told = local.ops.finish_local
    monkeypatch.setattr(local.ops, "finish_local", lambda out: (
        told(out), monkeypatch.setattr(local.up, "_journal_clear", _no_room)))
    assert local.up.apply_local(local.req)["ok"] and len(local.finished) == 1


def test_a_note_of_an_earlier_update_does_not_stay_for_the_next(env, monkeypatch):
    first(env)
    _knows_when_neo_is_stopped(env.ops, monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(nu, "snapshot_dbs", _no_room)
        m.setattr(env.ops, "start_units", _no_room)
        with pytest.raises(nu.UpdateError):
            env.up.install_artifact(*env.build("2026.11.09.2"), venvs=False)
    n, start = [], env.ops.start_units
    monkeypatch.setattr(env.ops, "start_units", lambda: _no_room() if not n and not n.append(1) else start())
    res = env.up.install_artifact(*env.build("2026.11.09.3", broken=True), venvs=False)
    assert res["rolled_back"] and not env.L.journal_file.exists()


def test_a_change_that_cannot_be_prepared_keeps_the_note_to_start_neo(local, monkeypatch):
    _knows_when_neo_is_stopped(local.ops, monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(nu, "snapshot_dbs", _no_room)
        m.setattr(local.ops, "start_units", _no_room)
        local.up.apply_local(local.req)
        m.setattr(local.up, "_compose", _no_room)
        out = local.up.apply_local(local.req)
    assert "still running" not in out["message"]
    local.up.recover_interrupted()
    assert local.ops.health()[0] and not local.L.journal_file.exists()


def test_a_second_change_refused_while_an_undo_waits_is_told(local, monkeypatch):
    compose = local.up._compose
    _knows_when_neo_is_stopped(local.ops, monkeypatch)

    def migrating(base, head):
        d, man = compose(base, head)
        (d / "BROKEN").write_text("1")
        return d, {**man, "migrations": ["migrations/break_db.py"]}
    monkeypatch.setattr(local.up, "_compose", migrating)
    with monkeypatch.context() as m:
        _put_db_full(m)
        local.up.apply_local(local.req)
        assert not local.finished
        assert not local.up.apply_local({**local.req, "approval_id": 8})["ok"]
    assert [f["approval_id"] for f in local.finished] == [8] and local.L.journal_file.exists()


def test_the_reason_a_database_was_not_put_back_is_said(tmp_path):
    (tmp_path / "state.db").mkdir()
    with open(os.devnull, "rb") as f, pytest.raises(nu.UpdateError) as e:
        nu.put_db(tmp_path, f, tmp_path / "state.db", 0o600)
    assert "Error" in str(e.value) and "\n" not in str(e.value) and "Traceback" not in str(e.value)


def test_a_backup_put_back_in_part_is_said(env, monkeypatch):
    first(env)
    c = sqlite3.connect(env.L.data / "z.db")
    c.execute("CREATE TABLE t (v)")
    c.commit()
    c.close()
    tar, sig = env.build("2026.11.09.2", broken=True)
    real, n = nu.put_db, []
    monkeypatch.setattr(nu, "put_db", lambda *a: _no_room() if n else (n.append(1), real(*a)))
    res = env.up.install_artifact(tar, sig, venvs=False)
    assert res["rolled_back"] and "only be put back in part" in res["message"]
    assert "left as it is" not in res["message"]


def test_a_start_that_fails_again_is_still_tried_again(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    with monkeypatch.context() as m:
        m.setattr(nu, "snapshot_dbs", _no_room)
        m.setattr(env.ops, "start_units", _no_room)
        with pytest.raises(nu.UpdateError):
            env.up.install_artifact(tar, sig, venvs=False)
        assert env.up.recover_interrupted()["needs_person"]
    assert "started again" in env.up.recover_interrupted()["message"]
    assert not env.L.journal_file.exists()


def test_a_request_without_an_approval_leaves_another_journal_alone(env):
    first(env)
    env.up._journal("activated")
    before = env.L.journal_file.read_text()
    env.up._settle_local({"ok": False, "approval_id": None})
    assert env.L.journal_file.read_text() == before


def test_a_local_change_is_settled_when_killed_before_that(local, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(nu, "snapshot_dbs", _no_room)
        m.setattr(local.ops, "start_units", _no_room)
        m.setattr(local.up, "_settle_local", lambda out: (_ for _ in ()).throw(Killed()))
        with pytest.raises(Killed):
            local.up.apply_local(local.req)
    local.up.recover_interrupted()
    assert len(local.finished) == 1 and not local.finished[0]["ok"]
    assert not local.L.journal_file.exists()


def test_a_full_disk_at_the_end_of_a_recovery_still_settles(local, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(local.ops, "run_migrations", lambda *a: (_ for _ in ()).throw(Killed()))
        with pytest.raises(Killed):
            local.up.apply_local(local.req)
    real = local.up._journal
    monkeypatch.setattr(local.up, "_journal", lambda stage, **f: _no_room() if stage == "done"
                        else real(stage, **f))
    local.up.recover_interrupted()
    assert len(local.finished) == 1 and not local.L.journal_file.exists()


def test_an_outcome_nobody_could_be_told_is_told_later(local, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(nu, "write_in_data", _no_room)
        m.setattr(local.ops, "finish_local", _no_room)
        assert local.up.apply_local(local.req)["ok"]
        assert local.L.journal_file.exists()
    local.up.recover_interrupted()
    assert [f["ok"] for f in local.finished] == [True] and not local.L.journal_file.exists()


def test_an_untold_outcome_does_not_mix_with_the_next_update(local, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(nu, "write_in_data", _no_room)
        m.setattr(local.ops, "finish_local", _no_room)
        local.up.apply_local(local.req)
    monkeypatch.setattr(local.up, "recover_interrupted", lambda: {})
    assert local.up.install_artifact(*local.build("2026.11.09.2"), venvs=False)["ok"]
    assert local.finished == [] and not local.L.journal_file.exists()


def test_a_kill_right_after_the_data_is_back_does_not_put_it_back_twice(env, monkeypatch):
    first(env)
    tar, sig = env.build("2026.11.09.2", broken=True, migrations=["migrations/break_db.py"])
    real = env.up._activate
    with monkeypatch.context() as m:
        m.setattr(env.up, "_activate", lambda rel: (_ for _ in ()).throw(Killed())
                  if rel.name == "2026.11.09.1" else real(rel))
        with pytest.raises(Killed):
            env.up.install_artifact(tar, sig, venvs=False)
    _set_kv(env, "written since")
    env.up.recover_interrupted()
    assert env.kv() == "written since" and env.ops.calls[-1] == "health:2026.11.09.1:ok"
    assert env.L.vendor.resolve().name == "2026.11.09.1"


def test_no_feed_is_said_on_a_full_disk_too(env, monkeypatch):
    monkeypatch.delenv("NEO_FEED_URL", raising=False)
    first(env)
    monkeypatch.setattr(nu, "write_in_data", _no_room)
    assert env.up.run_feed_update(honour_settings=False)["action"] == "no-feed"


def test_the_end_of_the_journal_is_on_disk_too(env, monkeypatch):
    env.L.journal_file.parent.mkdir(parents=True, exist_ok=True)
    env.up._journal("activated")
    seen, fsync = [], os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (seen.append(os.readlink(f"/proc/self/fd/{fd}")), fsync(fd)))
    env.up._journal_clear()
    assert seen == [str(env.L.journal_file.parent.resolve())] and not env.L.journal_file.exists()


def test_killed_after_snapshot_keeps_data_written_since(env, monkeypatch):
    """No migration in the release: nothing changed the data, so what Neo wrote
    after the reboot must survive recovery."""
    first(env)
    tar, sig = env.build("2026.11.09.2")
    monkeypatch.setattr(env.ops, "run_migrations", lambda *a: (_ for _ in ()).throw(Killed()))
    with pytest.raises(Killed):
        env.up.install_artifact(tar, sig, venvs=False)
    monkeypatch.undo()
    c = sqlite3.connect(env.L.data / "state.db")
    c.execute("UPDATE kv SET v='written after the reboot'")
    c.commit()
    c.close()
    assert "before anything changed" in env.up.recover_interrupted()["message"]
    assert env.kv() == "written after the reboot"


def test_quiet_hourly_check_keeps_the_last_message(env, monkeypatch, capsys):
    first(env)
    env.up.status.write(last_message="kept")
    for k, v in (("NEO_ROOT", env.L.root), ("NEO_DATA", env.L.data), ("NEO_ETC", env.L.etc)):
        monkeypatch.setenv(k, str(v))
    monkeypatch.setattr(nu, "Updater", lambda L, voice=None: env.up)
    assert nu.main(["--auto"]) == 0
    assert env.up.ops.watching                       # every root run keeps the request trigger on
    assert "Updated to" not in capsys.readouterr().out
    assert _status(env)["last_message"] == "kept"


# -- an approved local change, interrupted ------------------------------------

@pytest.fixture
def local(env, monkeypatch):
    """allow_neo_mods on, approval 7 open, a change that adds one file."""
    first(env)
    c = sqlite3.connect(env.L.state_db)
    c.execute("CREATE TABLE IF NOT EXISTS org_kv (key TEXT PRIMARY KEY, value TEXT)")
    c.execute("INSERT INTO org_kv (key, value) VALUES ('allow_neo_mods', 'true')")
    c.execute("CREATE TABLE selfmod_promotions (id INTEGER PRIMARY KEY, branch TEXT, sha TEXT, status TEXT)")
    c.execute("INSERT INTO selfmod_promotions VALUES (7, 'selfmod/x', ?, 'approved')", ("a" * 40,))
    c.commit()
    c.close()

    def compose(base, head):
        dest = env.L.releases / nu.next_local_version(env.L, base.name)
        shutil.copytree(base, dest, symlinks=True)
        m = json.loads((dest / "MANIFEST.json").read_text())
        m.update(version=dest.name, local={"base": base.name, "head": head})
        (dest / "MANIFEST.json").write_text(json.dumps(m))
        return dest, m

    monkeypatch.setattr(env.up, "_compose", compose)
    monkeypatch.setattr(nu, "ensure_venvs", lambda *a, **k: {})
    env.ops.localmods_made_of = lambda base, version, head: ["a" * 40]
    env.finished = []
    env.ops.finish_local = lambda out: env.finished.append(dict(out))
    env.req = {"action": "apply-local", "sha": "a" * 40, "branch": "selfmod/x", "approval_id": 7}
    return env


def test_local_change_installs_and_settles_once(local):
    out = local.up.apply_local(local.req)
    assert out["ok"], out
    assert out["message"].startswith("The change is live as 2026.11.09.1+local.1")
    assert [f["ok"] for f in local.finished] == [True]
    assert not local.L.journal_file.exists()


@pytest.mark.parametrize("made,said", [
    ([], "the approved commit is not in this change"),
    (["b" * 40], "was never approved"),
    (["a" * 40, "b" * 40], "was never approved"),
    (["c" * 40], "the approved commit is not in this change"),      # another open approval's
])
def test_a_local_change_holding_other_commits_than_approved_is_refused(local, made, said):
    c = sqlite3.connect(local.L.state_db)
    c.execute("INSERT INTO selfmod_promotions VALUES (8, 'selfmod/z', ?, 'approved')", ("c" * 40,))
    c.execute("INSERT INTO selfmod_promotions VALUES (9, 'selfmod/x', ?, 'refused')", ("b" * 40,))
    c.commit()
    c.close()
    local.ops.localmods_made_of = lambda base, version, head: made
    out = local.up.apply_local(local.req)
    assert not out["ok"] and said in out["message"]
    assert local.L.current_version() == "2026.11.09.1"


def test_changes_that_ship_together_each_carry_their_approval(local):
    c = sqlite3.connect(local.L.state_db)
    c.execute("INSERT INTO selfmod_promotions VALUES (8, 'selfmod/z', ?, 'approved')", ("c" * 40,))
    c.commit()
    c.close()
    local.ops.localmods_made_of = lambda base, version, head: ["c" * 40, "a" * 40]
    assert local.up.apply_local(local.req)["ok"]


@pytest.mark.parametrize("change", [{"approval_id": 8}, {"approval_id": "7"}, {"approval_id": True},
                                    {"branch": "selfmod/y"}, {"sha": "HEAD"}])
def test_local_change_without_its_approval_is_refused(local, change):
    local.ops.calls.clear()
    out = local.up.apply_local({**local.req, **change})
    assert not out["ok"] and "was not installed" in out["message"]
    assert local.ops.calls == [] and local.L.current_version() == "2026.11.09.1"


def test_settled_approval_cannot_be_used_again(local):
    c = sqlite3.connect(local.L.state_db)
    c.execute("UPDATE selfmod_promotions SET status = 'promoted'")
    c.commit()
    c.close()
    assert "no open approval" in local.up.apply_local(local.req)["error"]


@pytest.mark.parametrize("where, ok, said", [
    ("compose", False, "before anything changed"),
    ("start_units", True, "was kept"),
    ("finish", True, "is live"),
])
def test_interrupted_local_change_is_finished_and_settled(local, monkeypatch, where, ok, said):
    def die(*a, **k):
        raise Killed()
    with monkeypatch.context() as m:
        if where == "compose":
            m.setattr(local.up, "_compose", die)
        elif where == "start_units":
            m.setattr(local.ops, "start_units", die)
        else:
            m.setattr(local.ops, "finish_local", die)
        with pytest.raises(Killed):
            local.up.apply_local(local.req)
    assert local.finished == []
    res = local.up.recover_interrupted()
    assert said in res["message"]
    (out,) = local.finished
    assert out["ok"] is ok and out["approval_id"] == 7 and out["branch"] == "selfmod/x"
    assert out["action"] == "apply-local" and not local.L.journal_file.exists()
    assert local.L.vendor.resolve().name == "2026.11.09.1"        # root still runs signed code
    assert not _status(local).get("available_version")


def test_local_change_waiting_for_another_updater_leaves_its_journal(local, monkeypatch):
    monkeypatch.setattr(nu, "LOCAL_LOCK_WAIT_SECS", 0)
    other = nu.Updater(local.L, ops=local.ops, log=lambda m: None)
    with other.lock():
        other._journal("stopped", prev="x")
        out = local.up.apply_local(local.req)
        assert not out["ok"] and "already running" in out["error"]
        assert json.loads(local.L.journal_file.read_text())["stage"] == "stopped"


# -- a release that clashes with a local change, then a combined version ------

@pytest.fixture
def held(local):
    """Release .2 verified and paused because a local change clashes with it."""
    local.ops.localmods = {"ok": False, "mods": [{"name": "tweak", "state": "conflict"}]}
    tar, sig = local.build("2026.11.09.2")
    with pytest.raises(nu.Paused):
        local.up.install_artifact(tar, sig, venvs=False)
    local.ops.localmods = {"ok": True, "mods": []}
    return local


def test_a_clashing_release_is_held_for_a_combined_version(held):
    assert held.L.held_release().name == "2026.11.09.2"
    assert held.L.current_version() == "2026.11.09.1"
    nu.prune(held.L, keep=1)
    assert (held.L.releases / "2026.11.09.2").is_dir()


def test_an_approved_combined_version_installs_on_the_held_release(held):
    out = held.up.apply_local({**held.req, "release": "2026.11.09.2"})
    assert out["ok"], out
    assert held.L.current_version() == "2026.11.09.2+local.1"
    assert held.L.vendor.resolve().name == "2026.11.09.2"
    assert held.L.held_release() is None and not held.L.held_file.exists()
    assert _status(held)["localmods"] == {"ok": True, "version": "2026.11.09.2", "mods": []}


def test_an_ordinary_change_stays_on_the_running_release_and_keeps_the_held_one(held):
    assert held.up.apply_local(held.req)["ok"]
    assert held.L.current_version() == "2026.11.09.1+local.1"
    assert held.L.held_release().name == "2026.11.09.2"


@pytest.mark.parametrize("release", ["2026.11.09.3", "2026.11.09.1", "../x", "2026.11.09.2+local.1", 5])
def test_a_combined_version_for_any_other_release_is_refused(held, release):
    held.ops.calls.clear()
    out = held.up.apply_local({**held.req, "release": release})
    assert not out["ok"] and "no longer waiting" in out["error"]
    assert held.ops.calls == [] and held.L.current_version() == "2026.11.09.1"


def test_a_held_release_older_than_the_running_one_is_refused(held, monkeypatch):
    monkeypatch.setattr(nu, "version_key", lambda v: 0)
    out = held.up.apply_local({**held.req, "release": "2026.11.09.2"})
    assert not out["ok"] and "refusing downgrade" in out["error"]


def test_a_failed_combined_version_rolls_back_and_stays_held(held):
    (held.L.releases / "2026.11.09.2" / "BROKEN").write_text("")
    out = held.up.apply_local({**held.req, "release": "2026.11.09.2"})
    assert not out["ok"] and held.L.current_version() == "2026.11.09.1"
    assert held.L.held_release().name == "2026.11.09.2"


# ---- a restore that was cut off

def _cut_off(env):
    nu.restore_note(env.L.root).write_text('{"command": "sudo neo-setup restore b.tar.gz"}')


def test_no_update_on_top_of_a_restore_that_was_cut_off(env):
    first(env)
    tar, sig = env.build("2026.11.09.2")
    _cut_off(env)
    env.ops.calls.clear()
    for go in (lambda: env.up.install_artifact(tar, sig, venvs=False),
               lambda: env.up.run_feed_update(honour_settings=False)):
        with pytest.raises(nu.UpdateError) as ei:
            go()
        said = nu.user_message(err=ei.value, current="2026.11.09.1")
        assert "restore of Neo's data was cut off" in said and "Run the same restore command again" in said
        assert "Nothing was changed" in said
    assert env.ops.calls == [] and env.L.current_version() == "2026.11.09.1"
    nu.restore_note(env.L.root).unlink()
    assert env.up.install_artifact(tar, sig, venvs=False)["ok"]


def test_nothing_is_recovered_on_top_of_a_restore_that_was_cut_off(env):
    first(env)
    env.L.journal_file.write_text(json.dumps({"stage": "done", "result": {"ok": True}}))
    _cut_off(env)
    env.ops.calls.clear()
    with pytest.raises(nu.UpdateError, match="cut off"):
        env.up.recover_interrupted()
    assert env.ops.calls == [] and env.L.journal_file.exists()


@pytest.mark.parametrize("journal", [False, True])
def test_a_local_change_during_a_cut_off_restore_is_settled_as_refused(local, journal):
    _cut_off(local)
    if journal:
        local.L.journal_file.write_text(json.dumps({"stage": "done", "result": {"ok": True}}))
    out = local.up.apply_local(local.req)
    assert out["ok"] is False and "restore of Neo's data was cut off" in out["error"]
    assert [f["ok"] for f in local.finished] == [False]


def test_a_request_during_a_cut_off_restore_is_taken_and_refused(env, monkeypatch, capsys):
    """Left where it is, the request would start the updater again and again."""
    first(env)
    _cut_off(env)
    env.L.journal_file.write_text(json.dumps({"stage": "done", "result": {"ok": True}}))
    env.L.request_file.parent.mkdir(parents=True, exist_ok=True)
    env.L.request_file.write_text('{"action": "update"}')
    for k, v in {"NEO_ROOT": env.L.root, "NEO_DATA": env.L.data, "NEO_ETC": env.L.etc}.items():
        monkeypatch.setenv(k, str(v))
    monkeypatch.setattr(nu, "Updater", lambda L, voice=None: env.up)
    monkeypatch.setattr(env.up, "ops", env.ops)
    assert nu.main(["--from-request"]) == 2
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert "cut off" in out["message"] and not env.L.request_file.exists()


def test_neo_does_not_start_after_a_cut_off_restore():
    units = REPO / "neo/install/units"
    for u in units.rglob("*.service"):
        asks = "AssertPathExists=!@NEO_PREFIX@/restore-not-finished.json" in u.read_text().splitlines()
        assert asks == (u.name != "neo-updater.service"), u.name
