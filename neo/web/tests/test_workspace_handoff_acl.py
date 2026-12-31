"""The task hand-off (_ensure_workspace_owned) must not strip an isolated
turn's write access to its own workspace.

The hand-off chmod'ed every dir 0o755 / file 0o644.
On a path with a POSIX ACL chmod's group bits ARE the ACL mask, so the pool
account's ``user:neo-turn-NN:rwx`` (turn_user.grant_workspace) became
effective r-x on the NEXT message's hand-off — mid-turn, the workspace went
read-only. Guard files (.claude/, CLAUDE.md) carry ``rX`` entries and must
stay read-only to the pool account.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

POOL = "nobody"  # stands in for neo-turn-NN; any existing named user works


@pytest.fixture(autouse=True)
def _service_user_is_me(monkeypatch):
    """The hand-off chowns to the service account; on a test box that is
    whoever runs the suite (no ``neo`` account needs to exist)."""
    import pwd
    monkeypatch.setenv("NEO_USER", pwd.getpwuid(os.getuid()).pw_name)


def _setfacl(*args):
    subprocess.run(["setfacl", *args], check=True, capture_output=True)


def _effective(path, user=POOL):
    """The named user's EFFECTIVE perms (entry & mask) from getfacl."""
    out = subprocess.run(["getfacl", "-p", str(path)],
                         check=True, capture_output=True, text=True).stdout
    entry = mask = None
    for line in out.splitlines():
        line = line.split("#")[0].strip()
        if line.startswith(f"user:{user}:"):
            entry = line.split(":")[2]
        elif line.startswith("mask::"):
            mask = line.split(":")[2]
    assert entry is not None, out
    if mask is None:
        return entry
    return "".join(e if e == m else "-" for e, m in zip(entry, mask))


def _acl_supported(tmp_path):
    if not (shutil.which("setfacl") and shutil.which("getfacl")):
        return False
    probe = tmp_path / "probe"
    probe.write_text("x")
    try:
        _setfacl("-m", f"u:{POOL}:rw", str(probe))
    except (subprocess.CalledProcessError, OSError):
        return False
    finally:
        probe.unlink()
    return True


@pytest.fixture
def granted_ws(tmp_path, monkeypatch):
    if not _acl_supported(tmp_path):
        pytest.skip("setfacl/ACLs unavailable on this filesystem")
    from neo.web.routes import tasks as tasks_mod

    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "notes.md").write_text("x")
    (ws / "out.txt").write_text("x")
    (ws / ".claude").mkdir()
    (ws / ".claude" / "echo_guard.py").write_text("# guard")
    (ws / "CLAUDE.md").write_text("# rules")
    me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    # the shape turn_user.grant_workspace leaves behind
    os.chmod(ws, 0o750)
    for d in (ws, ws / "sub", ws / ".claude"):
        _setfacl("-m", f"u:{POOL}:rwx", "-m", f"d:u:{POOL}:rwx",
                 "-m", f"u:{me}:rwx", "-m", f"d:u:{me}:rwx", str(d))
    for f in (ws / "sub" / "notes.md", ws / "out.txt",
              ws / ".claude" / "echo_guard.py", ws / "CLAUDE.md"):
        _setfacl("-m", f"u:{POOL}:rwx", "-m", f"u:{me}:rwx", str(f))
    _setfacl("-m", f"u:{POOL}:rX", "-m", f"d:u:{POOL}:rX", str(ws / ".claude"))
    for f in (ws / ".claude" / "echo_guard.py", ws / "CLAUDE.md"):
        _setfacl("-m", f"u:{POOL}:rX", str(f))
    monkeypatch.setattr(tasks_mod, "_resolve_workspace", lambda t: ws)
    return tasks_mod, ws


def test_handoff_keeps_pool_account_write(granted_ws):
    tasks_mod, ws = granted_ws
    assert _effective(ws) == "rwx"  # precondition
    tasks_mod._ensure_workspace_owned({"task_number": 4220})
    assert _effective(ws) == "rwx"
    assert _effective(ws / "sub") == "rwx"
    assert _effective(ws / "out.txt")[:2] == "rw"
    assert _effective(ws / "sub" / "notes.md")[:2] == "rw"


def test_handoff_keeps_guard_files_read_only(granted_ws):
    tasks_mod, ws = granted_ws
    tasks_mod._ensure_workspace_owned({"task_number": 4220})
    assert _effective(ws / ".claude") == "r-x"
    assert _effective(ws / ".claude" / "echo_guard.py") == "r--"
    assert _effective(ws / "CLAUDE.md") == "r--"


def test_handoff_does_not_reopen_granted_root_to_others(granted_ws):
    """grant_workspace makes the root 0o750; the hand-off used to make it
    0o755, so every other pool account could list and read the tree."""
    tasks_mod, ws = granted_ws
    tasks_mod._ensure_workspace_owned({"task_number": 4220})
    assert ws.stat().st_mode & 0o007 == 0
    assert ws.stat().st_mode & 0o700 == 0o700  # owner untouched


