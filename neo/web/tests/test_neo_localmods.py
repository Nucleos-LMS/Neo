"""tools/neo_localmods.py: vendor/local patch queue, replay classification.

Throwaway bare repos under tmp_path only; no network, no DB.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("neo_localmods", ROOT / "tools" / "neo_localmods.py")
lm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lm)


def _release(tmp: Path, version: str, files: dict[str, str]) -> Path:
    d = tmp / "releases" / f"neo-{version}"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    for rel, body in files.items():
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    (d / "MANIFEST.json").write_text(json.dumps({"version": version}))
    return d


BASE = {"app.py": "a = 1\nb = 2\nc = 3\n", "web/dist/index.html": "<p>v1</p>\n",
        ".gitignore": "web/dist/\n"}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("NEO_LOCALMODS_REPO", raising=False)
    monkeypatch.delenv("NEO_LOCALMODS_TREES", raising=False)
    return lm.repo_path()


def _mod(tmp, release, name, edit):
    """Edit the CURRENT local tree (as an instance's selfmod would) and record it."""
    work = tmp / "work"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir()
    arc = subprocess.run(["git", "--git-dir", str(lm.repo_path()), "archive", "local"],
                         capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(work)], input=arc, check=True)
    edit(work)
    return lm.record(work, name)


def test_import_is_idempotent_and_ships_ignored_build_files(tmp_path, repo):
    r1 = _release(tmp_path, "2026.11.09.1", BASE)
    (r1 / ".venv").mkdir()
    (r1 / ".venv" / "junk").write_text("x")
    a = lm.import_release(r1)
    assert a["created"] and a["version"] == "2026.11.09.1"
    files = lm.git(repo, "ls-tree", "-r", "--name-only", "vendor").stdout.split()
    assert "web/dist/index.html" in files          # .gitignore'd build output is kept
    assert not any(f.startswith(".venv") for f in files)
    b = lm.import_release(r1)
    assert not b["created"] and b["vendor"] == a["vendor"]
    assert lm.status(repo)["vendor"] == "2026.11.09.1"


def test_version_is_immutable(tmp_path, repo):
    lm.import_release(_release(tmp_path, "2026.11.09.1", BASE))
    lm.import_release(_release(tmp_path, "2026.11.09.2", {**BASE, "x.py": "1\n"}))
    with pytest.raises(lm.ModsError, match="immutable"):
        lm.import_release(_release(tmp_path, "2026.11.09.1", {**BASE, "y.py": "2\n"}))


def test_replay_classifies_applied_upstream_conflict(tmp_path, repo):
    r1 = _release(tmp_path, "2026.11.09.1", BASE)
    lm.import_release(r1)
    _mod(tmp_path, r1, "tweak a", lambda w: (w / "app.py").write_text("a = 10\nb = 2\nc = 3\n"))
    _mod(tmp_path, r1, "add note", lambda w: (w / "NOTE.md").write_text("ours\n"))
    _mod(tmp_path, r1, "tweak c", lambda w: (w / "app.py").write_text("a = 10\nb = 2\nc = 30\n"))
    assert [m["name"] for m in lm.list_mods(repo)] == ["tweak a", "add note", "tweak c"]

    # Release 2 upstreams "add note" verbatim and leaves app.py alone.
    r2 = _release(tmp_path, "2026.11.10.1", {**BASE, "NOTE.md": "ours\n"})
    out = lm.replay(r2, allowed=True)
    assert out["ok"], out
    assert [(m["name"], m["state"]) for m in out["mods"]] == [
        ("tweak a", "applied"), ("add note", "already-upstream"), ("tweak c", "applied")]
    tree = Path(out["tree"])
    assert (tree / "app.py").read_text() == "a = 10\nb = 2\nc = 30\n"
    assert (tree / "web/dist/index.html").is_file()

    # Release 3 rewrites the line "tweak a" touched -> conflict, no tree.
    r3 = _release(tmp_path, "2026.11.11.1", {**BASE, "NOTE.md": "ours\n",
                                              "app.py": "a = 99\nb = 2\nc = 3\n"})
    bad = lm.replay(r3, allowed=True)
    assert not bad["ok"] and bad["tree"] is None
    states = {m["name"]: m["state"] for m in bad["mods"]}
    assert states["tweak a"] == "conflict" and states["add note"] == "already-upstream"
    assert "app.py" in next(m for m in bad["mods"] if m["name"] == "tweak a")["files"]
    assert not (lm.trees_dir(repo) / "neo-2026.11.11.1").exists()


