"""tools/disk_reaper.py — retention decisions must be conservative.

The reaper deletes other people's build state, so every test here is about
what it REFUSES to touch: young dirs, live pids, recent transcripts, the
mp4s. Paths are relative to __file__ per the detached-worktree rule.
"""
import importlib.util
import os
import subprocess
import time
from pathlib import Path

import pytest

_TOOLS = Path(__file__).resolve().parents[3] / "tools"
_spec = importlib.util.spec_from_file_location("disk_reaper", _TOOLS / "disk_reaper.py")
reaper = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reaper)


def _age(p: Path, hours: float) -> None:
    t = time.time() - hours * 3600
    os.utime(p, (t, t))


def test_promote_name_parses_pid():
    m = reaper._PROMOTE_RE.match("echo-promote-baseline-12345")
    assert m and m.group(1) == "12345"
    assert reaper._PROMOTE_RE.match("echo-promote-candidate-99")
    assert reaper._PROMOTE_RE.match("echo-promote-catchup-abc12345")
    assert reaper._PROMOTE_RE.match("pytest-of-root") is None


def test_pid_alive_fails_closed_on_non_numeric():
    # An unparseable token must read as ALIVE (keep), same rule as worker
    # liveness: unknown is never treated as dead.
    assert reaper._pid_alive("abc12345") is True
    assert reaper._pid_alive(str(os.getpid())) is True


def test_reap_tmp_keeps_young_and_live(tmp_path, monkeypatch):
    monkeypatch.setattr(reaper, "TMP", tmp_path)
    young = tmp_path / "smoke-share-young"
    young.mkdir()
    live = tmp_path / f"echo-promote-baseline-{os.getpid()}"
    live.mkdir()
    _age(live, 48)
    old = tmp_path / "smoke-share-old"
    old.mkdir()
    (old / "f").write_text("x" * 100)
    _age(old / "f", 48)
    _age(old, 48)

    reaper.reap_tmp(dry_run=False)

    assert young.exists(), "young dir must survive"
    assert live.exists(), "live pid's worktree must survive"
    assert not old.exists(), "stale debris must go"


def test_reap_tmp_dry_run_deletes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(reaper, "TMP", tmp_path)
    old = tmp_path / "smoke-share-old"
    old.mkdir()
    _age(old, 48)
    reaper.reap_tmp(dry_run=True)
    assert old.exists()


def test_reap_transcripts_age_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(reaper, "TRANSCRIPT_ROOTS", [tmp_path])
    # No offload volume configured for this test -- tmp_path sits on the same
    # device as "/", so the dest-ok guard trips and we fall back to delete.
    # Pointing this at the real default would leak test files onto the
    # server's own second disk on every run.
    monkeypatch.setattr(reaper, "TRANSCRIPT_OFFLOAD_ROOT", tmp_path / "no-volume-here")
    old = tmp_path / "proj" / "old.jsonl"
    old.parent.mkdir()
    old.write_text("{}")
    _age(old, 24 * 30)
    new = tmp_path / "proj" / "new.jsonl"
    new.write_text("{}")

    reaper.reap_transcripts(dry_run=False)

    assert not old.exists()
    assert new.exists()


def test_reap_transcripts_offloads_when_volume_available(tmp_path, monkeypatch):
    """Once a distinct volume exists, old transcripts relocate, not delete."""
    src_root = tmp_path / "claude_projects"
    offload = tmp_path / "volume" / "transcripts"
    src_root.mkdir()
    offload.mkdir(parents=True)
    monkeypatch.setattr(reaper, "TRANSCRIPT_ROOTS", [src_root])
    monkeypatch.setattr(reaper, "TRANSCRIPT_OFFLOAD_ROOT", offload)
    monkeypatch.setattr(reaper, "_transcript_offload_dest_ok", lambda: True)

    old = src_root / "proj" / "old.jsonl"
    old.parent.mkdir()
    old.write_text("hello")
    _age(old, 24 * 30)
    new = src_root / "proj" / "new.jsonl"
    new.write_text("{}")

    reaper.reap_transcripts(dry_run=False)

    assert not old.exists(), "relocated, not left behind"
    assert new.exists(), "recent transcript stays put"
    moved = list(offload.rglob("old.jsonl"))
    assert len(moved) == 1, "old transcript must land on the offload volume"
    assert moved[0].read_text() == "hello", "content preserved across the move"


