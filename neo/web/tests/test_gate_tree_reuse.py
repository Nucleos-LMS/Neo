"""The gate reuses a measurement across commits with an IDENTICAL git tree.

Some ships were quick and others took far longer. The slow
ones were batch taps: ``_promote_combined`` merges the approved head(s) with
``--no-ff``, which mints a NEW sha even when the merge is trivial — a
single-branch tap produces a candidate whose tree is byte-identical to the
branch head the --check run gated earlier, the sha-keyed cache misses, and
the gate sits through a full GitHub CI re-run (~15-25 min) of code it
already proved. The tree is what the suites measure; the tree is the honest
cache key. These tests pin the indirection:

  * ``_baseline_cache_write`` records the commit's tree (when it resolves);
  * ``_cache_read_by_tree`` answers for a DIFFERENT sha with the same tree,
    honoring TTL, the suite list, and never matching the same sha;
  * ``_check_tests`` takes the tree hit instead of re-measuring, and writes
    the reused measurement through under the candidate's own sha;
  * ``_check_tests_published`` skips publishing a batch candidate that will
    not run any suite (the push would only trigger a CI run nobody reads);
  * a sha that resolves to NO tree (every fixture sha) never matches —
    the indirection cannot widen the cache for unknown commits.
"""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools"))


def _run(*args, cwd):
    r = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True)
    assert r.returncode == 0, f"{args}: {r.stderr or r.stdout}"
    return r.stdout.strip()