def test_no_mods_means_no_tree_and_gate_off_skips(tmp_path, repo):
    r1 = _release(tmp_path, "2026.11.09.1", BASE)
    assert lm.replay(r1, allowed=True) == {"ok": True, "mods": [], "tree": None,
                                           "version": "2026.11.09.1"}
    off = lm.replay(r1, allowed=False)
    assert off["ok"] and off["tree"] is None and off["skipped"]


def test_unreadable_gate_refuses(tmp_path, repo, monkeypatch):
    monkeypatch.setattr(lm, "mods_allowed", lambda: None)
    out = lm.replay(_release(tmp_path, "2026.11.09.1", BASE))
    assert out["ok"] is False and "allow_neo_mods" in out["error"]


def test_accept_moves_local_and_replay_stays_idempotent(tmp_path, repo):
    r1 = _release(tmp_path, "2026.11.09.1", BASE)
    lm.import_release(r1)
    _mod(tmp_path, r1, "tweak a", lambda w: (w / "app.py").write_text("a = 10\nb = 2\nc = 3\n"))
    r2 = _release(tmp_path, "2026.11.10.1", {**BASE, "new.py": "n\n"})
    first = lm.replay(r2, allowed=True)
    again = lm.replay(r2, allowed=True)
    assert first["ok"] and again["ok"] and again["mods"][0]["state"] == "applied"
    lm.accept("2026.11.10.1")
    mods = lm.list_mods(repo)
    assert [m["name"] for m in mods] == ["tweak a"]   # rebased mod, still exactly one
    assert lm.git(repo, "merge-base", "--is-ancestor", "vendor", "local", check=False).returncode == 0


def test_record_needs_import_and_a_name(tmp_path, repo):
    r1 = _release(tmp_path, "2026.11.09.1", BASE)
    with pytest.raises(lm.ModsError):
        lm.record(r1, "x")
    lm.import_release(r1)
    with pytest.raises(lm.ModsError):
        lm.record(r1, "  ")
    assert lm.record(r1, "noop")["recorded"] is False


def test_cli_json_contract_for_updater(tmp_path, repo):
    r1 = _release(tmp_path, "2026.11.09.1", BASE)
    lm.import_release(r1)
    _mod(tmp_path, r1, "tweak a", lambda w: (w / "app.py").write_text("a = 10\nb = 2\nc = 3\n"))
    r2 = _release(tmp_path, "2026.11.10.1", {**BASE, "app.py": "a = 5\nb = 2\nc = 3\n"})
    p = subprocess.run([sys.executable, str(ROOT / "tools" / "neo_localmods.py"), "--repo", str(repo),
                        "status", "--json"], capture_output=True, text=True)
    assert p.returncode == 0 and json.loads(p.stdout)["mods"][0]["name"] == "tweak a"
    # The library entry point with the gate on, as the CLI runs it for B:
    out = lm.replay(r2, allowed=True)
    assert set(out) >= {"ok", "mods", "tree"} and out["ok"] is False
    assert all(set(m) >= {"name", "state"} for m in out["mods"])