def test_reap_frames_keeps_mp4_and_recent(tmp_path, monkeypatch):
    monkeypatch.setattr(reaper, "WORKSPACES", tmp_path)
    att = tmp_path / "thread-x" / "attachments"
    att.mkdir(parents=True)
    old_frame = att / "bw_old.jpg"
    old_frame.write_bytes(b"j")
    _age(old_frame, 24 * 90)
    new_frame = att / "bw_new.jpg"
    new_frame.write_bytes(b"j")
    video = att / "run.mp4"
    video.write_bytes(b"v")
    _age(video, 24 * 90)

    reaper.reap_frames(dry_run=False)

    assert not old_frame.exists()
    assert new_frame.exists(), "recent frames feed live replay cards"
    assert video.exists(), "the mp4 is the durable record, never reaped"


def test_vacuum_journal_skips_when_not_root(capsys):
    if os.geteuid() == 0:
        return  # suite normally runs unprivileged; nothing to assert as root
    reaper.vacuum_journal(dry_run=False)
    assert "not root" in capsys.readouterr().out


# --- offload_workspaces: relocation must never be able to lose a workspace ---

def _offload_env(tmp_path, monkeypatch):
    """Point the reaper at a throwaway workspaces dir + offload dir."""
    ws = tmp_path / "workspaces"
    off = tmp_path / "offload" / "workspaces"
    ws.mkdir(parents=True)
    off.mkdir(parents=True)
    monkeypatch.setattr(reaper, "WORKSPACES", ws)
    monkeypatch.setattr(reaper, "OFFLOAD_ROOT", off)
    monkeypatch.setattr(reaper, "OFFLOAD_MIN_MB", 0.001)
    monkeypatch.setattr(reaper, "OFFLOAD_IDLE_HOURS", 1.0)
    # tmp_path lives on the root device; the real same-device guard has its
    # own test below, so stand it down for the relocation cases.
    monkeypatch.setattr(reaper, "_offload_dest_ok", lambda: True)
    return ws, off


def _workspace(ws: Path, name: str, *, hours: float = 48.0) -> Path:
    d = ws / name
    d.mkdir()
    (d / "NOTES.md").write_text("x" * 4096)
    _age(d, hours)
    return d


def test_offload_moves_idle_workspace_and_leaves_symlink(tmp_path, monkeypatch):
    ws, off = _offload_env(tmp_path, monkeypatch)
    src = _workspace(ws, "thread-web-cold")
    monkeypatch.setattr(reaper, "_workspace_cwds", lambda: set())

    reaper.offload_workspaces(dry_run=False)

    # The path a reader uses must still resolve, and the bytes must be on the
    # other volume -- a move that breaks the path is worse than a full disk.
    assert src.is_symlink()
    assert (off / "thread-web-cold" / "NOTES.md").read_text() == "x" * 4096
    assert (src / "NOTES.md").read_text() == "x" * 4096


def test_offload_skips_live_young_and_already_linked(tmp_path, monkeypatch):
    ws, off = _offload_env(tmp_path, monkeypatch)
    live = _workspace(ws, "thread-web-live")
    young = _workspace(ws, "thread-web-young", hours=0.1)
    linked = ws / "thread-web-linked"
    linked.symlink_to(off)
    monkeypatch.setattr(reaper, "_workspace_cwds", lambda: {live})

    reaper.offload_workspaces(dry_run=False)

    assert live.is_dir() and not live.is_symlink()   # a running turn's cwd
    assert young.is_dir() and not young.is_symlink()  # may still be in use
    assert linked.is_symlink() and not (off / "thread-web-linked").exists()