def _mkrepo(tmp_path):
    """A real repo where a --no-ff merge of the feature equals its tree:
    base -> feature commit B; merge --no-ff B into base -> M; tree(M)==tree(B)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _run("git", "init", "-q", "-b", "main", cwd=repo)
    _run("git", "config", "user.email", "t@example.com", cwd=repo)
    _run("git", "config", "user.name", "t", cwd=repo)
    (repo / "a.txt").write_text("base\n")
    _run("git", "add", "-A", cwd=repo)
    _run("git", "commit", "-q", "-m", "base", cwd=repo)
    _run("git", "checkout", "-q", "-b", "feature", cwd=repo)
    (repo / "b.txt").write_text("feature\n")
    _run("git", "add", "-A", cwd=repo)
    _run("git", "commit", "-q", "-m", "feature", cwd=repo)
    sha_b = _run("git", "rev-parse", "HEAD", cwd=repo)
    _run("git", "checkout", "-q", "main", cwd=repo)
    _run("git", "merge", "--no-ff", "-q", "-m", "merge", sha_b, cwd=repo)
    sha_m = _run("git", "rev-parse", "HEAD", cwd=repo)
    assert sha_m != sha_b
    assert (_run("git", "rev-parse", f"{sha_b}^{{tree}}", cwd=repo)
            == _run("git", "rev-parse", f"{sha_m}^{{tree}}", cwd=repo))
    return repo, sha_b, sha_m


def _load(monkeypatch, tmp_path, repo):
    monkeypatch.setenv("NEO_HOME", str(repo))
    monkeypatch.setenv("ECHO_PROMOTE_BASELINE_CACHE", str(tmp_path / "bcache"))
    monkeypatch.setenv("ECHO_PROMOTE_TEST_LOCK", str(tmp_path / "slot.lock"))
    import neo_promote
    importlib.reload(neo_promote)
    return neo_promote


def test_the_cache_record_carries_the_tree(monkeypatch, tmp_path):
    repo, sha_b, _ = _mkrepo(tmp_path)
    ep = _load(monkeypatch, tmp_path, repo)
    ep._baseline_cache_write(sha_b, set())
    rec = json.loads((ep.BASELINE_CACHE_DIR / f"{sha_b}.json").read_text())
    assert rec["tree"] == _run("git", "rev-parse", f"{sha_b}^{{tree}}", cwd=repo)


def test_a_trivial_merge_hits_by_tree(monkeypatch, tmp_path):
    """The exact shape of a single-branch batch tap: the --no-ff candidate M
    reuses the measurement of the gated head B."""
    repo, sha_b, sha_m = _mkrepo(tmp_path)
    ep = _load(monkeypatch, tmp_path, repo)
    ep._baseline_cache_write(sha_b, {"neo/web/tests/x.py::t"})
    hit = ep._cache_read_by_tree(sha_m)
    assert hit is not None
    failures, donor = hit
    assert failures == {"neo/web/tests/x.py::t"}
    assert donor == sha_b


def test_the_same_sha_is_not_its_own_donor(monkeypatch, tmp_path):
    """Sha-keyed reads already answer for the same sha; the tree scan is
    strictly for OTHER commits, so an expired/suite-mismatched sha entry
    cannot answer through the back door."""
    repo, sha_b, _ = _mkrepo(tmp_path)
    ep = _load(monkeypatch, tmp_path, repo)
    ep._baseline_cache_write(sha_b, set())
    assert ep._cache_read_by_tree(sha_b) is None


def test_tree_reuse_honors_ttl_and_suite_list(monkeypatch, tmp_path):
    repo, sha_b, sha_m = _mkrepo(tmp_path)
    ep = _load(monkeypatch, tmp_path, repo)
    ep._baseline_cache_write(sha_b, set())
    assert ep._cache_read_by_tree(sha_m) is not None

    # a suite the donor never ran invalidates the answer
    orig_suites = ep.SUITES
    monkeypatch.setattr(ep, "SUITES",
                        orig_suites + (("newthing", "newthing/tests/", "."),))
    assert ep._cache_read_by_tree(sha_m) is None
    monkeypatch.setattr(ep, "SUITES", orig_suites)

    # an expired donor is a miss
    rec_path = ep.BASELINE_CACHE_DIR / f"{sha_b}.json"
    rec = json.loads(rec_path.read_text())
    rec["ts"] = int(time.time()) - ep.BASELINE_TTL_SECS - 10
    rec_path.write_text(json.dumps(rec))
    assert ep._cache_read_by_tree(sha_m) is None

    # TTL 0 switches the whole cache off, tree scan included
    rec["ts"] = int(time.time())
    rec_path.write_text(json.dumps(rec))
    assert ep._cache_read_by_tree(sha_m) is not None
    monkeypatch.setattr(ep, "BASELINE_TTL_SECS", 0)
    assert ep._cache_read_by_tree(sha_m) is None


def test_an_unresolvable_sha_never_matches(monkeypatch, tmp_path):
    """Fixture shas (and anything git cannot resolve) have no tree: the
    indirection must stay a MISS, or every stubbed-git test in this suite
    would silently start sharing one measurement."""
    repo, sha_b, _ = _mkrepo(tmp_path)
    ep = _load(monkeypatch, tmp_path, repo)
    ep._baseline_cache_write("b" * 40, set())   # unknown sha: tree is None
    rec = json.loads((ep.BASELINE_CACHE_DIR / f"{'b' * 40}.json").read_text())
    assert rec["tree"] is None
    assert ep._cache_read_by_tree("c" * 40) is None, (
        "two unknown shas must not match each other via tree None == None")
    assert ep._tree_of("c" * 40) is None


def test_check_tests_takes_the_tree_hit_and_writes_through(monkeypatch, tmp_path):
    """The behavioral claim: a candidate with an already-measured tree is NOT
    re-measured, and the reused measurement lands under its own sha so the
    post-ship baseline seeding finds it without the scan."""
    repo, sha_b, sha_m = _mkrepo(tmp_path)
    ep = _load(monkeypatch, tmp_path, repo)
    ep._baseline_cache_write(sha_b, set())

    measured = []
    monkeypatch.setattr(ep, "_failures_at",
                        lambda c, l, **kw: (measured.append((c, l)), set())[1])
    monkeypatch.setattr(ep, "_git", lambda *a, **k: "a" * 40)

    note = ep._check_tests(sha_m)
    assert [c for c, l in measured if l == "candidate"] == [], (
        "an identical tree must not be re-measured")
    assert "no new failures" in note
    assert ep._baseline_cache_read(sha_m) == set(), (
        "the tree hit must be written through under the candidate's sha")


def test_check_tests_still_measures_a_new_tree(monkeypatch, tmp_path):
    """A genuinely new combination (tonight's two-branch batch) still runs."""
    repo, sha_b, sha_m = _mkrepo(tmp_path)
    (repo / "c.txt").write_text("more\n")
    _run("git", "add", "-A", cwd=repo)
    _run("git", "commit", "-q", "-m", "more", cwd=repo)
    sha_new = _run("git", "rev-parse", "HEAD", cwd=repo)
    ep = _load(monkeypatch, tmp_path, repo)
    ep._baseline_cache_write(sha_b, set())

    measured = []
    monkeypatch.setattr(ep, "_failures_at",
                        lambda c, l, **kw: (measured.append((c, l)), set())[1])
    monkeypatch.setattr(ep, "_git", lambda *a, **k: "a" * 40)

    ep._check_tests(sha_new)
    assert [c for c, l in measured if l == "candidate"] == [sha_new]


def test_batch_publish_is_skipped_when_the_measurement_exists(monkeypatch, tmp_path):
    repo, sha_b, sha_m = _mkrepo(tmp_path)
    ep = _load(monkeypatch, tmp_path, repo)

    published = []
    monkeypatch.setattr(ep, "_publish_batch_candidate",
                        lambda c, b: (published.append(c), None)[1])
    unpublished = []
    monkeypatch.setattr(ep, "_unpublish_batch_candidate",
                        lambda ref: unpublished.append(ref))
    monkeypatch.setattr(ep, "_check_tests", lambda c: "ok")

    # no measurement anywhere: the candidate must be published for CI
    ep._check_tests_published(sha_m, "batch1")
    assert published == [sha_m]

    # the gated head's measurement exists: publishing would only start a CI
    # run nobody reads
    ep._baseline_cache_write(sha_b, set())
    ep._check_tests_published(sha_m, "batch2")
    assert published == [sha_m], "no second publish on a tree hit"
    assert unpublished == [None, None], (
        "unpublish still runs (and tolerates the skipped ref)")