def test_handoff_is_idempotent_and_repairs_a_clipped_mask(granted_ws):
    """A workspace already clipped by an older hand-off is repaired."""
    tasks_mod, ws = granted_ws
    os.chmod(ws, 0o755)                      # what the old code left
    os.chmod(ws / "out.txt", 0o644)
    assert _effective(ws) == "r-x"
    for _ in range(2):
        tasks_mod._ensure_workspace_owned({"task_number": 4220})
    assert _effective(ws) == "rwx"
    assert _effective(ws / "out.txt")[:2] == "rw"
    assert _effective(ws / "CLAUDE.md") == "r--"


def test_plain_paths_keep_the_old_modes(tmp_path, monkeypatch):
    """No ACL → exactly the historical 0o755 / 0o644."""
    from neo.web.routes import tasks as tasks_mod

    ws = tmp_path / "plain"
    (ws / "d").mkdir(parents=True)
    (ws / "d" / "f.txt").write_text("x")
    os.chmod(ws, 0o700)
    os.chmod(ws / "d" / "f.txt", 0o600)
    monkeypatch.setattr(tasks_mod, "_resolve_workspace", lambda t: ws)
    tasks_mod._ensure_workspace_owned({"task_number": 1})
    assert ws.stat().st_mode & 0o777 == 0o755
    assert (ws / "d").stat().st_mode & 0o777 == 0o755
    assert (ws / "d" / "f.txt").stat().st_mode & 0o777 == 0o644


# --- execute bits survive the hand-off (exec-bits) -----------------
# The hand-off used to chmod every regular file 0o644, so scripts, venv tools,
# git hooks and node_modules binaries lost +x in the middle of a task.

def _plain_ws(tmp_path, monkeypatch):
    from neo.web.routes import tasks as tasks_mod

    ws = tmp_path / "xws"
    (ws / "bin").mkdir(parents=True)
    monkeypatch.setattr(tasks_mod, "_resolve_workspace", lambda t: ws)
    return tasks_mod, ws


def _mk(path, mode, body=b"#!/bin/sh\n"):
    path.write_bytes(body)
    os.chmod(path, mode)
    return path


def test_handoff_keeps_script_exec_bits(tmp_path, monkeypatch):
    tasks_mod, ws = _plain_ws(tmp_path, monkeypatch)
    pub = _mk(ws / "run.sh", 0o755)
    priv = _mk(ws / "bin" / "private.sh", 0o700)
    tasks_mod._ensure_workspace_owned({"task_number": 1})
    assert pub.stat().st_mode & 0o777 == 0o755
    # private script: still executable by its owner, no x handed to others
    m = priv.stat().st_mode & 0o777
    assert m & 0o100 and not m & 0o011


def test_handoff_never_adds_exec(tmp_path, monkeypatch):
    tasks_mod, ws = _plain_ws(tmp_path, monkeypatch)
    a = _mk(ws / "a.txt", 0o600)
    b = _mk(ws / "b.txt", 0o644)
    c = _mk(ws / "c.txt", 0o664)
    tasks_mod._ensure_workspace_owned({"task_number": 1})
    for f in (a, b, c):
        assert f.stat().st_mode & 0o777 == 0o644


def test_handoff_strips_setid_and_sticky(tmp_path, monkeypatch):
    tasks_mod, ws = _plain_ws(tmp_path, monkeypatch)
    f = _mk(ws / "suid.sh", 0o755)
    os.chmod(f, 0o7755)
    tasks_mod._ensure_workspace_owned({"task_number": 1})
    assert f.stat().st_mode & 0o7777 == 0o755


def test_handoff_symlink_target_untouched_and_dirs_still_755(tmp_path, monkeypatch):
    tasks_mod, ws = _plain_ws(tmp_path, monkeypatch)
    outside = _mk(tmp_path / "python3.12", 0o755)
    (ws / "bin" / "python3").symlink_to(outside)
    tool = _mk(ws / "bin" / "tool", 0o750)
    os.chmod(ws / "bin", 0o700)
    tasks_mod._ensure_workspace_owned({"task_number": 1})
    assert outside.stat().st_mode & 0o777 == 0o755
    assert (ws / "bin" / "python3").is_symlink()
    assert (ws / "bin").stat().st_mode & 0o777 == 0o755
    assert tool.stat().st_mode & 0o100


def test_handoff_acl_file_keeps_exec_only_if_it_had_it(granted_ws):
    tasks_mod, ws = granted_ws
    script = ws / "sub" / "go.sh"
    script.write_text("#!/bin/sh\n")
    os.chmod(script, 0o755)
    _setfacl("-m", f"u:{POOL}:rwx", str(script))
    tasks_mod._ensure_workspace_owned({"task_number": 4220})
    assert script.stat().st_mode & 0o100
    assert _effective(script) == "rwx"
    # a non-executable file with an rwx grant must not become executable
    assert not (ws / "out.txt").stat().st_mode & 0o100
    assert _effective(ws / "out.txt") == "rw-"