def test_offload_dry_run_moves_nothing(tmp_path, monkeypatch):
    ws, off = _offload_env(tmp_path, monkeypatch)
    src = _workspace(ws, "thread-web-cold")
    monkeypatch.setattr(reaper, "_workspace_cwds", lambda: set())

    moved = reaper.offload_workspaces(dry_run=True)

    assert moved > 0                      # it reported a candidate
    assert src.is_dir() and not src.is_symlink()
    assert not (off / "thread-web-cold").exists()


def test_offload_keeps_source_when_copy_is_short(tmp_path, monkeypatch):
    """A verify failure must roll back, not delete. This is the data-loss case."""
    ws, off = _offload_env(tmp_path, monkeypatch)
    src = _workspace(ws, "thread-web-cold")
    monkeypatch.setattr(reaper, "_workspace_cwds", lambda: set())
    # Simulate rsync dropping a file: destination ends up short of the source.
    real_count = reaper._entry_count
    monkeypatch.setattr(reaper, "_entry_count",
                        lambda p: real_count(p) + (0 if p == src else -1))

    reaper.offload_workspaces(dry_run=False)

    assert src.is_dir() and not src.is_symlink()
    assert (src / "NOTES.md").exists()
    assert not (off / "thread-web-cold").exists()


def test_offload_refuses_destination_on_root_device(tmp_path, monkeypatch, capsys):
    """Same-device 'offload' frees nothing; shuffling bytes is not progress."""
    ws = tmp_path / "workspaces"
    ws.mkdir()
    monkeypatch.setattr(reaper, "WORKSPACES", ws)
    monkeypatch.setattr(reaper, "OFFLOAD_ROOT", tmp_path / "same-dev" / "ws")
    (tmp_path / "same-dev").mkdir()
    _workspace(ws, "thread-web-cold")
    # tmp_path is NOT on the root device on every CI runner image (
    # the gate saw "moved 0MB" instead of the refusal). The guard compares
    # st_dev of the destination's parent with "/"; pin them equal so the test
    # measures the guard, not the runner's mount layout.
    real_stat = reaper.os.stat
    root_dev = real_stat("/").st_dev

    class _SameDev:
        def __init__(self, st): self._st = st
        def __getattr__(self, name): return root_dev if name == "st_dev" else getattr(self._st, name)

    monkeypatch.setattr(reaper.os, "stat", lambda p, *a, **k: _SameDev(real_stat(p, *a, **k)))

    assert reaper.offload_workspaces(dry_run=False) == 0
    assert "root device" in capsys.readouterr().out


def _tiny_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t",
                    "-c", "user.name=t", "commit", "-q", "--allow-empty",
                    "-m", "x"], check=True)
    return path


def test_git_helper_survives_foreign_ownership(tmp_path, monkeypatch):
    # The real prod failure: the reaper runs as root against a tree owned by
    # `echo`, with no HOME, so root's ~/.gitconfig safe.directory line is never
    # read and EVERY git call dies on dubious ownership — which skipped the
    # whole worktree stage silently. GIT_TEST_ASSUME_DIFFERENT_OWNER is git's
    # own switch for forcing that check without needing two real uids.
    repo = _tiny_repo(tmp_path / "repo")
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")

    bare = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    if bare.returncode == 0:  # pragma: no cover - git too old to simulate
        pytest.skip("this git does not honour GIT_TEST_ASSUME_DIFFERENT_OWNER")
    assert "dubious ownership" in bare.stderr

    ours = reaper._git_at(repo, "rev-parse", "HEAD")
    assert ours.returncode == 0, ours.stderr
    assert len(ours.stdout.strip()) == 40


