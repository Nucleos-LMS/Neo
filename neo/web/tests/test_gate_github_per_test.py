"""The GitHub gate diffs TEST IDS, not red legs.

A red leg used to be one id, ``github:neo-gate/<leg>``. When the leg was
already red at the deploy head, any number of new failures in it were
invisible — 23 new web-suite failures passed the gate. Each CI leg
now uploads its pytest summary lines as an artifact; the engine reads it for a
red leg and returns the same per-test ids the local path produces.

Fail-closed rules pinned here:
  * artifact missing / untrusted -> suite-level id (today's behaviour);
  * both sides suite-level        -> today's behaviour, said in the result;
  * mixed granularity             -> the suite-level side is re-fetched once,
                                     and if still mixed the gate REFUSES.

Mutation checks (run by hand): returning the suite-level id even
when detail parsed makes the "extra failure" test pass the gate (fails here);
dropping the mismatch raise makes both mixed-granularity tests ship.
"""
from __future__ import annotations

import importlib
import io
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools"))

BASE = "b" * 40
CAND = "c" * 40
RUN = {BASE: "1001", CAND: "2002"}
import neo_promote as _np  # noqa: E402

# The legs and their local id prefixes come from the engine itself, so this
# file pins the plumbing, not one spelling of the suite names.
LEGS = tuple(s[0] for s in _np.SUITES)
WEB, CORE, VOICE = LEGS
SUITE_DIR = {s[0]: s[1] for s in _np.SUITES}


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_HOME", str(tmp_path / "repo"))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "promote.db"))
    monkeypatch.setenv("ECHO_PROMOTE_LOG", str(tmp_path / "promotions.jsonl"))
    monkeypatch.setenv("ECHO_PROMOTE_SUITES_ON", "github")
    monkeypatch.setenv("ECHO_PROMOTE_GITHUB_WAIT", "0")
    monkeypatch.setenv("ECHO_PROMOTE_GITHUB_POLL", "0")
    monkeypatch.setenv("ECHO_PROMOTE_BASELINE_CACHE", str(tmp_path / "cache"))
    monkeypatch.delenv("ECHO_PROMOTE_GITHUB_CONTEXTS", raising=False)
    import neo_promote
    importlib.reload(neo_promote)
    ep = neo_promote
    monkeypatch.setattr(ep, "AUDIT_LOG", tmp_path / "audit.jsonl")
    monkeypatch.setattr(ep, "AUDIT_FALLBACK", tmp_path / "audit-fb.jsonl")
    monkeypatch.setattr(ep, "_git", lambda *a, **k: (
        "neo/core/x.py" if a[:2] == ("diff", "--name-only") else BASE))
    return ep


def _wire(ep, monkeypatch, red: dict[str, set[str]], texts: dict[tuple[str, str], str | None]):
    """``red``: sha -> legs red there. ``texts``: (sha, leg) -> artifact text
    (absent = no artifact). Returns the list of artifact fetches made."""
    fetched: list[tuple[str, str]] = []

    def status(sha):
        return {"statuses": [
            {"context": f"neo-gate/{leg}",
             "state": "failure" if leg in red.get(sha, set()) else "success",
             "target_url": f"https://github.com/o/r/actions/runs/{RUN[sha]}"}
            for leg in LEGS]}

    def text(run_id, leg):
        sha = next(s for s, r in RUN.items() if r == run_id)
        fetched.append((sha, leg))
        return texts.get((sha, leg))

    monkeypatch.setattr(ep, "_github_commit_status", status)
    monkeypatch.setattr(ep, "_github_leg_failures_text", text)
    return fetched


def _art(leg, sha, ids, rc=1):
    return "\n".join([f"# neo-gate-failures v1 leg={leg} sha={sha} exit={rc}"]
                     + [f"FAILED {i} - AssertionError: boom" for i in ids]) + "\n"


OLD = ["neo/web/tests/test_a.py::test_old", "neo/web/tests/test_b.py::test_old2"]
NEW = "neo/web/tests/test_c.py::test_new"


# --- the fetch -------------------------------------------------------------

def test_red_leg_with_artifact_returns_per_test_ids(engine, monkeypatch):
    _wire(engine, monkeypatch, {CAND: {WEB}}, {(CAND, WEB): _art(WEB, CAND, OLD)})
    assert engine._failures_at(CAND, "candidate") == set(OLD)


