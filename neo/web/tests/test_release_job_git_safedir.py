"""Release job git calls survive a root publisher over an echo-owned repo.

cut-beta-20261210T230858Z-1362925 failed "desktop is not in commit" when the
real error was git's dubious-ownership refusal (rc 128). Every git call in the
cut path must pass ``-c safe.directory=*``, and desktop_cache_key must only
say "not in commit" when git says the path is missing.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for p in (str(REPO_ROOT), str(REPO_ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.release import desktop_local as dl  # noqa: E402
from neo.release import job as rj  # noqa: E402
import neo_release as nr  # noqa: E402

SAFE = ["-c", "safe.directory=*"]


def _has_safe(argv) -> bool:
    argv = list(argv)
    return any(argv[i:i + 2] == SAFE for i in range(len(argv) - 1))


class _Rec:
    def __init__(self, rc=0, out="", err=""):
        self.calls, self.rc, self.out, self.err = [], rc, out, err

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self.rc, self.out, self.err)


def test_job_git_passes_safe_directory(monkeypatch):
    rec = _Rec(out="abc\n")
    monkeypatch.setattr(rj.subprocess, "run", rec)
    rj._git("rev-parse", "HEAD")
    assert rec.calls and rec.calls[0][0] == "git" and _has_safe(rec.calls[0])


def test_desktop_cache_key_passes_safe_directory(monkeypatch):
    rec = _Rec(out="tree\n")
    monkeypatch.setattr(rj.subprocess, "run", rec)
    rj.desktop_cache_key("a" * 40)
    assert rec.calls and all(_has_safe(c) for c in rec.calls)


def test_dubious_ownership_is_not_reported_as_missing_path(monkeypatch):
    err = ("fatal: detected dubious ownership in repository at '/x'\n"
           "To add an exception for this directory, call:\n")
    monkeypatch.setattr(rj.subprocess, "run", _Rec(rc=128, err=err))
    with pytest.raises(rj.DesktopBuildError) as ei:
        rj.desktop_cache_key("a" * 40)
    msg = str(ei.value)
    assert "not in commit" not in msg
    assert "dubious ownership" in msg and "rc=128" in msg


@pytest.mark.parametrize("err", [
    "fatal: path 'desktop' does not exist in 'abc'",
    "fatal: path 'desktop' exists on disk, but not in 'abc'",
])
def test_missing_path_still_says_not_in_commit(monkeypatch, err):
    monkeypatch.setattr(rj.subprocess, "run", _Rec(rc=128, err=err))
    with pytest.raises(rj.DesktopBuildError, match="not in commit"):
        rj.desktop_cache_key("a" * 40)


def test_real_repo_missing_path_and_present_path(tmp_path, monkeypatch):
    g = ["git", "-C", str(tmp_path)]
    subprocess.run([*g, "init", "-q"], check=True)
    (tmp_path / "f.txt").write_text("x")
    subprocess.run([*g, "add", "f.txt"], check=True)
    subprocess.run([*g, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
                    "-qm", "c"], check=True)
    sha = subprocess.run([*g, "rev-parse", "HEAD"], capture_output=True,
                         text=True, check=True).stdout.strip()
    monkeypatch.setattr(rj, "REPO", tmp_path)
    assert rj._git("rev-parse", f"{sha}:f.txt").returncode == 0
    with pytest.raises(rj.DesktopBuildError, match="not in commit"):
        rj.desktop_cache_key(sha)  # desktop/ is absent from this commit


def test_desktop_local_version_passes_safe_directory(monkeypatch):
    rec = _Rec(rc=1)
    monkeypatch.setattr(subprocess, "run", rec)
    dl.desktop_version_at("a" * 40)
    assert rec.calls and _has_safe(rec.calls[0])


def test_neo_release_git_passes_safe_directory(monkeypatch):
    rec = _Rec(out="ok")
    monkeypatch.setattr(nr.subprocess, "run", rec)
    nr._git(Path("/nonexistent"), "rev-parse", "HEAD")
    assert rec.calls and _has_safe(rec.calls[0])


def test_cut_path_source_has_no_bare_git_argv():
    """Every git argv literal in the cut path goes through safe.directory."""
    for rel in ("neo/release/job.py", "neo/release/desktop_local.py",
                "tools/neo_release.py"):
        src = (REPO_ROOT / rel).read_text()
        assert '["git", "-C"' not in src, rel