def test_reap_worktrees_reports_why_it_skipped(tmp_path, monkeypatch, capsys):
    # A bare "skipping" line told nobody anything for weeks; the reason has to
    # reach the journal or the next person debugs it from scratch.
    monkeypatch.setattr(reaper, "REPO", tmp_path / "not-a-repo")
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    assert reaper.reap_worktrees(dry_run=True) == 0
    err = capsys.readouterr().err
    assert "cannot read deploy HEAD" in err
    assert err.strip() != "worktrees: cannot read deploy HEAD, skipping"


# --- large chat uploads (1 GB cap + rotation) -------------------

def _ws_upload(root: Path, ws: str, name: str, size: int, saved_at: float) -> Path:
    import json as _json
    att = root / ws / "attachments"
    att.mkdir(parents=True, exist_ok=True)
    f = att / name
    f.write_bytes(b"x" * size)
    with open(att / reaper.UPLOAD_LEDGER, "a") as led:
        led.write(_json.dumps({"file": name, "bytes": size, "saved_at": saved_at}) + "\n")
    return f


def test_uploads_rotate_only_ledgered_and_old(tmp_path, monkeypatch):
    monkeypatch.setattr(reaper, "WORKSPACES", tmp_path / "ws")
    monkeypatch.setattr(reaper, "OFFLOAD_ROOT", tmp_path / "off")
    monkeypatch.setattr(reaper, "UPLOAD_DAYS", 30.0)
    monkeypatch.setattr(reaper, "UPLOAD_MAX_GB", 50.0)
    now = time.time()
    old = _ws_upload(tmp_path / "ws", "a", "old.mov", 10, now - 31 * 86400)
    young = _ws_upload(tmp_path / "ws", "a", "new.mov", 10, now - 86400)
    # Not in any ledger -> never touched, however old (Neo's own files).
    mine = tmp_path / "ws" / "a" / "attachments" / "browser-run.mp4"
    mine.write_bytes(b"y" * 10)
    _age(mine, 24 * 365)

    assert reaper.reap_large_uploads(dry_run=True, now=now) == 10
    assert old.exists()  # dry run deletes nothing

    assert reaper.reap_large_uploads(dry_run=False, now=now) == 10
    assert not old.exists() and young.exists() and mine.exists()
    led = (tmp_path / "ws" / "a" / "attachments" / reaper.UPLOAD_LEDGER).read_text()
    assert "old.mov" not in led and "new.mov" in led


def test_uploads_rotate_oldest_first_over_total_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(reaper, "WORKSPACES", tmp_path / "ws")
    monkeypatch.setattr(reaper, "OFFLOAD_ROOT", tmp_path / "off")
    monkeypatch.setattr(reaper, "UPLOAD_DAYS", 30.0)
    monkeypatch.setattr(reaper, "UPLOAD_MAX_GB", 25 / (1 << 30))  # 25-byte cap
    now = time.time()
    a = _ws_upload(tmp_path / "ws", "a", "first.mov", 10, now - 300)
    b = _ws_upload(tmp_path / "off", "b", "second.mov", 10, now - 200)
    c = _ws_upload(tmp_path / "ws", "c", "third.mov", 10, now - 100)
    reaper.reap_large_uploads(dry_run=False, now=now)
    assert not a.exists() and b.exists() and c.exists()


def test_upload_ledger_cannot_escape_attachments_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(reaper, "WORKSPACES", tmp_path / "ws")
    monkeypatch.setattr(reaper, "OFFLOAD_ROOT", tmp_path / "off")
    outside = tmp_path / "ws" / "a" / "precious.txt"
    _ws_upload(tmp_path / "ws", "a", "x.mov", 1, 0)
    outside.write_text("keep")
    with open(tmp_path / "ws" / "a" / "attachments" / reaper.UPLOAD_LEDGER, "a") as led:
        led.write('{"file": "../precious.txt", "saved_at": 0}\n')
    reaper.reap_large_uploads(dry_run=False, now=time.time())
    assert outside.exists()


# ── pressure pass: rotate cold attachments only when disk is low ──

import json as _json
import sqlite3 as _sqlite3
from collections import namedtuple as _nt

_Usage = _nt("_Usage", "total used free")
_GB = 1 << 30
_DAY = 86400


