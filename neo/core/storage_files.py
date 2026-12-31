"""Looking at files before they are deleted: how old, how big, saved elsewhere?

Shared by the job runner (neo/core/job_scratch.py) and the cleaner
(neo/core/storage_clean.py). When something cannot be proven, the answer is the
one that keeps the files. Standard library only.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

CACHES = {"node_modules", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox"}
BUILDS = {"dist", "build"}
TRASH = ".neo-trash-"
GIT = ["git", "--no-optional-locks", "-c", "safe.directory=*"]


def _git(cwd, *a, timeout=120):
    return subprocess.run([*GIT, "-C", str(cwd), *a], capture_output=True, text=True,
                          errors="surrogateescape", timeout=timeout)


def last_touch(p: Path, cap: int = 5000, ours=()) -> float:
    """Newest change or read among up to ``cap`` entries. Git's own folder
    counts for changes only: looking at a checkout reads it. ``ours`` are the
    (start, end) times of the cleaner's own looks: a read then is no use."""
    newest, n = 0.0, 0
    for root, dirs, files in os.walk(p):
        in_git = "/.git" in root[len(str(p)):] + "/"
        for name in [None, *files]:
            try:
                st = os.lstat(root if name is None else os.path.join(root, name))
            except OSError:
                continue
            read = 0.0 if name is None or in_git else st.st_atime
            if read > newest and any(a <= read <= b for a, b in ours):
                read = 0.0
            newest = max(newest, st.st_mtime, st.st_ctime, read)
            n += 1
        if n >= cap:
            break
    return newest or time.time()


def _rebuildable(rel: str) -> bool:
    parts = [x for x in rel.strip('"').split("/") if x]
    return bool(parts) and (any(x in CACHES or x in BUILDS or x in (".venv", "venv") or
                                x.endswith(".egg-info") for x in parts)
                            or parts[-1].endswith(".pyc") or parts[-1] == ".DS_Store")


def checkout_is_saved(repo: Path) -> bool:
    """True when deleting this checkout loses nothing: no change, no stash, no
    commit missing from its remote, and no ignored file worth keeping."""
    try:
        if (repo / ".gitmodules").exists():
            return False
        st = _git(repo, "status", "--porcelain", "--ignored", "--untracked-files=all")
        if st.returncode != 0:
            return False
        for line in st.stdout.splitlines():
            if not line.startswith("!! ") or not _rebuildable(line[3:]):
                return False
        if (repo / ".git").is_file():  # a linked worktree: commits live in its parent
            r = _git(repo, "for-each-ref", "--contains", "HEAD", "--count=1",
                     "refs/heads", "refs/remotes", "refs/tags")
            return r.returncode == 0 and bool(r.stdout.strip())
        wt = repo / ".git" / "worktrees"
        if wt.is_dir() and any(wt.iterdir()):
            return False
        if _git(repo, "rev-parse", "-q", "--verify", "refs/stash").returncode == 0:
            return False
        un = _git(repo, "log", "--oneline", "-1", "HEAD", "--branches", "--not", "--remotes")
        if un.returncode != 0 or un.stdout.strip():
            return False
        urls = _git(repo, "config", "--get-regexp", r"^remote\..*\.url$").stdout.split("\n")
        urls = [u.split(" ", 1)[1] for u in urls if " " in u]
        if not urls:
            return False
        for u in urls:
            local = u[7:] if u.startswith("file://") else u if u.startswith(("/", ".")) else None
            if local is None:
                continue
            real = os.path.realpath(os.path.join(repo, local))
            here = os.path.realpath(repo)
            if (not os.path.isdir(real) or real.startswith(here + "/")
                    or (real.startswith("/tmp/") and not here.startswith("/tmp/"))):
                return False
            # The source may have lost a branch since: all that is here must
            # still be on a branch or tag there.
            refs = _git(repo, "for-each-ref", "--format=%(objectname)")
            here_now = {_git(repo, "rev-parse", "HEAD").stdout.strip(), *refs.stdout.split()} - {""}
            if refs.returncode != 0 or not here_now:
                return False
            lost = _git(real, "rev-list", "-1", *sorted(here_now),
                        "--not", "--branches", "--tags", "--remotes")
            if lost.returncode != 0 or lost.stdout.strip():
                return False
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _merged_into_remote(repo: Path) -> bool:
    """HEAD is already part of the main branch of its local remote."""
    url = _git(repo, "config", "--get", "remote.origin.url").stdout.strip()
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return bool(head) and os.path.isdir(url) and _git(
        url, "merge-base", "--is-ancestor", head, "HEAD").returncode == 0





def delete_tree(p: Path) -> None:
    """Delete a folder however deep it is. ``shutil.rmtree`` calls itself once
    per level and dies near 1000 levels, which ended the whole cleaning. What
    cannot be deleted stays; a link is never followed."""
    if os.path.islink(p) or not os.path.isdir(p):
        return
    subprocess.run(["rm", "-rf", "--", os.path.abspath(p)], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def remove_tree(p: Path) -> int:
    """Delete a folder; returns the bytes it held. Renamed first, so nothing
    can find a half-deleted folder; a crash leaves trash the next run takes."""
    size = tree_bytes(p)
    trash = p if p.name.startswith(TRASH) else p.with_name(f"{TRASH}{os.getpid()}-{p.name}")
    if trash != p:
        os.rename(p, trash)
    delete_tree(trash)
    return size - (tree_bytes(trash) if trash.exists() else 0)


def tree_bytes(p: Path) -> int:
    """Bytes on disk that go away with this tree (hard links kept elsewhere
    do not)."""
    total = 0
    seen: dict[int, list[int]] = {}
    for root, _dirs, files in os.walk(p):
        for f in files:
            try:
                st = os.lstat(os.path.join(root, f))
            except OSError:
                continue
            if st.st_nlink > 1:
                e = seen.setdefault(st.st_ino, [st.st_nlink, 0, st.st_blocks * 512])
                e[1] += 1
            else:
                total += st.st_blocks * 512
    return total + sum(b for n, got, b in seen.values() if got >= n)