def test_core_leg_ids_get_the_local_paths_prefix(engine, monkeypatch):
    """CI may run a leg from its own directory while locally it runs from the
    repo root — the ids must come out suite-distinct, the way SUITES writes
    them."""
    _wire(engine, monkeypatch, {CAND: {CORE}},
          {(CAND, CORE): _art(CORE, CAND, ["tests/test_s.py::test_x"])})
    ids = engine._failures_at(CAND, "candidate")
    assert ids == {engine.GITHUB_LEG_ID_PREFIX[CORE] + "tests/test_s.py::test_x"}
    assert all(t.startswith(SUITE_DIR[CORE]) for t in ids)
    assert {engine._suite_of_any(t) for t in ids} == {CORE}


def test_collection_error_lines_count(engine, monkeypatch):
    text = (f"# neo-gate-failures v1 leg={WEB} sha={CAND} exit=1\n"
            "ERROR neo/web/tests/test_broken_import.py\n"
            "ERROR    some.logger:x.py:12 not a test\n")
    _wire(engine, monkeypatch, {CAND: {WEB}}, {(CAND, WEB): text})
    assert engine._failures_at(CAND, "candidate") == {"neo/web/tests/test_broken_import.py"}


@pytest.mark.parametrize("text", [
    None,                                                     # no artifact
    "",                                                       # empty file
    "FAILED neo/web/tests/test_a.py::t\n",                     # no header
    _art(WEB, "d" * 40, OLD),                            # another sha
    _art(CORE, CAND, OLD),                              # another leg
    _art(WEB, CAND, OLD, rc=2),                          # pytest interrupted
    _art(WEB, CAND, OLD, rc=0),                          # red outside pytest
    _art(WEB, CAND, []),                                 # red, zero ids
    _art(WEB, CAND, [SUITE_DIR[CORE] + "test_x.py::t"]),    # id from another suite
])
def test_untrusted_or_missing_detail_falls_back_to_the_suite_id(engine, monkeypatch, text):
    _wire(engine, monkeypatch, {CAND: {WEB}}, {(CAND, WEB): text})
    assert engine._failures_at(CAND, "candidate") == {f"github:neo-gate/{WEB}"}


def test_an_api_error_fetching_detail_falls_back_not_crashes(engine, monkeypatch):
    _wire(engine, monkeypatch, {CAND: {WEB}}, {})

    def boom(run_id, leg):
        raise OSError("403 actions:read")
    monkeypatch.setattr(engine, "_github_leg_failures_text", boom)
    assert engine._failures_at(CAND, "candidate") == {f"github:neo-gate/{WEB}"}


def test_no_target_url_means_no_fetch(engine, monkeypatch):
    fetched = _wire(engine, monkeypatch, {CAND: {WEB}}, {})
    monkeypatch.setattr(engine, "_github_commit_status", lambda sha: {"statuses": [
        {"context": f"neo-gate/{WEB}", "state": "failure"},
        {"context": f"neo-gate/{CORE}", "state": "success"},
        {"context": f"neo-gate/{VOICE}", "state": "success"}]})
    assert engine._failures_at(CAND, "candidate") == {f"github:neo-gate/{WEB}"}
    assert fetched == []


def test_artifact_download_follows_redirect_without_auth(engine, monkeypatch):
    """The real fetcher: list -> 302 -> blob URL fetched WITHOUT the token."""
    import urllib.error
    import urllib.request
    import types
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"failures-{WEB}.txt", _art(WEB, CAND, OLD))
    blob = buf.getvalue()
    fake_app = types.SimpleNamespace(
        API_BASE="https://api.github.com", get_token=lambda: "tok",
        _api=lambda path, auth: {"artifacts": [
            {"id": 7, "name": f"neo-gate-failures-{WEB}", "expired": False}]})
    monkeypatch.setitem(sys.modules, "neo.domain.github_app", fake_app)
    monkeypatch.setitem(sys.modules, "neo", types.SimpleNamespace(__path__=[]))
    monkeypatch.setitem(sys.modules, "neo.domain", types.SimpleNamespace(github_app=fake_app))
    monkeypatch.setattr(engine, "_github_repo", lambda: "o/r")

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Opener:
        def open(self, req, timeout=None):
            assert req.get_header("Authorization") == "Bearer tok"
            raise urllib.error.HTTPError(req.full_url, 302, "Found",
                                         {"Location": "https://blob.example/x"}, None)
    seen = []
    monkeypatch.setattr(urllib.request, "build_opener", lambda *h: _Opener())
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda url, timeout=None: seen.append(url) or _Resp(blob))
    assert engine._github_leg_failures_text("2002", WEB) == _art(WEB, CAND, OLD)
    assert seen == ["https://blob.example/x"], "the blob URL is fetched bare (a str, no auth header)"