def _pressure_env(tmp_path, monkeypatch, threads):
    """threads: {thread_ts: (archived_at, deleted_at, last_active_at)}"""
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    db = tmp_path / "state.db"
    con = _sqlite3.connect(db)
    con.execute("CREATE TABLE tasks (task_number INTEGER, thread_ts TEXT, "
                "archived_at INTEGER, deleted_at INTEGER, last_active_at INTEGER)")
    for i, (ts, (a, d, last)) in enumerate(threads.items()):
        con.execute("INSERT INTO tasks VALUES (?,?,?,?,?)", (i, ts, a, d, last))
    con.commit()
    con.close()
    monkeypatch.setattr(reaper, "WORKSPACES", ws)
    monkeypatch.setattr(reaper, "STATE_DB", db)
    monkeypatch.setattr(reaper, "PRESSURE_LOG", tmp_path / "removed.jsonl")
    monkeypatch.setattr(reaper, "PRESSURE_MIN_MB", 0.0)
    monkeypatch.setattr(reaper, "PRESSURE_FREE_GB", 30.0)
    monkeypatch.setattr(reaper, "PRESSURE_FREE_PCT", 0.0)
    monkeypatch.setattr(reaper, "PRESSURE_HEADROOM_GB", 0.0)
    # Test files can't have an old ctime; age by mtime only here
    # (test_arrived_at_uses_ctime pins the real rule).
    monkeypatch.setattr(reaper, "_arrived_at", lambda st: st.st_mtime)
    return ws


def _att(ws, thread, rel, size, age_days, now):
    f = ws / f"thread-{thread}" / "attachments" / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"z" * size)
    t = now - age_days * _DAY
    os.utime(f, (t, t))
    return f


def test_pressure_pass_idle_when_disk_has_room(tmp_path, monkeypatch):
    now = time.time()
    ws = _pressure_env(tmp_path, monkeypatch, {"web-a": (now, 0, now - 90 * _DAY)})
    f = _att(ws, "web-a", "old.mov", 10, 90, now)
    # Above the 30GB trigger but below trigger+headroom: the trigger alone
    # decides whether the pass runs at all.
    monkeypatch.setattr(reaper, "PRESSURE_HEADROOM_GB", 10.0)
    roomy = _Usage(1000 * _GB, 965 * _GB, 35 * _GB)
    assert reaper.reap_attachments_under_pressure(False, now=now, usage=roomy) == 0
    assert f.exists()


def test_pressure_pass_shared_workspace_hot_row_wins(tmp_path, monkeypatch):
    now = time.time()
    # Two task rows on one workspace: one archived, one active today.
    ws = _pressure_env(tmp_path, monkeypatch, {})
    # Rows 'web.s' (archived) and 'web_s' (hot) both resolve to thread-web_s.
    con = _sqlite3.connect(reaper.STATE_DB)
    con.execute("DELETE FROM tasks")
    con.execute("INSERT INTO tasks VALUES (1,'web.s',?,0,?)", (int(now - 90 * _DAY), int(now - 90 * _DAY)))
    con.execute("INSERT INTO tasks VALUES (2,'web_s',0,0,?)", (int(now),))
    con.commit()
    con.close()
    f = _att(ws, "web_s", "old.mov", 10, 90, now)
    low = _Usage(1000 * _GB, 990 * _GB, 10 * _GB)
    assert reaper.reap_attachments_under_pressure(False, now=now, usage=low) == 0
    assert f.exists()


