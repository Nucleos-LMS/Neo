"""A push: every commit is shown, one yes moves the branch once, no key leaves."""
from __future__ import annotations

import base64
import json
import subprocess

import pytest

from neo.core import service_send as S
from neo.core.service_api import ServiceApi, Session
from neo.domain import app_sends, git_push

ME = "alex@example.com"
KEY = "invented-git-key-1"
CALLER = S.Caller(None, ME, 7)


def git(cwd, *a):
    return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@example.com", *a], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    far, near = tmp_path / "far.git", tmp_path / "near"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(far))
    git(far, "config", "uploadpack.allowFilter", "true")
    git(tmp_path, "clone", "-q", str(far), str(near))
    git(near, "checkout", "-q", "-B", "main")
    (near / "a.txt").write_text("one\n")
    git(near, "add", ".")
    git(near, "commit", "-qm", "first")
    git(near, "push", "-q", "origin", "main")
    api = ServiceApi(open=lambda p, a: None,
                     git=lambda s, name: (f"file://{far}", f"Authorization: Basic {KEY}"))
    monkeypatch.setattr(app_sends, "_api", lambda slug: api)
    monkeypatch.setattr(app_sends, "_open", lambda c, s, a: Session("Git", "https://git.test", {}, (KEY,)))
    monkeypatch.setattr(app_sends, "_http", lambda *a: (200, b"{}"))
    return far, near


def commit(near, name, text, msg="work"):
    p = near / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text if isinstance(text, bytes) else text.encode())
    git(near, "add", "-A")
    git(near, "commit", "-qm", msg)
    return git(near, "rev-parse", "HEAD")


def bundle(near, *spec):
    out = near.parent / "b.bundle"
    git(near, "update-ref", "refs/heads/up", "HEAD")
    git(near, "bundle", "create", "-q", str(out), "refs/heads/up", *spec)
    return S.File("b.bundle", out.read_bytes())


def prepare(near, branch="work", force=False, spec=("^origin/main",)):
    f = bundle(near, *spec)
    return git_push._prepare_push(CALLER, {"repo": "o/r", "branch": branch, "force": force}, [f])


def held(p):
    return S.Held(id="h", path="app.push", store=None, requester=ME, task_number=7, account=p.account,
                  recipients=p.recipients, content=json.loads(json.dumps(p.content)), files=p.files)


def tip(far, branch):
    r = subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/heads/{branch}"], cwd=far,
                       capture_output=True, text=True)
    return r.stdout.strip()


def test_every_commit_is_shown_even_what_a_later_one_removes(repo):
    far, near = repo
    commit(near, "leak.txt", "private words\n", "add")
    git(near, "rm", "-q", "leak.txt")
    git(near, "commit", "-qm", "remove")
    new = commit(near, ".github/workflows/x.yml", "on: push\n", "flow")
    p = prepare(near)
    text = json.dumps(p.show)
    assert "+private words" in text and "Commit 3 of 3" in text and ".github" in dict(p.show)["Careful"]
    assert KEY not in text and tip(far, "work") == ""
    assert git_push._perform_push(held(p))["commit"] == new and tip(far, "work") == new


def test_a_file_that_is_not_text_is_named(repo):
    far, near = repo
    commit(near, "x.bin", b"\0\1\2")
    assert "x.bin" in dict(prepare(near).show)["NOT shown here"]


def test_attributes_in_the_push_cannot_hide_a_file(repo):
    far, near = repo
    commit(near, ".gitattributes", "*.txt -diff\n")
    commit(near, "b.txt", "hidden words\n")
    assert "+hidden words" in json.dumps(prepare(near).show)


def test_a_branch_that_moved_after_the_yes_is_left_alone(repo):
    far, near = repo
    commit(near, "b.txt", "x\n")
    p = prepare(near, "main")
    git(near, "checkout", "-q", "-B", "other", "origin/main")
    moved = commit(near, "c.txt", "someone else\n")
    git(near, "push", "-q", "origin", "HEAD:main")
    with pytest.raises(S.NotSent, match="moved"):
        git_push._perform_push(held(p))
    assert tip(far, "main") == moved


def test_dropping_commits_must_be_asked_for_and_is_said(repo):
    far, near = repo
    commit(near, "b.txt", "x\n")
    git(near, "push", "-q", "origin", "HEAD:work")
    git(near, "checkout", "-q", "-B", "other", "origin/main")
    commit(near, "c.txt", "y\n")
    with pytest.raises(S.Refused, match="would drop"):
        prepare(near)
    p = prepare(near, force=True)
    assert "1 commits" in dict(p.show)["OVERWRITES"]


def test_a_refused_push_is_not_sent(repo):
    far, near = repo
    commit(near, "b.txt", "x\n")
    p = prepare(near)
    hook = far / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(S.NotSent, match="refused the push"):
        git_push._perform_push(held(p))


@pytest.mark.parametrize("req", [{"repo": "o/r/../x"}, {"repo": "o/.."}, {"repo": "https://x/y"},
                                 {"repo": "o/r", "branch": "--force"}, {"repo": "o/r", "branch": "a..b"},
                                 {"repo": "o/r", "branch": "refs/tags/v1"}, {"repo": "o/r", "branch": "a:b"}])
def test_odd_names_are_refused(repo, req):
    with pytest.raises(S.Refused):
        git_push._prepare_push(CALLER, {"branch": "work", **req}, [S.File("b", b"x")])


def test_a_copy_needs_no_yes_and_holds_no_key(repo, tmp_path):
    far, near = repo
    got = git_push._clone(CALLER, {"repo": "o/r"})
    data = base64.b64decode(got["bundle_b64"])
    (tmp_path / "c.bundle").write_bytes(data)
    git(tmp_path, "clone", "-q", "-b", "main", "c.bundle", "copy")
    assert (tmp_path / "copy" / "a.txt").read_text() == "one\n" and KEY.encode() not in data
