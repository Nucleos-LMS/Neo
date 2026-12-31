"""An installed Neo and its own changes: the rules that keep root safe.

The updater (root) builds ``<release>+local.N`` from the signed release plus a
tar the service user wrote. These pin what it refuses, how versions order, and
what is kept on disk. The whole path runs for real in
test_installed_neo_e2e.py.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web.tests.test_neo_localmods import BASE, _release, lm, repo  # noqa: E402,F401
from neo.web.tests.test_neo_update import env, first, nu  # noqa: E402,F401

ROOT = Path(__file__).resolve().parents[3]
HEAD = "a" * 40
V1 = "2026.11.09.1"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_t_{name}", ROOT / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# -- one list of protected files ---------------------------------------------

def test_both_copies_of_the_protected_list_agree():
    assert nu.PROTECTED == lm.PROTECTED
    paths = ["neo/install/neo_update.py", "deploy/x.service", "MANIFEST.json", ".neo-layout",
             ".git/config", "a/.git/x", ".venv/bin/python", "neo/channels/voice/.venv/x",
             "requirements.txt", "neo/channels/voice/requirements-lock.txt",
             "neo/web/app.py", "neo/installer.py", "deployment.md", "web/src/App.tsx",
             "requirements.txt.md"]
    want = paths[:10]
    assert nu.protected_paths(paths) == lm.protected_paths(paths) == want


WEB_LISTS = ["web/package.json", "web/package-lock.json", "web/.npmrc",
             "web/native-auth-session/package.json"]


@pytest.mark.parametrize("path", WEB_LISTS)
def test_a_change_cannot_bring_in_web_packages(clash, path):
    """Building a change installs and runs what these files name."""
    c = clash
    had = _commit(c.repo, [c.mine], {path: "{}"})
    edit = _commit(c.repo, [had], {path: '{"dependencies": {"x": "1"}}'})
    assert lm.release_only_changes(c.repo, had, edit) == [path]
    with pytest.raises(c.pkg.Refused, match="only a Neo release may change"):
        c.pkg.check_paths(c.repo, had, edit)
    # taking the list away makes npm fetch the newest of everything
    assert lm.release_only_changes(c.repo, had, c.mine) == [path]
    # an ordinary change to the web app still passes
    src = _commit(c.repo, [had], {"web/src/App.tsx": "x"})
    c.pkg.check_paths(c.repo, had, src)


@pytest.mark.parametrize("path", [*WEB_LISTS, "web/.gitattributes"])
def test_a_proposed_change_naming_web_packages_is_refused_before_anyone_is_asked(monkeypatch, path):
    from neo.core import neo_change
    monkeypatch.setattr(neo_change, "_may", lambda *_a: None)
    who = types.SimpleNamespace(requester="o@example.com", store=None, task_number=1)

    def ask(name):
        patch = f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-a\n+b\n"
        return neo_change._prepare(who, {"name": "tidy", "message": "Tidy", "patch": patch}, None)
    with pytest.raises(neo_change.Refused) as e:
        ask(path)
    assert path in str(e.value)
    ask("web/src/App.tsx")


def test_a_change_cannot_hide_the_package_list_from_the_build(clash):
    """`git archive` leaves out what a .gitattributes marks export-ignore; without
    its list, npm installs the newest of everything."""
    c = clash
    sha = _commit(c.repo, [c.mine], {"web/.gitattributes": "package-lock.json export-ignore\n"})
    with pytest.raises(c.pkg.Refused, match="web/.gitattributes"):
        c.pkg.check_paths(c.repo, c.mine, sha)


# -- a hostile tar ------------------------------------------------------------

def _tar(path: Path, members, *, info=None, first=True) -> Path:
    """MEMBERS: (name, bytes) or a ready TarInfo."""
    with tarfile.open(path, "w") as tf:
        if first:
            body = json.dumps({"head": HEAD, "base": V1, "delete": [], **(info or {})}).encode()
            ti = tarfile.TarInfo("delta.json")
            ti.size = len(body)
            tf.addfile(ti, io.BytesIO(body))
        for m in members:
            if isinstance(m, tarfile.TarInfo):
                tf.addfile(m)
            else:
                ti = tarfile.TarInfo(m[0])
                ti.size = len(m[1])
                tf.addfile(ti, io.BytesIO(m[1]))
    return path


def _special(name, kind, link=""):
    ti = tarfile.TarInfo(name)
    ti.type, ti.linkname = kind, link
    return ti


@pytest.fixture
def base(env):                                                          # noqa: F811
    first(env)
    env.base = env.L.current_release()
    return env


def test_a_clean_change_composes_and_leaves_the_release_alone(base, tmp_path):
    before = (base.base / "neo/web/app.py").read_bytes()
    d = _tar(tmp_path / "d", [("files/neo/web/app.py", b"X = 1\n"), ("files/neo/new.py", b"Y = 2\n")])
    tree, man = nu.compose_local(base.L, base.base, HEAD, d)
    assert tree.name == man["version"] == f"{V1}+local.1"
    assert man["local"]["base"] == V1 and man["local"]["head"] == HEAD
    assert (tree / "neo/web/app.py").read_bytes() == b"X = 1\n"
    assert man["files_sha256"]["neo/new.py"] == nu.sha256_file(tree / "neo/new.py")
    assert (base.base / "neo/web/app.py").read_bytes() == before
    assert not nu.read_manifest(base.base).get("local")


@pytest.mark.parametrize("member", [
    ("files/../../escape", b"x"),
    ("files//etc/passwd", b"x"),
    ("files/neo/./x.py", b"x"),
    ("files/a\\b", b"x"),
    ("/etc/passwd", b"x"),
    ("outside.py", b"x"),
    ("files/neo/install/neo_update.py", b"x"),
    ("files/deploy/neo.service", b"x"),
    ("files/MANIFEST.json", b"{}"),
    ("files/.venv/bin/python", b"x"),
    _special("files/link", tarfile.SYMTYPE, "/etc/passwd"),
    _special("files/hard", tarfile.LNKTYPE, "delta.json"),
    _special("files/dir", tarfile.DIRTYPE),
    _special("files/fifo", tarfile.FIFOTYPE),
    _special("files/dev", tarfile.CHRTYPE),
], ids=lambda m: (m.name if isinstance(m, tarfile.TarInfo) else m[0]).replace("/", "_"))
def test_a_hostile_tar_is_refused_and_leaves_nothing(base, tmp_path, member):
    with pytest.raises(nu.UpdateError):
        nu.compose_local(base.L, base.base, HEAD, _tar(tmp_path / "d", [("files/ok.py", b"1"), member]))
    assert [p.name for p in base.L.releases.iterdir()] == [V1]
    assert not (base.L.releases / "escape").exists() and not (tmp_path / "escape").exists()


@pytest.mark.parametrize("delete", ["../x", "/etc/passwd", "neo/install/neo_update.py",
                                    "MANIFEST.json", "a//b", ""])
def test_a_hostile_delete_is_refused(base, tmp_path, delete):
    with pytest.raises(nu.UpdateError):
        nu.compose_local(base.L, base.base, HEAD, _tar(tmp_path / "d", [], info={"delete": [delete]}))
    assert [p.name for p in base.L.releases.iterdir()] == [V1]


def test_a_link_inside_the_release_is_never_followed(base, tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "x.py").write_text("safe")
    os.symlink(victim, base.base / "linked")
    with pytest.raises(nu.UpdateError, match="through a link"):
        nu.compose_local(base.L, base.base, HEAD, _tar(tmp_path / "d", [("files/linked/x.py", b"owned")]))
    with pytest.raises(nu.UpdateError, match="through a link"):
        nu.compose_local(base.L, base.base, HEAD,
                         _tar(tmp_path / "e", [], info={"delete": ["linked/x.py"]}))
    assert (victim / "x.py").read_text() == "safe"


def test_oversized_and_malformed_tars_are_refused(base, tmp_path, monkeypatch):
    def refused(d, match):
        with pytest.raises(nu.UpdateError, match=match):
            nu.compose_local(base.L, base.base, HEAD, d)
    refused(_tar(tmp_path / "a", [("files/x", b"1")], first=False), "no delta.json")
    refused(_tar(tmp_path / "b", [], info={"head": "b" * 40}), "different release or commit")
    refused(_tar(tmp_path / "c", [], info={"base": "2026.11.08.1"}), "different release or commit")
    (tmp_path / "junk").write_bytes(b"not a tar" * 200)
    refused(tmp_path / "junk", "cannot be applied")
    monkeypatch.setattr(nu, "LOCAL_MAX_FILES", 2)
    refused(_tar(tmp_path / "d", [(f"files/{i}", b"1") for i in range(3)]), "too large")
    monkeypatch.setattr(nu, "LOCAL_MAX_BYTES", 100)
    refused(_tar(tmp_path / "e", [("files/x", b"1" * 200)]), "too large")
    assert [p.name for p in base.L.releases.iterdir()] == [V1]


def test_a_local_release_is_never_a_base(base, tmp_path):
    tree, _ = nu.compose_local(base.L, base.base, HEAD, _tar(tmp_path / "d", [("files/x.py", b"1")]))
    with pytest.raises(nu.UpdateError, match="not a signed release"):
        nu.compose_local(base.L, tree, HEAD, tmp_path / "d")


# -- version order ------------------------------------------------------------

def test_version_order():
    order = ["2026.11.09.1", "2026.11.09.1+local.1", "2026.11.09.1+local.2",
             "2026.11.09.1+local.10", "2026.11.09.2", "2026.11.09.10", "2026.12.01.1"]
    assert sorted(reversed(order), key=nu.version_key) == order


def test_local_numbers_count_up_per_release(base):
    for n in ("+local.1", "+local.9", "+local.x"):
        (base.L.releases / (V1 + n)).mkdir()
    assert nu.next_local_version(base.L, V1) == f"{V1}+local.10"
    assert nu.next_local_version(base.L, "2026.11.10.1") == "2026.11.10.1+local.1"


# -- the vendor link and pruning ----------------------------------------------

def test_vendor_link_is_made_when_missing_and_names_the_signed_release(base, tmp_path):
    tree, _ = nu.compose_local(base.L, base.base, HEAD, _tar(tmp_path / "d", [("files/x.py", b"1")]))
    nu.flip(base.L, tree)
    base.L.vendor.unlink(missing_ok=True)      # what an older updater leaves
    base.up.ensure_vendor()
    assert base.L.vendor.is_symlink() and base.L.vendor.resolve() == base.base.resolve()


def test_prune_keeps_the_signed_release_under_a_local_one(base, tmp_path):
    made = [nu.compose_local(base.L, base.base, HEAD, _tar(tmp_path / f"d{i}", [("files/x.py", b"%d" % i)]))[0]
            for i in range(4)]
    for i, p in enumerate([base.base, *made]):
        os.utime(p, (1000 + i, 1000 + i))      # the signed one is the oldest
    nu.flip(base.L, made[-1])
    nu.flip(base.L, base.base, base.L.vendor)
    removed = nu.prune(base.L, keep=2)
    left = {p.name for p in base.L.releases.iterdir()}
    assert left == {V1, made[-1].name, made[-2].name}
    assert set(removed) >= {made[0].name, made[1].name}


# -- stale and concurrent requests --------------------------------------------

def _commit(repo_, parents, files, msg="m"):                            # noqa: ANN001
    """A commit holding the first parent's files plus FILES."""
    idx = Path(repo_).parent / f"idx-{os.urandom(4).hex()}"
    e = {**os.environ, "GIT_DIR": str(repo_), "GIT_INDEX_FILE": str(idx),
         **{f"GIT_{r}_{k}": "t@example.invalid" for r in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")}}

    def g(*a, **k):
        return subprocess.run(["git", *a], env=e, check=True, capture_output=True, text=True, **k).stdout.strip()
    g("read-tree", parents[0])
    for name, body in files.items():
        blob = g("hash-object", "-w", "--stdin", input=body)
        g("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
    return g("commit-tree", g("write-tree"), *[x for p in parents for x in ("-p", p)], "-m", msg)


def _names(buf: io.BytesIO) -> list[str]:
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tf:
        return tf.getnames()


def test_export_refuses_a_change_built_before_another_landed(tmp_path, repo):  # noqa: F811
    lm.import_release(_release(tmp_path, V1, BASE))
    base = lm._rev(repo, f"refs/tags/vendor/{V1}")
    one, two = (_commit(repo, [base], {f"{n}.py": n}) for n in ("one", "two"))
    buf = io.BytesIO()
    assert lm.export(one, V1, buf)["files"] == 1 and _names(buf) == ["delta.json", "files/one.py"]
    lm.git(repo, "update-ref", "refs/heads/local", one)                 # `one` landed
    with pytest.raises(lm.ModsError, match="another change landed"):
        lm.export(two, V1, io.BytesIO())
    both = _commit(repo, [one, two], {"two.py": "two"})
    buf = io.BytesIO()
    lm.export(both, V1, buf)
    assert _names(buf) == ["delta.json", "files/one.py", "files/two.py"]


def test_export_refuses_a_change_built_before_the_release(tmp_path, repo):  # noqa: F811
    lm.import_release(_release(tmp_path, V1, BASE))
    old = _commit(repo, [lm._rev(repo, f"refs/tags/vendor/{V1}")], {"one.py": "1"})
    lm.import_release(_release(tmp_path, "2026.11.10.1", {**BASE, "app.py": "new\n"}))
    with pytest.raises(lm.ModsError, match="built before release 2026.11.10.1"):
        lm.export(old, "2026.11.10.1", io.BytesIO())
    with pytest.raises(lm.ModsError, match="never imported"):
        lm.export(old, "2026.11.12.1", io.BytesIO())


def test_a_second_request_never_replaces_an_open_one(tmp_path, monkeypatch):
    pkg = _load("neo_packaged")
    monkeypatch.setattr(pkg, "PICKUP_SECS", 0)     # it waits its turn, then refuses
    data = tmp_path / "data"
    data.mkdir()
    pkg.request(data, sha=HEAD, branch="selfmod/one", approval_id=1, by="owner")
    before = (data / "update-request.json").read_text()
    assert pkg.in_flight(data, "selfmod/one") and not pkg.in_flight(data, "selfmod/two")
    with pytest.raises(pkg.Refused):
        pkg.request(data, sha="b" * 40, branch="selfmod/two", approval_id=2, by="owner")
    assert (data / "update-request.json").read_text() == before


# -- recording the result -----------------------------------------------------

@pytest.fixture
def ledger(tmp_path, repo, monkeypatch):                                # noqa: F811
    """Two changes approved together, handed to the updater as one request."""
    lm.import_release(_release(tmp_path, V1, BASE))
    base = lm._rev(repo, f"refs/tags/vendor/{V1}")
    one = _commit(repo, [base], {"one.py": "1"})
    two = _commit(repo, [one], {"two.py": "2"})
    data = Path(os.environ["NEO_DATA"])
    db = tmp_path / "ledger.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE selfmod_promotions (id INTEGER PRIMARY KEY, branch TEXT, sha TEXT, status TEXT,"
              " detail TEXT, prev_deploy_sha TEXT, decided_at INTEGER, approver TEXT)")
    c.executemany("INSERT INTO selfmod_promotions (id, branch, sha, status, approver) VALUES (?,?,?,'approved','o')",
                  [(1, "selfmod/one", one), (2, "selfmod/two", two)])
    c.commit()
    c.close()
    eng, pkg = _load("neo_promote"), _load("neo_packaged")
    lm.git(repo, "update-ref", "refs/neo/shipping/1", one)
    said = []
    monkeypatch.setattr(eng, "_conn", lambda: sqlite3.connect(db))
    monkeypatch.setattr(eng, "_pkg", lambda: pkg)
    monkeypatch.setattr(eng, "_paths", lambda: types.SimpleNamespace(data=lambda: data))
    monkeypatch.setattr(eng, "_packaged", lambda: True)
    monkeypatch.setattr(eng, "_git_repo", lambda: repo)
    monkeypatch.setattr(eng, "_git", lambda *a, check=True, **k: lm.git(repo, *a, check=check).stdout.strip())
    monkeypatch.setattr(eng, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(eng, "_retire_shipped_branch", lambda b: False)
    monkeypatch.setattr(eng, "_broadcast_shipped", lambda b, *a, **k: said.append((b, bool(k.get("rolled_back")))))
    pkg.request(data, sha=two, branch="selfmod/two", approval_id=2, by="o",
                also=[{"id": 1, "branch": "selfmod/one", "sha": one}])

    def rows():
        c = sqlite3.connect(db)
        try:
            return c.execute("SELECT status, detail FROM selfmod_promotions ORDER BY id").fetchall()
        finally:
            c.close()
    return types.SimpleNamespace(eng=eng, pkg=pkg, data=data, said=said, rows=rows, two=two,
                                 result={"approval_id": 2, "branch": "selfmod/two", "sha": two})


def test_finishing_a_batch_twice_is_harmless(ledger):
    ok = {**ledger.result, "ok": True, "version": f"{V1}+local.1"}
    assert ledger.eng.finish_local(ok) is True
    assert [s for s, _d in ledger.rows()] == ["promoted", "promoted"]
    assert sorted(ledger.said) == [("selfmod/one", False), ("selfmod/two", False)]
    assert lm._rev(lm.repo_path(), "refs/heads/local") == ledger.two
    was = ledger.rows()
    assert ledger.eng.finish_local(ok) is False
    # a late, contradicting report cannot reopen or rewrite it either
    assert ledger.eng.finish_local({**ledger.result, "ok": False, "rolled_back": True, "error": "x"}) is False
    assert ledger.rows() == was and len(ledger.said) == 2


def test_a_rolled_back_batch_closes_every_change_and_lands_none(ledger):
    before = lm._rev(lm.repo_path(), "refs/heads/local")
    assert ledger.eng.finish_local({**ledger.result, "ok": False, "rolled_back": True, "error": "no answer"})
    assert [s for s, _d in ledger.rows()] == ["rolled_back", "rolled_back"]
    assert all("shipped together with 1 other" in d and "no answer" in d for _s, d in ledger.rows())
    assert lm._rev(lm.repo_path(), "refs/heads/local") == before
    assert not ledger.pkg.in_flight(ledger.data)


# -- a release and a local change that edit the same line ---------------------

V2 = "2026.11.09.2"


@pytest.fixture
def clash(tmp_path, repo):                                              # noqa: F811
    """Running V1 plus a local edit of app.py; V2 edits the same line."""
    lm.import_release(_release(tmp_path, V1, BASE))
    v1 = lm._rev(repo, f"refs/tags/vendor/{V1}")
    mine = _commit(repo, [v1], {"app.py": "a = 1\nb = 'mine'\nc = 3\n", "extra.py": "E = 1\n"})
    lm.git(repo, "update-ref", "refs/heads/local", mine)
    home = _release(tmp_path, V2, {**BASE, "app.py": "a = 1\nb = 'theirs'\nc = 3\n"})
    lm.import_release(home)
    pkg, data = _load("neo_packaged"), Path(os.environ["NEO_DATA"])
    run = tmp_path / "running"
    run.mkdir()
    (run / "MANIFEST.json").write_text(json.dumps(
        {"version": f"{V1}+local.1", "local": {"base": V1, "head": mine}}))
    status = data / "update-status.json"
    status.write_text(json.dumps({"localmods": {"ok": False, "version": V2,
                                                "mods": [{"name": "tweak", "state": "conflict"}]}}))
    return types.SimpleNamespace(pkg=pkg, data=data, home=run, repo=repo, mine=mine, status=status,
                                 dir=str(tmp_path / "work" / "both"))


def test_waiting_names_the_release_only_while_it_clashes(clash):
    c = clash
    assert c.pkg.waiting(c.home, c.data) == V2
    for lmods in ({"ok": True, "version": V2, "mods": []},
                  {"ok": False, "version": V1, "mods": [{"state": "conflict"}]},
                  {"ok": False, "version": V2, "mods": []}):
        c.status.write_text(json.dumps({"localmods": lmods}))
        assert c.pkg.waiting(c.home, c.data) is None
        with pytest.raises(c.pkg.Refused, match="no release is waiting"):
            c.pkg.combine(c.home, c.data, c.repo, c.dir)


def test_a_clash_is_combined_and_judged_against_the_new_release(clash):
    c = clash
    got = c.pkg.combine(c.home, c.data, c.repo, c.dir)
    assert got["conflicts"] == ["app.py"] and got["release"] == V2
    f = Path(c.dir) / "app.py"
    assert "<<<<<<<" in f.read_text()
    with pytest.raises(c.pkg.Refused, match="still unresolved: app.py"):
        c.pkg.combine_done(c.repo, c.dir, "o@example.com")
    f.write_text("a = 1\nb = 'both'\nc = 3\n")
    branch = c.pkg.combine_done(c.repo, c.dir, "o@example.com")
    sha = lm._rev(c.repo, f"refs/heads/{branch}")
    msg = lm.git(c.repo, "log", "-1", "--format=%B", sha).stdout
    assert msg.startswith(f"Local changes combined with Neo {V2}\n") and "Authorized-By: o@example.com" in msg
    assert c.pkg.combined_release(c.repo, c.mine, sha) == V2
    base = c.pkg.judged_from(c.repo, c.mine, sha)
    assert sorted(p for _s, p in lm.changed_paths(c.repo, base, sha)) == ["app.py", "extra.py"]
    c.pkg.check_paths(c.repo, c.mine, sha)
    # a second try gets its own branch, still named for the release
    again = c.pkg.combine(c.home, c.data, c.repo, c.dir + "2")
    assert again["branch"] == f"{branch}-2"


def test_an_ordinary_change_is_judged_against_the_running_one(clash):
    c = clash
    sha = _commit(c.repo, [c.mine], {"n.py": "1"})
    assert c.pkg.combined_release(c.repo, c.mine, sha) is None
    assert c.pkg.judged_from(c.repo, c.mine, sha) == c.mine


def test_committed_conflict_markers_are_refused(clash):
    c = clash
    v2 = lm._rev(c.repo, f"refs/tags/vendor/{V2}")
    sha = _commit(c.repo, [v2, c.mine], {"app.py": "<<<<<<< HEAD\nb = 1\n=======\nb = 2\n>>>>>>> x\n"})
    with pytest.raises(c.pkg.Refused, match="unresolved conflicts in: app.py"):
        c.pkg.check_paths(c.repo, c.mine, sha)


@pytest.fixture
def asked(clash, monkeypatch):
    from neo.core import org_config, paths
    from neo.web.routes import selfmod, tasks
    c, c.posts, c.fail = clash, [], False
    ep = types.SimpleNamespace(_packaged=lambda: True, _pkg=lambda: c.pkg,
                               _is_super_admin=lambda e: e == "o@example.com")
    monkeypatch.setattr(selfmod, "_promoter", lambda: ep)
    monkeypatch.setattr(selfmod, "_REPO", c.home)
    monkeypatch.setattr(paths, "data", lambda: c.data)
    monkeypatch.setattr(org_config, "neo_mods_allowed", lambda db=None: True)
    monkeypatch.setattr(org_config, "primary_user_email", lambda db=None: "o@example.com")

    def post(**k):
        if c.fail:
            raise RuntimeError("down")
        c.posts.append(k)
    monkeypatch.setattr(tasks, "_run_composer_message", post)
    store = types.SimpleNamespace(get_or_create_task=lambda **k: (41, True),
                                  get_task=lambda n: {"task_number": n})
    c.app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
    c.offer = lambda: selfmod.offer_combined(c.app)
    return c


def test_a_clash_asks_neo_once_for_a_combined_version(asked, monkeypatch):
    assert asked.offer() == V2
    assert asked.offer() is None and len(asked.posts) == 1
    p = asked.posts[0]
    assert p["author"] == "o@example.com" and p["task"]["task_number"] == 41
    assert "tweak" in p["body"] and "combine-done" in p["body"] and "do not pick" in p["body"]
    # a different set of local changes is a new clash
    (asked.home / "MANIFEST.json").write_text(json.dumps(
        {"version": f"{V1}+local.2", "local": {"base": V1, "head": "b" * 40}}))
    assert asked.offer() == V2


def test_a_combined_version_is_not_asked_for_when_it_may_not_ship(asked, monkeypatch):
    from neo.core import org_config
    with monkeypatch.context() as m:
        m.setattr(org_config, "neo_mods_allowed", lambda db=None: False)
        assert asked.offer() is None
    with monkeypatch.context() as m:
        m.setattr(org_config, "primary_user_email", lambda db=None: "member@example.com")
        assert asked.offer() is None
    asked.status.write_text("{}")
    assert asked.offer() is None and asked.posts == []


def test_a_post_that_fails_is_tried_again(asked):
    asked.fail = True
    with pytest.raises(RuntimeError):
        asked.offer()
    asked.fail = False
    assert asked.offer() == V2


# -- "Suggest this to Neo" ----------------------------------------------------

@pytest.fixture
def mods(tmp_path, repo):                                               # noqa: F811
    """V1 plus three approved changes: one alone, one on top of it, one with
    this org's own details in it."""
    lm.import_release(_release(tmp_path, V1, BASE))
    at, out = lm._rev(repo, f"refs/tags/vendor/{V1}"), types.SimpleNamespace(repo=repo)
    pkg = out.pkg = _load("neo_packaged")
    for name, files in (("alone", {"app.py": "a = 1\nb = 'mine'\nc = 3\n"}),
                        ("on_top", {"app.py": "a = 1\nb = 'mine too'\nc = 3\n"}),
                        ("private", {"who.py": "ASK = 'pat@acme-widgets.test'\nX = 'Pat Example'\n"})):
        work = _commit(repo, [at], files)
        at = pkg.merge_commit(repo, at, work, f"{name} change", ("o", "o@example.com"))
        setattr(out, name, at)
    lm.git(repo, "update-ref", "refs/heads/local", at)
    return out


def test_a_suggestion_is_that_change_alone_on_the_release(mods):
    s = mods.pkg.suggestion(mods.repo, mods.alone)
    assert s["title"] == "alone change" and s["files"] == ["app.py"]
    assert "+b = 'mine'" in s["patch"] and "mine too" not in s["patch"]
    assert "who.py" not in s["patch"]
    with pytest.raises(mods.pkg.Refused, match="builds on another change"):
        mods.pkg.suggestion(mods.repo, mods.on_top)
    with pytest.raises(mods.pkg.Refused, match="not on this server"):
        mods.pkg.suggestion(mods.repo, "0" * 40)


@pytest.fixture
def suggest_app(mods, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from neo.core import org_config
    from neo.web.routes import neo_updates, selfmod
    ep = types.SimpleNamespace(_packaged=lambda: True, _pkg=lambda: mods.pkg)
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    monkeypatch.setattr(selfmod, "_promoter", lambda: ep)
    monkeypatch.setattr(mods.pkg, "git_repo", lambda data: mods.repo)
    monkeypatch.setattr(org_config, "neo_mods_allowed", lambda db=None: True)
    monkeypatch.setattr(org_config, "internal_email_domains", lambda db=None: {"acme-widgets.test"})
    monkeypatch.setattr(neo_updates, "_require_super", lambda r: ({"email": "o@example.com"}, None))
    app = FastAPI()
    app.state.store = types.SimpleNamespace(
        list_users=lambda: [{"email": "pat@acme-widgets.test", "name": "Pat Example"}])
    neo_updates.register_router(app)
    c = TestClient(app)
    c.upd, c.mods = neo_updates, mods
    return c


def test_the_suggestion_names_anything_private_in_it(suggest_app):
    c = suggest_app
    assert [m["name"] for m in c.get("/api/neo/updates/mods").json()["mods"]] == \
        ["alone change", "on_top change", "private change"]
    ok = c.get(f"/api/neo/updates/mods/{c.mods.alone}/suggestion").json()
    assert ok["findings"] == [] and "texts" not in ok
    bad = c.get(f"/api/neo/updates/mods/{c.mods.private}/suggestion").json()
    assert {f["line"] for f in bad["findings"]} == {1, 2}
    r = c.get(f"/api/neo/updates/mods/{c.mods.on_top}/suggestion")
    assert r.status_code == 409 and "builds on another change" in r.json()["error"]


def test_only_a_super_admin_sees_changes_and_the_address_must_be_a_repo(suggest_app, monkeypatch):
    c = suggest_app
    r = c.put("/api/neo/updates/settings", json={"upstream_repo": "https://evil.test/x"})
    assert r.status_code == 400 and "owner/name" in r.json()["detail"]
    from fastapi.responses import JSONResponse
    monkeypatch.setattr(c.upd, "_require_super", lambda r: (None, JSONResponse({}, status_code=403)))
    assert c.get("/api/neo/updates/mods").status_code == 403
    assert c.get(f"/api/neo/updates/mods/{c.mods.alone}/suggestion").status_code == 403