def test_pressure_pass_order_and_hard_rules(tmp_path, monkeypatch):
    now = time.time()
    ws = _pressure_env(tmp_path, monkeypatch, {
        "web-arch": (now - 40 * _DAY, 0, now - 40 * _DAY),   # archived
        "web-idle": (0, 0, now - 60 * _DAY),                 # idle 60d
        "web-hot": (0, 0, now - 1 * _DAY),                   # active yesterday
    })
    arch_old = _att(ws, "web-arch", "a.mov", 10, 40, now)
    arch_young = _att(ws, "web-arch", "recent.mov", 10, 5, now)   # < 30d
    idle_old = _att(ws, "web-idle", "b.mov", 10, 200, now)         # OLDER, but idle tier
    hot_old = _att(ws, "web-hot", "c.mov", 10, 365, now)           # thread active
    unknown = _att(ws, "web-nodb", "d.mov", 10, 365, now)          # no DB row
    rec = _att(ws, "web-arch", "recordings/call.mp4", 10, 400, now)
    scr = _att(ws, "web-arch", "ScreenRecording_1.mp4", 10, 400, now)
    bw = _att(ws, "web-arch", "bw_123.mp4", 10, 400, now)
    db = _att(ws, "web-arch", "data.sqlite", 10, 400, now)
    lg = _att(ws, "web-arch", "run.log", 10, 400, now)
    # Low: 20GB free of 1000, trigger 30GB -> need 10GB; plan all eligible.
    low = _Usage(1000 * _GB, 980 * _GB, 20 * _GB)

    planned = reaper.reap_attachments_under_pressure(True, now=now, usage=low)
    assert planned == 20
    assert arch_old.exists() and idle_old.exists(), "dry run deletes nothing"

    assert reaper.reap_attachments_under_pressure(False, now=now, usage=low) == 20
    assert not arch_old.exists() and not idle_old.exists()
    for keep in (arch_young, hot_old, unknown, rec, scr, bw, db, lg):
        assert keep.exists(), keep
    rows = [_json.loads(l) for l in (tmp_path / "removed.jsonl").read_text().splitlines()]
    assert [r["tier"] for r in rows] == ["archived", "idle"], "archived first"
    assert rows[0]["file"].endswith("a.mov")


def test_pressure_pass_stops_once_goal_met(tmp_path, monkeypatch):
    now = time.time()
    ws = _pressure_env(tmp_path, monkeypatch, {"web-a": (now, 0, now)})
    older = _att(ws, "web-a", "older.mov", 10, 90, now)
    newer = _att(ws, "web-a", "newer.mov", 10, 60, now)
    # 5 bytes short of the trigger: one file is enough.
    low = _Usage(1000 * _GB, 0, 30 * _GB - 5)
    assert reaper.reap_attachments_under_pressure(False, now=now, usage=low) == 10
    assert not older.exists() and newer.exists(), "oldest first, then stop"


