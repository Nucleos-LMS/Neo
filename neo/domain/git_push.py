"""git for a turn, without a key: ``app.clone`` reads, ``app.push`` asks.

A push reaches the service as a git bundle (tools/app_push.py makes it). The
service opens it in an empty repository of its own, shows every commit exactly
as stored with its whole patch (a file added in one commit and removed in the
next still goes out), and after the yes pushes that one commit id to that one
branch, only while the branch is where it was when the person was asked.
"""
from __future__ import annotations

import base64
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from neo.core import service_send as S
from neo.domain import app_sends

GIT_TIMEOUT_S = 100
MAX_CLONE = 25_000_000
_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./+-]{0,200}")


class _GitFailed(RuntimeError):
    pass


class _Repo:
    """An empty bare repository that knows one remote. No hooks, no config from
    this machine, and no attributes from the pushed files."""

    def __init__(self, folder: str, address: str, header: str, secrets: tuple[str, ...]):
        self.dir, self.address, self.secrets = folder, address, secrets
        settings = {f"http.{address}.extraHeader": header, "http.followRedirects": "false",
                    "credential.helper": "", "core.hooksPath": "/dev/null",
                    "fetch.fsckObjects": "true", "fetch.fsck.nulInCommit": "error",
                    "gc.auto": "0", "core.quotePath": "true", "protocol.version": "2"}
        # In the environment, so the key is in no argument list and no file.
        self.env = {"PATH": os.environ.get("PATH") or "/usr/bin:/bin", "HOME": folder,
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8",
                    "GIT_ALLOW_PROTOCOL": "https:file", "GIT_CONFIG_COUNT": str(len(settings))}
        for i, (k, v) in enumerate(settings.items()):
            self.env |= {f"GIT_CONFIG_KEY_{i}": k, f"GIT_CONFIG_VALUE_{i}": v}
        self.git("init", "-q", "--bare", "--template=", ".")
        self.git("remote", "add", "origin", address)

    def git(self, *args: str, limit: int = 4 * S.MAX_SHOWN_CHARS) -> str:
        try:
            p = subprocess.run(["git", *args], cwd=self.dir, env=self.env, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=GIT_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise _GitFailed(f"git {args[0]} took too long") from None
        if p.returncode:
            raise _GitFailed(app_sends._scrub(p.stderr.decode("utf-8", "replace"), self.secrets)[-400:])
        if len(p.stdout) > limit:
            raise S.Refused("too_big", "this push is too large to show, so split it into smaller ones", 413)
        return p.stdout.decode("utf-8", "replace")

    def ok(self, *args: str) -> bool:
        try:
            self.git(*args)
            return True
        except _GitFailed:
            return False

    def remote_heads(self) -> tuple[str, dict[str, str]]:
        """(default branch, {branch: commit})."""
        default, heads = "", {}
        for line in self.git("ls-remote", "--symref", "origin", "HEAD", "refs/heads/*",
                             limit=20_000_000).splitlines():
            left, _, ref = line.partition("\t")
            if left.startswith("ref: refs/heads/") and ref == "HEAD":
                default = left[len("ref: refs/heads/"):]
            elif ref.startswith("refs/heads/"):
                heads[ref[len("refs/heads/"):]] = left
        return default, heads

    def fetch(self, branches: list[str]) -> None:
        if branches:
            self.git("fetch", "-q", "--no-tags", "--filter=blob:none", "origin",
                     *[f"+refs/heads/{b}:refs/remotes/origin/{b}" for b in branches])

    def take_bundle(self, data: bytes) -> str:
        """Unpack the turn's bundle; the one commit it brings."""
        path = Path(self.dir) / "turn.bundle"
        path.write_bytes(data)
        heads = [ln.split(" ", 1) for ln in self.git("bundle", "list-heads", str(path)).splitlines()]
        if len(heads) != 1 or not re.fullmatch(r"HEAD|refs/[A-Za-z0-9_./+-]+", heads[0][1]):
            raise S.Refused("bad_bundle", "the bundle must hold exactly one branch")
        self.git("fetch", "-q", "--no-tags", str(path), f"{heads[0][1]}:refs/neo/new")
        return self.git("rev-parse", "--verify", "refs/neo/new^{commit}").strip()


@contextmanager
def _repo(caller: S.Caller | S.Held, slug: str, name: str) -> Iterator[_Repo]:
    api = app_sends._api(slug)
    if api is None or api.git is None:
        raise S.Refused("no_git", f"{slug} has no git here")
    session = app_sends._open(caller, slug, None)
    address, header = api.git(session, name)
    with tempfile.TemporaryDirectory(prefix="neo-app-git-") as d:
        yield _Repo(d, address, header, (*session.secrets, header.partition(": ")[2]))


def _asked(request: dict) -> tuple[str, str]:
    slug = app_sends._call_of({"slug": request.get("slug") or "github"})["slug"]
    name = str(request.get("repo") or "")
    if not _NAME.fullmatch(name) or any(p in (".", "..") for p in name.split("/")):
        raise S.Refused("bad_repo", "repo must be owner/name")
    return slug, name


def _branch(value: object) -> str:
    b = str(value or "")
    if (not _BRANCH.fullmatch(b) or ".." in b or "//" in b or b.endswith((".", "/", ".lock"))
            or b.startswith("refs/")):
        raise S.Refused("bad_branch", "branch must be a plain branch name")
    return b


def _prepare_push(caller: S.Caller, request: dict, files: list[S.File]) -> S.Prepared:
    slug, name = _asked(request)
    branch, force = _branch(request.get("branch")), bool(request.get("force"))
    if len(files) != 1:
        raise S.Refused("bad_bundle", "send the commits as one git bundle (tools/app_push.py)")
    try:
        with _repo(caller, slug, name) as r:
            default, heads = r.remote_heads()
            old = heads.get(branch, "")
            r.fetch(sorted({b for b in (default, branch) if b in heads}))
            new = r.take_bundle(files[0].data)
            if new == old:
                raise S.Refused("nothing_new", f"{branch} is already at this commit")
            known = [c for c in {old, heads.get(default, "")} if c]
            lost = r.git("rev-list", f"{new}..{old}").split() if old else []
            if lost and not force:
                raise S.Refused("not_forward", f"{branch} has {len(lost)} commits this push would drop; "
                                               "bring them in first, or ask with force")
            span = [new, *[f"^{c}" for c in known]]
            commits = r.git("rev-list", "--reverse", *span).split()
            patch = ("-p", "--diff-merges=separate", "--no-ext-diff", "--no-textconv", "--no-renames",
                     "--no-color", "--submodule=short")
            shown = [(f"Commit {i} of {len(commits)}",
                      r.git("show", "--format=raw", "--no-notes", *patch, c, "--"))
                     for i, c in enumerate(commits, 1)]
            stat = r.git("log", "--format=", "--numstat", "--diff-merges=separate", "--no-renames", *span)
    except _GitFailed as e:
        raise S.Refused("git_failed", f"git could not prepare this push: {e}") from None
    binary = sorted({ln.split("\t", 2)[2] for ln in stat.splitlines() if ln.startswith("-\t-\t")})
    paths = {ln.split("\t", 2)[2] for ln in stat.splitlines() if ln.count("\t") >= 2}
    show = [("Repository", name), ("Branch", f"{branch} ({'moves it' if old else 'new branch'})"
                                   + (", the DEFAULT branch" if branch == default else "")),
            ("Goes to commit", new), ("From commit", old or "(none, the branch is new)")]
    api = app_sends._api(slug)
    try:
        def get(path: str) -> dict:
            out = app_sends._read(caller, app_sends._call_of({"slug": slug, "path": path}))
            return out["body"] if out["status"] == 200 and isinstance(out["body"], dict) else {}
        show += [(a, b) for a, b in api.describe(get, "GET", f"/repos/{name}", None)
                 if b and a != "Repository"]
    except Exception:  # noqa: BLE001 - said, not hidden
        show.append(("Note", "Neo could not look up who can see this repository"))
    if lost:
        show.append(("OVERWRITES", f"{len(lost)} commits on {branch} are dropped: " + ", ".join(lost[:50])))
    if any(p.strip('"').startswith(".github/") for p in paths):
        show.append(("Careful", "This changes files under .github, which can run code with the "
                                "repository's own secrets."))
    if binary:
        show.append(("NOT shown here", "These files are not text: " + ", ".join(binary)))
    return S.Prepared(
        account=f"{slug} connection used for {caller.requester}", recipients=[f"{name}, branch {branch}"],
        content={"slug": slug, "repo": name, "branch": branch, "new": new, "old": old},
        show=show + shown, files=files, title=f"Push {len(commits)} commits to {name}")


def _perform_push(held: S.Held) -> dict:
    c = held.content
    ref = f"refs/heads/{c['branch']}"
    try:
        with _repo(held, c["slug"], c["repo"]) as r:
            default, heads = r.remote_heads()
            if heads.get(c["branch"], "") != c["old"]:
                raise S.NotSent(f"{c['branch']} moved after you were asked. Ask again.")
            r.fetch(sorted({b for b in (default, c["branch"]) if b in heads}))
            if r.take_bundle(held.files[0].data) != c["new"]:
                raise S.NotSent("The commits are not the ones you saw.")
            try:
                r.git("push", "-q", "--no-verify", f"--force-with-lease={ref}:{c['old']}", "origin",
                      f"{c['new']}:{ref}")
            except _GitFailed as e:
                now = r.remote_heads()[1].get(c["branch"], "")
                if now == c["old"]:
                    raise S.NotSent(f"{c['repo']} refused the push: {e}") from None
                if now != c["new"]:
                    raise
    except S.Refused as e:
        raise S.NotSent(str(e)) from None
    return {"repo": c["repo"], "branch": c["branch"], "commit": c["new"]}


def _clone(caller: S.Caller, args: dict) -> dict:
    """One branch with its history, as a git bundle."""
    slug, name = _asked(args or {})
    try:
        with _repo(caller, slug, name) as r:
            default, heads = r.remote_heads()
            branch = _branch((args or {}).get("branch") or default)
            if branch not in heads:
                raise S.Refused("no_branch", f"{name} has no branch {branch}", 404)
            r.git("fetch", "-q", "--no-tags", "origin", f"+refs/heads/{branch}:refs/heads/{branch}")
            out = Path(r.dir) / "clone.bundle"
            r.git("bundle", "create", "-q", str(out), f"refs/heads/{branch}")
            if out.stat().st_size > MAX_CLONE:
                raise S.Refused("too_big", f"{name} is too large to copy; read single files through "
                                           f"/repos/{name}/contents/ instead", 413)
            return {"branch": branch, "commit": heads[branch],
                    "bundle_b64": base64.b64encode(out.read_bytes()).decode()}
    except _GitFailed as e:
        raise S.Refused("git_failed", f"git could not read {name}: {e}") from None


S.register_read(S.ReadPath("app.clone", _clone))
S.register(S.SendPath("app.push", _prepare_push, _perform_push, "app"))
