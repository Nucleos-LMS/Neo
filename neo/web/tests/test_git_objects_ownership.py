"""The root-run web app must not leave root-owned paths in the
checkout's .git (root:root .git/objects/<xx> dirs broke every echo-run git
write and the batch promoter misreported it as an empty-files conflict)."""
from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from neo.web.routes import selfmod  # noqa: E402

_SELFMOD_SRC = Path(selfmod.__file__).read_text()
_APP_SRC = (_ROOT / "neo" / "web" / "app.py").read_text()


class _Rec:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_git_run_as_root_drops_to_the_checkout_owner(tmp_path, monkeypatch):
    rec = _Rec()
    monkeypatch.setattr(selfmod.subprocess, "run", rec)
    selfmod._git_run(["merge-tree", "--write-tree", "a", "b"], repo=tmp_path, euid=0)
    (argv, kw), = rec.calls
    st = os.stat(tmp_path)
    assert argv[:2] == ["git", "merge-tree"]
    assert kw["user"] == st.st_uid and kw["group"] == st.st_gid
    assert kw["extra_groups"] == []
    assert kw["env"]["HOME"] == selfmod.pwd.getpwuid(st.st_uid).pw_dir
    assert kw["cwd"] == str(tmp_path)


def test_git_run_unprivileged_is_unchanged(tmp_path, monkeypatch):
    rec = _Rec()
    monkeypatch.setattr(selfmod.subprocess, "run", rec)
    selfmod._git_run(["rev-parse", "HEAD"], repo=tmp_path, euid=1000)
    (_argv, kw), = rec.calls
    assert "user" not in kw and "group" not in kw


def test_every_git_subprocess_in_selfmod_goes_through_the_owner_path():
    """No direct ``subprocess.run(["git", ...])`` outside _git_run. A git call
    that needs the network must use _as_owner (sudo, deploy key); everything
    else uses _git_run. A new raw root git is how .git/objects went root:root."""
    tree = ast.parse(_SELFMOD_SRC)
    offenders = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name == "_git_run":
            continue
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("run", "Popen", "check_output", "call")
                    and node.args and isinstance(node.args[0], ast.List)
                    and node.args[0].elts
                    and isinstance(node.args[0].elts[0], ast.Constant)
                    and node.args[0].elts[0].value == "git"):
                offenders.append(f"{fn.name}:{node.lineno}")
    assert not offenders, offenders


def test_merge_tree_callers_use_git_run(monkeypatch):
    seen = []

    class _EP:
        DEPLOY_BRANCH = "main"

        @staticmethod
        def _is_ancestor(a, b):
            return False

    def fake_git_run(args, **kw):
        seen.append(args[0])
        out = "p1 a b\n" if args[0] == "rev-list" and "--merges" in args else ""
        if args[0] == "rev-list" and "--no-merges" in args:
            out = ""
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(selfmod, "_promoter", lambda: _EP)
    monkeypatch.setattr(selfmod, "_git", lambda *a: "deadbeef")
    monkeypatch.setattr(selfmod, "_git_run", fake_git_run)
    monkeypatch.setattr(selfmod.subprocess, "run",
                        lambda *a, **k: pytest.fail("raw subprocess git from root app"))
    assert selfmod.catch_up_verdict("abc") == "clean"
    _EP._is_ancestor = staticmethod(lambda a, b: True)
    selfmod.moved_only_by_catch_up("aaaa", "bbbb")
    assert seen.count("merge-tree") == 2


def _git_tree(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    g = repo / ".git"
    for d in ("objects/e0", "objects/pack", "refs/heads", "logs/refs", "worktrees/w1", "hooks"):
        (g / d).mkdir(parents=True)
    for f in ("objects/e0/abc", "refs/heads/main", "logs/HEAD", "worktrees/w1/index",
              "index", "config", "hooks/pre-commit"):
        (g / f).write_text("x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("x")
    os.symlink(outside, g / "objects" / "info-link")
    return repo


def test_repair_chowns_only_git_state_and_never_follows_symlinks(tmp_path, monkeypatch):
    repo = _git_tree(tmp_path)
    chowned = []
    monkeypatch.setattr(selfmod.os, "lchown", lambda p, u, g: chowned.append((p, u, g)))
    monkeypatch.setattr(selfmod.os, "chown",
                        lambda *a, **k: pytest.fail("chown follows symlinks; use lchown"))
    # Our files are owned by us; pretend the checkout owner is someone else, so
    # every path under the git state reads as "not the owner's".
    n = selfmod.repair_git_ownership(repo, euid=0, owner=(4242, 4243))
    paths = {Path(p).relative_to(repo / ".git").as_posix() for p, _u, _g in chowned}
    assert n == len(chowned) > 0
    assert all(u == 4242 and g == 4243 for _p, u, g in chowned)
    for want in ("objects", "objects/e0", "objects/e0/abc", "refs/heads/main",
                 "logs/HEAD", "worktrees/w1/index", "index", "objects/info-link"):
        assert want in paths, want
    assert "config" not in paths and "hooks/pre-commit" not in paths
    assert not any(p.startswith("objects/info-link/") for p in paths)
    assert not any("outside" in p for p, _u, _g in chowned)


def test_repair_leaves_owner_owned_paths_alone(tmp_path, monkeypatch):
    repo = _git_tree(tmp_path)
    chowned = []
    monkeypatch.setattr(selfmod.os, "lchown", lambda *a: chowned.append(a))
    me = os.stat(repo)
    assert selfmod.repair_git_ownership(repo, euid=0, owner=(me.st_uid, me.st_gid)) == 0
    assert chowned == []


@pytest.mark.parametrize("kw", [{"euid": 1000, "owner": (4242, 4242)},
                                {"euid": 0, "owner": (0, 0)}])
def test_repair_refuses_when_not_root_or_owner_is_root(tmp_path, monkeypatch, kw):
    repo = _git_tree(tmp_path)
    monkeypatch.setattr(selfmod.os, "lchown", lambda *a: pytest.fail("must not chown"))
    assert selfmod.repair_git_ownership(repo, **kw) == 0


def test_repair_ignores_a_symlinked_gitdir(tmp_path, monkeypatch):
    real = _git_tree(tmp_path)
    repo = tmp_path / "linked"
    repo.mkdir()
    os.symlink(real / ".git", repo / ".git")
    monkeypatch.setattr(selfmod.os, "lchown", lambda *a: pytest.fail("must not chown"))
    assert selfmod.repair_git_ownership(repo, euid=0, owner=(4242, 4242)) == 0


def test_startup_repair_is_fail_open(monkeypatch):
    monkeypatch.setattr(selfmod.os, "geteuid", lambda: 0)
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "placeholder")
    monkeypatch.delenv("GIT_OPTIONAL_LOCKS")

    def boom(*a, **k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(selfmod, "repair_git_ownership", boom)
    selfmod.repair_git_ownership_at_startup()  # must not raise
    assert os.environ.get("GIT_OPTIONAL_LOCKS") == "0"


def test_startup_repair_is_wired_into_app_boot():
    tree = ast.parse(_APP_SRC)
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "repair_git_ownership_at_startup" in names
