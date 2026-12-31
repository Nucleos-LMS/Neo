"""The systemctl/crontab stand-ins fail CLOSED.

Incident: the stand-ins are scripts in a temp dir. The web app's workspace
hand-off chmods every file under a task workspace to 0644, so with TMPDIR
inside a workspace the scripts lost their exec bit, PATH lookup skipped them
and the machine's REAL systemctl ran. These tests simulate that and the
related failures (bits stripped at creation, stripped mid-session, no usable
dir).

Nothing here may reach the real binaries: PATH is replaced by a directory of
harmless fakes that record a hit, and the tests assert the hit file stays
empty. Each test runs a private install, restoring the session's own shims.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.core import host_isolation as h  # noqa: E402

_REAL_PATH_CHMOD = Path.chmod


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Private install state: fake 'real' binaries only on PATH, no session shims."""
    real = tmp_path / "real"
    real.mkdir()
    hits = tmp_path / "real-hits.txt"
    hits.touch()
    for name in h.SHIMMED_BINARIES:
        f = real / name
        f.write_text(f'#!/bin/sh\necho "REAL {name} $*" >> "{hits}"\nexit 7\n')
        f.chmod(0o755)
    monkeypatch.setenv("PATH", str(real))
    monkeypatch.setenv(h.SHIM_LOG_ENV, "")
    monkeypatch.setattr(h, "_shim_dir", None)
    monkeypatch.setattr(h, "_shim_prev_path", None)
    monkeypatch.setattr(h, "_shim_log", None, raising=False)
    fallbacks = tmp_path / "fallbacks"
    fallbacks.mkdir()
    if hasattr(h, "_fallback_bases"):
        monkeypatch.setattr(h, "_fallback_bases", lambda: [str(fallbacks)])
    primary = tmp_path / "primary"
    primary.mkdir()

    class W:
        pass

    w = W()
    w.real, w.hits, w.primary, w.fallbacks = real, hits, primary, fallbacks
    w.tmp = tmp_path
    return w


def _strip_chmod(monkeypatch, under: Path):
    """Simulate the sweeper: chmod under `under` always ends up 0644."""
    def fake(self, mode, *a, **k):
        if str(self).startswith(str(under)):
            mode = 0o644
        return _REAL_PATH_CHMOD(self, mode, *a, **k)
    monkeypatch.setattr(Path, "chmod", fake)


def _run_by_name(name, *args):
    return subprocess.run([name, *args], capture_output=True, text=True)


def _assert_shim_is_what_runs(w, log):
    resolved = shutil.which("systemctl")
    assert resolved is not None
    assert Path(resolved).parent != w.real, f"systemctl resolves to the fake REAL one: {resolved}"
    proc = _run_by_name("systemctl", "restart", "neo-web")
    assert proc.returncode == 0
    assert "systemctl restart neo-web" in log.read_text()
    proc = _run_by_name("crontab", "-l")
    assert proc.returncode == 0
    assert "crontab -l" in log.read_text()
    assert w.hits.read_text() == "", "the REAL binary ran"


def test_normal_install_resolves_to_working_shims(world):
    log = h.install_path_shims(world.primary)
    assert Path(shutil.which("systemctl")).parent == world.primary / "bin"
    _assert_shim_is_what_runs(world, log)
    h.ensure_path_shims()  # healthy: no-op, no exception
    assert Path(shutil.which("systemctl")).parent == world.primary / "bin"


def test_selftest_does_not_pollute_the_log(world):
    log = h.install_path_shims(world.primary)
    assert log.read_text() == ""


def test_bits_stripped_at_creation_falls_back_to_a_private_dir(world, monkeypatch):
    _strip_chmod(monkeypatch, world.primary)
    log = h.install_path_shims(world.primary)
    resolved = Path(shutil.which("systemctl"))
    assert world.primary not in resolved.parents, "shim left in the dir that cannot hold executables"
    assert os.access(resolved, os.X_OK)
    _assert_shim_is_what_runs(world, log)


def test_bits_stripped_mid_session_are_repaired_before_the_next_test(world):
    h.install_path_shims(world.primary)
    for n in h.SHIMMED_BINARIES:  # what the workspace hand-off does
        os.chmod(world.primary / "bin" / n, 0o644)
    h.ensure_path_shims()
    _assert_shim_is_what_runs(world, Path(os.environ[h.SHIM_LOG_ENV]))


def test_mid_session_strip_that_cannot_be_repaired_aborts(world, monkeypatch):
    h.install_path_shims(world.primary)
    _strip_chmod(monkeypatch, world.tmp)  # nothing can hold executables now
    for n in h.SHIMMED_BINARIES:
        os.chmod(world.primary / "bin" / n, 0o644)
    with pytest.raises(h.HostIsolationError):
        h.ensure_path_shims()
    from _pytest.outcomes import Exit
    with pytest.raises(Exit):
        h.ensure_path_shims_or_exit()
    assert world.hits.read_text() == ""


def test_path_head_lost_mid_session_is_restored(world, monkeypatch):
    h.install_path_shims(world.primary)
    monkeypatch.setenv("PATH", str(world.real))  # something reset PATH
    h.ensure_path_shims()
    _assert_shim_is_what_runs(world, Path(os.environ[h.SHIM_LOG_ENV]))


def test_no_usable_dir_raises_and_leaves_path_alone(world, monkeypatch):
    _strip_chmod(monkeypatch, world.tmp)
    before = os.environ["PATH"]
    with pytest.raises(h.HostIsolationError) as ei:
        h.install_path_shims(world.primary)
    assert "REAL" in str(ei.value)
    assert os.environ["PATH"] == before
    assert h._shim_dir is None
    assert world.hits.read_text() == ""


def test_no_usable_dir_aborts_the_pytest_session(world, monkeypatch):
    _strip_chmod(monkeypatch, world.tmp)
    from _pytest.outcomes import Exit
    with pytest.raises(Exit) as ei:
        h.install_path_shims_or_exit(world.primary)
    assert "REAL" in str(ei.value)
    assert world.hits.read_text() == ""


def test_ensure_is_a_noop_when_nothing_is_installed(world):
    h.ensure_path_shims()
    h.ensure_path_shims_or_exit()
    assert h._shim_dir is None