def test_pressure_pass_floor_days_not_configurable_below_30(tmp_path, monkeypatch):
    monkeypatch.setenv("REAPER_PRESSURE_MIN_DAYS", "1")
    spec = importlib.util.spec_from_file_location("disk_reaper_env", _TOOLS / "disk_reaper.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.PRESSURE_MIN_DAYS == 30.0


def test_pressure_pass_reaps_nothing_when_db_unreadable(tmp_path, monkeypatch):
    now = time.time()
    ws = _pressure_env(tmp_path, monkeypatch, {"web-a": (now, 0, now)})
    f = _att(ws, "web-a", "old.mov", 10, 90, now)
    monkeypatch.setattr(reaper, "STATE_DB", tmp_path / "missing.db")
    low = _Usage(1000 * _GB, 990 * _GB, 10 * _GB)
    assert reaper.reap_attachments_under_pressure(False, now=now, usage=low) == 0
    assert f.exists()


def test_pressure_pass_skips_offloaded_symlinked_workspace(tmp_path, monkeypatch):
    now = time.time()
    ws = _pressure_env(tmp_path, monkeypatch, {"web-a": (now, 0, now)})
    real = tmp_path / "elsewhere"
    f = _att(real, "web-a", "old.mov", 10, 90, now)
    (ws / "thread-web-a").symlink_to(real / "thread-web-a")
    low = _Usage(1000 * _GB, 990 * _GB, 10 * _GB)
    reaper.reap_attachments_under_pressure(False, now=now, usage=low)
    assert f.exists()


def test_arrived_at_uses_ctime():
    st = _nt("St", "st_mtime st_ctime")(st_mtime=1.0, st_ctime=500.0)
    assert reaper._arrived_at(st) == 500.0


def test_assume_pressure_requires_dry_run():
    with pytest.raises(SystemExit):
        reaper.main(["--assume-pressure"])


def test_what_root_starts_for_the_service_user_holds_no_terminal(tmp_path, monkeypatch):
    real, seen = subprocess.run, []
    monkeypatch.setattr(reaper.subprocess, "run", lambda cmd, **kw: seen.append(kw) or real(["true"], **{
        k: v for k, v in kw.items() if k not in ("user", "group", "extra_groups")}))
    monkeypatch.setattr(reaper.paths, "data", lambda: tmp_path)
    for uid in (0, 1000):
        monkeypatch.setattr(reaper.os, "geteuid", lambda: uid)
        reaper._git_at(tmp_path, "status")
    assert len(seen) == 2 and "user" in seen[0] and "user" not in seen[1]
    assert all(kw["stdin"] == subprocess.DEVNULL and kw["start_new_session"] and kw["capture_output"] for kw in seen)
    src = Path(reaper.__file__).read_text()
    assert src.count("**_as_data_owner()") == 2          # git, and rsync's copy


# --- a second disk is off unless this server names one ---

def _fresh(monkeypatch, **env):
    """The module as a new process sees it."""
    import importlib.util
    for k in ("REAPER_OFFLOAD_ROOT", "REAPER_TRANSCRIPT_OFFLOAD_ROOT"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("disk_reaper_fresh", reaper.__file__)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _old_transcript(mod, tmp_path, monkeypatch):
    old = tmp_path / "projects" / "p" / "old.jsonl"
    old.parent.mkdir(parents=True)
    old.write_text("{}")
    _age(old, 24 * 30)
    monkeypatch.setattr(mod, "TRANSCRIPT_ROOTS", [tmp_path / "projects"])
    monkeypatch.setattr(mod, "WORKSPACES", tmp_path / "workspaces")
    (tmp_path / "workspaces").mkdir()
    return old


def test_no_folder_on_another_disk_is_built_in(tmp_path, monkeypatch, capsys):
    mod = _fresh(monkeypatch)
    assert mod.OFFLOAD_ROOT is None and mod.TRANSCRIPT_OFFLOAD_ROOT is None
    old = _old_transcript(mod, tmp_path, monkeypatch)
    ws = _workspace(tmp_path / "workspaces", "thread-web-cold")
    monkeypatch.setattr(mod, "OFFLOAD_MIN_MB", 0.001)
    assert mod.offload_workspaces(False, set()) == 0
    assert ws.is_dir() and not ws.is_symlink()
    assert mod._upload_ledgers() == []
    mod.reap_transcripts(dry_run=False)
    assert not old.exists()                       # nowhere to move it: the documented age limit
    assert "None" not in capsys.readouterr().out


def test_the_folders_come_from_the_settings(monkeypatch):
    mod = _fresh(monkeypatch, REAPER_OFFLOAD_ROOT="/big/ws", REAPER_TRANSCRIPT_OFFLOAD_ROOT="  ")
    assert mod.OFFLOAD_ROOT == Path("/big/ws") and mod.TRANSCRIPT_OFFLOAD_ROOT is None


def test_a_lost_setting_never_turns_moving_transcripts_into_deleting_them(tmp_path, monkeypatch, capsys):
    """An earlier run moved a workspace to another disk; the setting is gone now."""
    mod = _fresh(monkeypatch)
    old = _old_transcript(mod, tmp_path, monkeypatch)
    (tmp_path / "workspaces" / "thread-web-moved").symlink_to(tmp_path / "other-disk")
    assert mod.reap_transcripts(dry_run=False) == 0
    assert old.exists()
    assert "REAPER_TRANSCRIPT_OFFLOAD_ROOT is not set" in capsys.readouterr().out