# --- the diff ----------------------------------------------------------------

def test_same_failures_on_both_sides_passes(engine, monkeypatch):
    _wire(engine, monkeypatch, {BASE: {WEB}, CAND: {WEB}},
          {(BASE, WEB): _art(WEB, BASE, OLD),
           (CAND, WEB): _art(WEB, CAND, OLD)})
    note = engine._check_tests(CAND)
    assert note.startswith("no new failures (baseline 2, candidate 2")
    assert "suite level" not in note


def test_an_extra_failure_in_an_already_red_leg_refuses_and_names_it(engine, monkeypatch):
    """THE hole: the web leg red on both sides, one more test broken."""
    _wire(engine, monkeypatch, {BASE: {WEB}, CAND: {WEB}},
          {(BASE, WEB): _art(WEB, BASE, OLD),
           (CAND, WEB): _art(WEB, CAND, OLD + [NEW])})
    with pytest.raises(engine.PromotionRefused) as ei:
        engine._check_tests(CAND)
    assert NEW in str(ei.value)
    assert "1 test(s) fail on this branch" in str(ei.value)
    assert ei.value.new_failures == {WEB: [NEW]}
    assert not getattr(ei.value, "environmental", False)


def test_a_candidate_that_fixes_some_still_passes(engine, monkeypatch):
    _wire(engine, monkeypatch, {BASE: {WEB}, CAND: {WEB}},
          {(BASE, WEB): _art(WEB, BASE, OLD),
           (CAND, WEB): _art(WEB, CAND, OLD[:1])})
    assert "fixes 1" in engine._check_tests(CAND)


def test_both_sides_without_detail_keep_todays_behaviour_and_say_so(engine, monkeypatch):
    _wire(engine, monkeypatch, {BASE: {WEB}, CAND: {WEB}}, {})
    note = engine._check_tests(CAND)
    assert note.startswith("no new failures")
    assert "suite level only" in note and WEB in note


def test_suite_level_baseline_vs_per_test_candidate_refuses(engine, monkeypatch):
    """MIXED: the deploy commit predates the workflow change (or its artifact
    expired). Re-fetched once; still mixed -> refusal, never a pass."""
    fetched = _wire(engine, monkeypatch, {BASE: {WEB}, CAND: {WEB}},
                    {(CAND, WEB): _art(WEB, CAND, OLD)})
    with pytest.raises(engine.PromotionRefused) as ei:
        engine._check_tests(CAND)
    msg = str(ei.value)
    assert "no per-test failure list" in msg and "Re-run the CI workflow" in msg
    assert OLD[0] in msg
    assert not getattr(ei.value, "environmental", False)
    assert fetched.count((BASE, WEB)) == 2, "the baseline was re-fetched once"


def test_per_test_baseline_vs_suite_level_candidate_refuses(engine, monkeypatch):
    _wire(engine, monkeypatch, {BASE: {WEB}, CAND: {WEB}},
          {(BASE, WEB): _art(WEB, BASE, OLD)})
    with pytest.raises(engine.PromotionRefused) as ei:
        engine._check_tests(CAND)
    assert "Merge origin/" in str(ei.value)


def test_a_stale_suite_level_baseline_cache_is_refreshed_not_trusted(engine, monkeypatch):
    """An OLD engine cached the deploy head as {github:neo-gate/<web leg>}. The
    new engine re-fetches it, diffs per test, and rewrites the cache."""
    engine._baseline_cache_write(BASE, {f"github:neo-gate/{WEB}"})
    _wire(engine, monkeypatch, {BASE: {WEB}, CAND: {WEB}},
          {(BASE, WEB): _art(WEB, BASE, OLD),
           (CAND, WEB): _art(WEB, CAND, OLD + [NEW])})
    with pytest.raises(engine.PromotionRefused) as ei:
        engine._check_tests(CAND)
    assert ei.value.new_failures == {WEB: [NEW]}
    assert engine._baseline_cache_read(BASE) == set(OLD)


def test_a_newly_red_leg_without_detail_still_refuses(engine, monkeypatch):
    """Baseline green, candidate red with no artifact: refused, as always."""
    _wire(engine, monkeypatch, {CAND: {CORE}}, {})
    with pytest.raises(engine.PromotionRefused) as ei:
        engine._check_tests(CAND)
    assert f"github:neo-gate/{CORE}" in str(ei.value)


# --- the workflow --------------------------------------------------------------
