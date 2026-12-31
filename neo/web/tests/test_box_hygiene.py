"""The box must not fill up silently again."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools"))

import box_hygiene as bh  # noqa: E402


def _old(p: Path, days: float = 30) -> None:
    t = time.time() - days * 86400
    os.utime(p, (t, t))


def test_disk_status_shape():
    d = bh.disk_status("/")
    assert set(d) == {"disk_free_gb", "disk_pct_free", "disk_low"}
    assert isinstance(d["disk_low"], bool)


def test_tmp_sweep_takes_old_scratch_and_leaves_live_runtime(tmp_path):
    old_scratch = tmp_path / "hileg"; old_scratch.mkdir(); (old_scratch / "x").write_bytes(b"0" * 2048); _old(old_scratch)
    old_file = tmp_path / "alex_video.mp4"; old_file.write_bytes(b"0" * 1024); _old(old_file)
    fresh = tmp_path / "fresh"; fresh.mkdir()
    for keep in ("claude-997", "echo-selfmod", "neo-sessions.sock.d", "systemd-private-abc", "tmux-0"):
        d = tmp_path / keep; d.mkdir(); _old(d)
    out = bh.sweep_tmp(tmp_path, max_age_days=2)
    assert sorted(out["removed"]) == ["alex_video.mp4", "hileg"]
    assert not old_scratch.exists() and not old_file.exists()
    assert fresh.exists() and (tmp_path / "claude-997").exists() and (tmp_path / "echo-selfmod").exists()


def test_workspace_sweep_removes_regenerable_scrap_and_never_the_threads_memory(tmp_path):
    ws = tmp_path / "thread-web-abc"; ws.mkdir()
    (ws / "attachments").mkdir(); (ws / "attachments" / "deck.pdf").write_bytes(b"pdf")
    (ws / "NOTES.md").write_text("durable facts")
    (ws / "task_1.jsonl").write_text("{}")
    (ws / "node_modules").mkdir(); (ws / "node_modules" / "big.js").write_bytes(b"0" * 2_000_000)
    (ws / ".chartenv").mkdir(); (ws / ".chartenv" / "pyvenv.cfg").write_text("home = /usr")
    (ws / "sandbox" / "__pycache__").mkdir(parents=True); (ws / "sandbox" / "__pycache__" / "m.pyc").write_bytes(b"0")
    # a nested venv under attachments must survive: attachments are protected wholesale
    (ws / "attachments" / "node_modules").mkdir(); (ws / "attachments" / "node_modules" / "keep").write_text("k")
    _old(ws, 30)
    out = bh.sweep_workspaces(tmp_path, idle_days=14)
    names = {r.split(" ")[0] for r in out["removed"]}
    assert names == {"thread-web-abc/node_modules", "thread-web-abc/.chartenv", "thread-web-abc/sandbox/__pycache__"}
    assert (ws / "attachments" / "deck.pdf").exists() and (ws / "attachments" / "node_modules" / "keep").exists()
    assert (ws / "NOTES.md").exists() and (ws / "task_1.jsonl").exists()
    assert out["swept"] == 1 and out["freed_mb"] > 0


def test_a_recently_active_workspace_is_left_alone(tmp_path):
    ws = tmp_path / "thread-web-live"; ws.mkdir()
    (ws / "node_modules").mkdir(); (ws / "node_modules" / "x").write_text("x")
    out = bh.sweep_workspaces(tmp_path, idle_days=14)
    assert out["removed"] == [] and (ws / "node_modules" / "x").exists()


def _git(*a, cwd):
    return subprocess.run(["git", *a], cwd=str(cwd), capture_output=True, text=True, check=True).stdout.strip()


def test_a_clone_is_removed_only_when_clean_and_pushed(tmp_path):
    origin = tmp_path / "origin.git"; origin.mkdir(); _git("init", "-q", "--bare", cwd=origin)
    ws = tmp_path / "thread-web-repo"; ws.mkdir()
    clone = ws / "sandbox"; clone.mkdir()
    _git("init", "-q", "-b", "main", cwd=clone); _git("config", "user.email", "t@t", cwd=clone); _git("config", "user.name", "t", cwd=clone)
    (clone / "a").write_text("a"); _git("add", "-A", cwd=clone); _git("commit", "-q", "-m", "a", cwd=clone)
    _git("remote", "add", "origin", str(origin), cwd=clone); _git("push", "-q", "-u", "origin", "main", cwd=clone)
    _old(ws, 30)
    # dirty → kept
    (clone / "b").write_text("uncommitted")
    assert bh.sweep_workspaces(tmp_path, idle_days=14)["removed"] == [] and clone.exists()
    # committed but unpushed → kept
    _git("add", "-A", cwd=clone); _git("commit", "-q", "-m", "b", cwd=clone)
    assert bh.sweep_workspaces(tmp_path, idle_days=14)["removed"] == [] and clone.exists()
    # pushed → removed
    _git("push", "-q", cwd=clone)
    out = bh.sweep_workspaces(tmp_path, idle_days=14)
    assert out["removed"] == ["thread-web-repo/sandbox (clean, pushed clone)"] and not clone.exists()


def test_dry_run_changes_nothing(tmp_path):
    ws = tmp_path / "thread-web-dry"; ws.mkdir(); (ws / "node_modules").mkdir(); (ws / "node_modules" / "x").write_text("x"); _old(ws, 30)
    out = bh.sweep_workspaces(tmp_path, idle_days=14, dry=True)
    assert out["removed"] == ["thread-web-dry/node_modules"] and (ws / "node_modules" / "x").exists()


def test_healthz_reports_disk_without_gating_on_it():
    src = (Path(__file__).resolve().parents[3] / "neo" / "web" / "app.py").read_text()
    body = src[src.index('@app.get("/healthz")'):]
    assert '"disk_free_gb"' in body and '"disk_low"' in body
    assert "ok = db_ok and (stalled is None" in body, "disk must not decide ok — a 503 rolls promotions back"


def test_the_monitor_runs_the_sweep_and_alerts_on_low_disk():
    src = (Path(__file__).resolve().parents[3] / "tools" / "anti_pattern_monitor.py").read_text()
    assert "box_hygiene.run()" in src and 'pattern="low_disk"' in src