@pytest.mark.parametrize("euid,owner,drops", [(0, 990, True), (0, 0, False), (990, 990, False)])
def test_started_as_root_it_carries_on_as_the_data_owner(tmp_path, monkeypatch, euid, owner, drops):
    """An older updater runs this file as root. A repo root made is one Neo
    cannot write, and every change it ships would then be refused."""
    import types
    data = tmp_path / "data"
    data.mkdir()
    calls = []
    real = Path.stat
    monkeypatch.setattr(lm.Path, "stat", lambda self, **k: types.SimpleNamespace(st_uid=owner)
                        if self == data else real(self, **k))
    monkeypatch.setattr(lm.Path, "exists", lambda self: True)
    monkeypatch.setattr(lm.os, "geteuid", lambda: euid)
    monkeypatch.setattr(lm.pwd, "getpwuid", lambda u: types.SimpleNamespace(
        pw_name="neo", pw_gid=991, pw_dir="/service-home"))
    for f in ("initgroups", "setgid", "setuid"):
        monkeypatch.setattr(lm.os, f, lambda *a, _f=f: calls.append((_f, *a)))
    for name in ("HOME", "USER", "LOGNAME"):      # leave_root sets them for the whole process
        monkeypatch.setenv(name, "/admin-home")
    lm.leave_root(data / "src.git")
    assert calls == ([("initgroups", "neo", 991), ("setgid", 991), ("setuid", 990)] if drops else [])
    assert lm.os.environ["HOME"] == ("/service-home" if drops else "/admin-home")


def test_the_command_line_leaves_root_before_touching_the_repo(tmp_path, repo, monkeypatch):
    seen = []
    monkeypatch.setattr(lm, "leave_root", lambda r: seen.append((r, r.exists())))
    r1 = _release(tmp_path, "2026.11.09.1", BASE)
    assert lm.main(["import-release", "--release-dir", str(r1), "--json"]) == 0
    assert seen == [(repo, False)]


def test_no_child_is_started_on_the_terminal():
    """An administrator may run this after dropping to Neo's account, which can take over its children."""
    r = lm._run([sys.executable, "-c", "import os, sys; print(os.getsid(0) == os.getpid(), repr(sys.stdin.read()))"],
                capture_output=True, text=True)
    assert r.stdout == "True ''\n"
    assert lm._run(["cat"], input=b"x", capture_output=True).stdout == b"x"
    # What runs in the sandbox (_BUILD) has no terminal to keep away from.
    src = (ROOT / "tools" / "neo_localmods.py").read_text().replace(lm._BUILD, "")
    assert src.count("subprocess.run(") == 1 and "Popen(" not in src


def _commit(repo, tree_of, parents, **files):
    """A commit with the tree of TREE_OF plus FILES, on PARENTS."""
    idx = {"GIT_INDEX_FILE": str(repo / "tmp.index")}
    lm.git(repo, "read-tree", tree_of, env=idx)
    for name, body in files.items():
        blob = subprocess.run(["git", "--git-dir", str(repo), "hash-object", "-w", "--stdin"],
                              input=body, capture_output=True, text=True, check=True).stdout.strip()
        lm.git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}.py", env=idx)
    tree = lm.git(repo, "write-tree", env=idx).stdout.strip()
    who = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER")
           for k, v in (("NAME", "t"), ("EMAIL", "t@example.com"))}
    return lm.git(repo, "commit-tree", tree, *[x for p in parents for x in ("-p", p)],
                  "-m", "c", env=who).stdout.strip()


def test_made_of_names_every_merged_change_and_refuses_anything_else(tmp_path, repo):
    ver = "2026.11.09.1"
    lm.import_release(_release(tmp_path, ver, BASE))
    top = lm._rev(repo, f"refs/tags/vendor/{ver}")
    one = _commit(repo, top, [top], one="1\n")
    two = _commit(repo, top, [top], two="2\n")
    m1 = _commit(repo, one, [top, one])
    m2 = _commit(repo, m1, [m1, two], two="2\n")
    assert lm.made_of(m1, ver) == [one]
    assert lm.made_of(m2, ver) == [two, one]
    for bad in (one,                                                # no merge
                _commit(repo, one, [top, one], extra="x\n"),        # a merge with more in it
                _commit(repo, m1, [m1, two], two="2\n", evil="x\n"),
                _commit(repo, m1, [_commit(repo, m1, [m1], sly="x\n"), two], sly="x\n", two="2\n")):
        with pytest.raises(lm.ModsError):
            lm.made_of(bad, ver)
