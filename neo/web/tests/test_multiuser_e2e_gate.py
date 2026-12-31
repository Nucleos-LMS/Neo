"""The multi-user e2e is a REQUIRED promotion gate.

Verification must use multiple test users. The harness
(tools/e2e/tests/multiuser_e2e.py) drives four synthetic people concurrently
against an isolated Neo; tools/neo_promote.py runs it on every --check and
ship. These tests pin, with the browser run stubbed:

  * the personas are synthetic (@example.test) and the harness ships no org
    data, so the promotion gate's org-data refusal never trips on it;
  * every known bug names a real case, and the required cases exist;
  * a case the candidate fails and the deploy commit passes REFUSES;
  * a case the deploy commit already fails is reported, not a block;
  * a harness that cannot run REFUSES as environmental, never skips;
  * NEO_PROMOTE_MU_E2E=0 is the one way past, and it is recorded;
  * the gate rides _with_e2e, so --skip-tests does not skip it.
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from test_selfmod_promotion import ALEX, _selfmod_branch, world  # noqa: E402,F401

HARNESS = ROOT / "tools" / "e2e" / "tests" / "multiuser_e2e.py"


def _harness():
    spec = importlib.util.spec_from_file_location("multiuser_e2e_under_test", HARNESS)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod          # dataclasses resolve via sys.modules
    spec.loader.exec_module(mod)
    return mod


# ---- the harness itself ---------------------------------------------------

def test_personas_are_synthetic_and_cover_every_role():
    h = _harness()
    emails = [p.email for p in h.PERSONAS]
    assert len(set(emails)) >= 4
    assert all(e.endswith("@example.test") for e in emails)
    roles = {p.role for p in h.PERSONAS}
    assert {"super_admin", "member", "guest"} <= roles
    assert sum(p.role == "member" for p in h.PERSONAS) >= 2


def test_harness_ships_no_org_data():
    text = HARNESS.read_text()
    assert "nucleos" not in text.lower()
    # No address outside the reserved test/example domains.
    for addr in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", text):
        dom = addr.split("@", 1)[1].lower()
        assert dom.endswith((".test", ".invalid", ".example", "example.com",
                             "example.org", "example.test")), addr


def test_required_cases_exist_and_known_bugs_name_real_cases():
    h = _harness()
    required = {"shared_thread_identity", "card_audience", "connections_isolation",
                "apps_catalog_full", "detached_job_starts", "pane_stream",
                "task_search", "send_message", "guest_scope"}
    assert required <= set(h.CASES)
    assert set(h.KNOWN_BUGS) <= set(h.CASES)
    for name, why in h.KNOWN_BUGS.items():
        assert "fix:" in why, f"{name}: a known bug must name its fix"


# ---- the gate ---------------------------------------------------------------

def _report(*cases, unavailable=None):
    rep = {"ok": all(c[1] == "PASS" for c in cases) and not unavailable,
           "cases": [{"name": n, "status": st, "detail": d,
                      "evidence": {"who": "member-a@example.test"}}
                     for n, st, d in cases],
           "seconds": 90.0, "net_violations": ["favicon.example.invalid"]}
    if unavailable:
        rep["unavailable"] = unavailable
    return rep


GREEN = _report(("shared_thread_identity", "PASS", ""), ("pane_stream", "PASS", ""))


class Runner:
    def __init__(self, by_commit=None, default=None):
        self.by_commit = by_commit or {}
        self.default = default
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, commit, label, **kw):
        self.calls.append((commit, label, kw))
        rep = self.by_commit.get(commit, self.default)
        rc = 3 if rep.get("unavailable") else (0 if rep.get("ok") else 1)
        return {"rc": rc, "tail": "", "report": rep}


@pytest.fixture()
def gated(world, monkeypatch):
    ep = world[0]
    for var in ("NEO_PROMOTE_E2E", "ECHO_PROMOTE_E2E",
                "NEO_PROMOTE_MU_E2E", "ECHO_PROMOTE_MU_E2E"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(ep, "_check_tests", lambda sha: "suites green (stub)")
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_check_e2e", lambda sha: "e2e 3/3 passed (stub)")
    return world


def _events(tmp):
    p = tmp / "promotions.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def _deploy_sha(ep):
    return ep._git("rev-parse", f"origin/{ep.DEPLOY_BRANCH}")


def test_green_passes_and_the_note_reaches_the_card(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    run = Runner(default=GREEN)
    monkeypatch.setattr(ep, "_mu_e2e_run", run)
    ep.record_approval(branch, sha, ALEX)      # the e2e with real Claude waits for it
    out = ep.promote(branch, check_only=True)
    assert run.calls and run.calls[0][0] == sha
    assert "multi-user e2e 2/2 passed" in out["tests"]
    assert "multi-user e2e 2/2 passed" in (ep._LAST_E2E_NOTE or "")
    assert "e2e 3/3 passed" in ep._LAST_E2E_NOTE
    assert any(e["event"] == "mu_e2e_passed" for e in _events(tmp))


def test_a_new_regression_refuses_naming_the_case(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    bad = _report(("shared_thread_identity", "FAIL", "member-a ran as owner"),
                  ("pane_stream", "PASS", ""))
    run = Runner(by_commit={sha: bad}, default=GREEN)
    monkeypatch.setattr(ep, "_mu_e2e_run", run)
    with pytest.raises(ep.PromotionRefused) as ei:
        ep.promote(branch, check_only=True)
    reason = str(ei.value)
    assert "shared_thread_identity" in reason and "member-a ran as owner" in reason
    assert "this branch introduced the failure" in reason
    assert not getattr(ei.value, "environmental", False)
    # the deploy commit was measured WITH the candidate's harness
    base = [c for c in run.calls if c[0] != sha]
    assert base and base[0][2].get("harness_from") == sha
    assert any(e["event"] == "mu_e2e_failed" for e in _events(tmp))


def test_a_failure_the_deploy_already_has_is_named_not_blocking(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    bad = _report(("card_audience", "FAIL", "owner's bell rang"),
                  ("pane_stream", "PASS", ""))
    run = Runner(default=bad)            # same failure on the deploy commit
    monkeypatch.setattr(ep, "_mu_e2e_run", run)
    out = ep.promote(branch, check_only=True)
    note = out["tests"]
    assert "already failing on the deploy commit" in note and "card_audience" in note
    assert any(e["event"] == "mu_e2e_known_failures" for e in _events(tmp))


def test_blocked_lookups_alone_are_not_a_failure(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    monkeypatch.setattr(ep, "_mu_e2e_run", Runner(default=GREEN))
    assert GREEN["net_violations"]
    out = ep.promote(branch, check_only=True)
    assert "multi-user e2e 2/2 passed" in out["tests"]


def test_a_harness_that_cannot_run_refuses_never_skips(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    monkeypatch.setattr(ep, "_mu_e2e_run",
                        Runner(default=_report(unavailable="no Chromium")))
    with pytest.raises(ep.PromotionRefused) as ei:
        ep.promote(branch, check_only=True)
    assert "no Chromium" in str(ei.value) and "NEO_PROMOTE_MU_E2E=0" in str(ei.value)
    assert getattr(ei.value, "environmental", False)
    assert any(e["event"] == "mu_e2e_unavailable" for e in _events(tmp))


@pytest.mark.parametrize("var", ["NEO_PROMOTE_MU_E2E", "ECHO_PROMOTE_MU_E2E"])
def test_the_override_is_the_only_way_past_and_it_is_recorded(gated, monkeypatch, var):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    run = Runner(default=_report(("guest_scope", "FAIL", "would refuse")))
    monkeypatch.setattr(ep, "_mu_e2e_run", run)
    monkeypatch.setenv(var, "0")
    out = ep.promote(branch, check_only=True)
    assert run.calls == []
    assert f"multi-user e2e OVERRIDDEN ({var}=0)" in out["tests"]
    over = [e for e in _events(tmp) if e["event"] == "mu_e2e_overridden"]
    assert over and over[0]["var"] == var


def test_skip_tests_does_not_skip_the_multi_user_gate(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    run = Runner(default=GREEN)
    monkeypatch.setattr(ep, "_mu_e2e_run", run)
    note = ep._with_e2e("suites skipped", sha, already_gated=False)
    assert run.calls and "multi-user e2e" in note


def test_the_real_runner_is_stubbed_under_pytest(monkeypatch):
    import neo_promote as ep
    monkeypatch.delenv("NEO_PROMOTE_E2E_REAL", raising=False)
    res = ep._mu_e2e_run("0" * 40, "x")
    assert res.get("stubbed") and res["rc"] == 0


def test_harness_pins_its_own_environment():
    """CI has no box env: the first CI run 401'd at dev-login because the
    multi-user flag came from this box's environment, not the harness. The
    harness sets it, and never inherits the box's real-person allow-list."""
    text = HARNESS.read_text()
    assert '"VULCAN_MULTI_USER": "1"' in text
    assert 'os.environ.pop("VULCAN_ALLOWED_EMAILS", None)' in text
