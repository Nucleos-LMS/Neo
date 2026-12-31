"""Handing a refused branch back to Neo: the offer, and what it asks for.

A refused promotion must offer a way to have Neo resolve it, and the ask must
fit the refusal. Two separate defects.

THE OFFER. "Ask Neo to resolve" existed only on the live error banner —
the state this page holds right after YOUR tap fails. The promotion runner
is detached, so most refusals land minutes later, in the history list, on a
page that has no such state; reloading also threw it away. The refusal stayed
visible and the way out did not.

WHAT IT ASKS FOR. The prompt said one thing regardless of the refusal: merge
the deploy branch in and fix the conflicts. Those refusals can be
TEST failures on branches that were already fast-forward, so the instruction
was a no-op and each turn had to work out the real job before starting.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

from neo.web.routes.selfmod import _resolve_prompt, _resolve_steps  # noqa: E402

DEPLOY = "unify/identity-vault-p0"
BRANCH = "selfmod/promote-fifo-autocatchup-2026-10-28"

TEST_REFUSAL = (
    "2 test(s) fail on this branch that pass on unify/identity-vault-p0 "
    "(baseline 17 failing, candidate 12):\n"
    "  neo/tests/integration/test_real_claude_sdk.py::test_real_sdk_query_makes_a_tool_call"
)
BEHIND_REFUSAL = (
    f"{BRANCH} is not a fast-forward of {DEPLOY}: the deploy branch has "
    "moved 3 commit(s) since this branch was cut."
)
TRAILER_REFUSAL = (
    "commit 5a723963 has no `Authorized-By:` trailer — every selfmod commit "
    "must name the requester."
)


def test_a_test_refusal_is_not_answered_with_a_merge():
    """THE BUG. A fast-forward branch refused on tests was told to merge the
    deploy branch in — a no-op that reads like the whole job."""
    steps = _resolve_steps(TEST_REFUSAL, BRANCH, DEPLOY)
    low = steps.lower()
    assert "test refusal" in low
    assert "reproduce" in low, "the first move on a test refusal is to reproduce it"
    assert "deploy commit" in low, (
        "and to run the same test at the deploy commit — a failure in both "
        "places was never this branch's doing")
    assert "do not assume the branch is behind" in low


def test_a_test_refusal_says_what_to_do_when_it_does_not_reproduce():
    """The live-SDK case: red once in the suite, green on every re-run. Fix
    the flake; do not re-roll the gate until it comes up green."""
    low = _resolve_steps(TEST_REFUSAL, BRANCH, DEPLOY).lower()
    assert "does not reproduce" in low
    assert "evidence" in low
    assert "flake" in low


def test_a_behind_branch_still_gets_the_merge_instruction():
    low = _resolve_steps(BEHIND_REFUSAL, BRANCH, DEPLOY).lower()
    assert f"origin/{DEPLOY}".lower() in low
    assert "both sides" in low
    assert "never a rebase" in low


def test_a_missing_authorizer_is_told_to_add_the_trailer():
    low = _resolve_steps(TRAILER_REFUSAL, BRANCH, DEPLOY).lower()
    assert "authorized-by" in low
    assert "requester" in low


def test_an_unrecognised_refusal_does_not_invent_a_job():
    low = _resolve_steps("something nobody has seen before", BRANCH, DEPLOY).lower()
    assert "work out what the refusal" in low


@pytest.mark.parametrize("reason", [TEST_REFUSAL, BEHIND_REFUSAL, TRAILER_REFUSAL, ""])
def test_every_prompt_keeps_the_invariants(reason):
    """Whatever the refusal, the turn must not ship it itself and must not
    touch the deployed tree — those two are why this hand-back exists."""
    out = _resolve_prompt(BRANCH, reason, DEPLOY)
    assert "never the deployed tree" in out
    assert "do not run the promotion yourself" in out.lower()
    assert "Authorized-By:" in out
    assert "--check --task" in out
    assert BRANCH in out


def test_the_refusal_text_itself_is_carried_into_the_prompt():
    """The turn needs the named test ids, not a summary of them."""
    out = _resolve_prompt(BRANCH, TEST_REFUSAL, DEPLOY)
    assert "test_real_sdk_query_makes_a_tool_call" in out


# --------------------------------------------------------------------------- #
# The offer, pinned at the source (there is no JS test runner in this repo)    #
# --------------------------------------------------------------------------- #

def _updates_src() -> str:
    p = _ROOT / "web" / "src" / "components" / "NeoUpdates.tsx"
    if not p.exists():
        pytest.skip("SPA not in this tree")
    return p.read_text()


def test_a_refused_history_row_offers_to_hand_it_back():
    src = _updates_src()
    assert "askNeoFor" in src, (
        "a refusal in the history list must offer 'Ask Neo to resolve' — the "
        "live error banner is gone on reload, and the detached runner refuses "
        "long after the tap")
    assert "stuck.has(r.id)" in src, "the offer must be attached to the row"


def test_the_offer_is_one_per_stuck_branch_not_one_per_refusal():
    """Three refusals of one branch is ONE stuck branch. Scanning
    newest-first and keeping the first row per branch is what does it, and
    it also stops a branch that later SHIPPED from still offering a fix."""
    src = _updates_src()
    body = src[src.index("function stuckRows("):]
    body = body[:body.index("\n}")]
    assert "settled.has(r.branch)" in body and "settled.add(r.branch)" in body
    assert "'refused'" in body


def test_the_row_offer_sends_the_refusal_reason_not_a_placeholder():
    """The whole value of the hand-back is that the turn starts knowing which
    tests failed."""
    src = _updates_src()
    body = src[src.index("const askNeoFor ="):]
    body = body[:body.index("\n  }")]
    assert "r.detail" in body, "the refusal detail is the prompt's payload"


# --------------------------------------------------------------------------- #
# THE TAP'S MEMORY
#
# The page must remember that a refusal was already handed to Neo.
#
# Repeated resolve turns can land in one thread within seconds,
# alternating two branches. They are real taps: the page held the hand-off in
# The endpoint had no memory either, so every tap posted another identical
# turn. And `card_status_payload` kept rendering a refusal that the ledger had
# already approved past, so the offer outlived the thing it was offering about.
#
# Two guards, both server-side, because the state has to survive a reload, a
# second tab and a detached runner that answers minutes later.
# --------------------------------------------------------------------------- #

import importlib  # noqa: E402
import time  # noqa: E402

ALEX = "alex@example.com"
ASK_BRANCH = "selfmod/brief-evals-2026-10-28"


@pytest.fixture()
def ep(tmp_path, monkeypatch):
    """The engine against a throwaway state.db, so the ask ledger is ours.

    `_state_db()` reads the env on every call, so the db swap needs no
    reload — the reload is for ISOLATION. This module is shared with
    test_selfmod_promotion.py, which patches engine attributes directly as
    well as through monkeypatch, and these tests assert on module state
    (`RESOLVE_ASK_TTL_SECS`) that a leaked patch would quietly change.

    Paths come from __file__: the promotion gate runs this suite in a
    DETACHED WORKTREE, and a hardcoded install path would test the deployed
    engine instead of the candidate.
    """
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    sys.path.insert(0, str(_ROOT / "tools"))
    import neo_promote

    return importlib.reload(neo_promote)


def _promotion(ep, branch: str, status: str, sha: str = "abc1234") -> int:
    """One ledger row, as the engine would write it."""
    conn = ep._conn()
    try:
        cur = conn.execute(
            "INSERT INTO selfmod_promotions (branch, sha, approver, status,"
            " detail, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (branch, sha, ALEX, status, None, int(time.time())))
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def test_the_tap_is_remembered_so_the_second_one_can_be_refused(ep):
    """THE BUG, half one. Nothing recorded that a resolve was in flight, so
    every tap was the first tap."""
    assert ep.live_resolve_ask(ASK_BRANCH) is None
    _promotion(ep, ASK_BRANCH, "refused")

    ep.record_resolve_ask(ASK_BRANCH, asked_by=ALEX, task_number=3051)

    ask = ep.live_resolve_ask(ASK_BRANCH)
    assert ask is not None
    assert ask["task_number"] == 3051
    assert ask["asked_by"] == ALEX
    assert ask["asked_at"] > 0


def test_an_approval_after_the_ask_retires_it(ep):
    """THE BUG, half two. brief-evals row 523 was 'approved' at 21:29 while
    row 514's refusal card was still offering to resolve it. A verdict newer
    than the ask means the refusal is history."""
    _promotion(ep, ASK_BRANCH, "refused")
    ep.record_resolve_ask(ASK_BRANCH, asked_by=ALEX, task_number=3051)
    assert ep.live_resolve_ask(ASK_BRANCH) is not None

    _promotion(ep, ASK_BRANCH, "approved", sha="5ada1213")

    assert ep.live_resolve_ask(ASK_BRANCH) is None


def test_a_branch_refused_again_is_one_tap_from_being_handed_back(ep):
    """The guard must not wedge the button. A SECOND refusal is new work
    going wrong, not the one Neo was already asked about — a human has to be
    able to ask again, or 'remembering' becomes 'never offering'."""
    _promotion(ep, ASK_BRANCH, "refused")
    ep.record_resolve_ask(ASK_BRANCH, asked_by=ALEX, task_number=3051)

    _promotion(ep, ASK_BRANCH, "refused", sha="99999999")

    assert ep.live_resolve_ask(ASK_BRANCH) is None


def test_an_ask_the_ledger_never_answers_expires(ep, monkeypatch):
    """The backstop: a resolve turn that died silently leaves a row nothing
    will ever supersede. It must not own the button forever."""
    _promotion(ep, ASK_BRANCH, "refused")
    ep.record_resolve_ask(ASK_BRANCH, asked_by=ALEX, task_number=3051)
    assert ep.live_resolve_ask(ASK_BRANCH) is not None

    monkeypatch.setattr(ep, "RESOLVE_ASK_TTL_SECS", -1)

    assert ep.live_resolve_ask(ASK_BRANCH) is None


def test_asks_are_per_branch_not_one_slot(ep):
    """The shape that caused the storm. The page could only remember ONE
    branch, so two stuck branches took turns erasing each other."""
    other = "selfmod/autopilot-full-selfdrive-2026-10-28"
    for b in (ASK_BRANCH, other):
        _promotion(ep, b, "refused")
        ep.record_resolve_ask(b, asked_by=ALEX, task_number=3051)

    asks = ep.resolve_asks()

    assert set(asks) == {ASK_BRANCH, other}
    assert ep.live_resolve_ask(ASK_BRANCH) is not None
    assert ep.live_resolve_ask(other) is not None


# --------------------------------------------------------------------------- #
# The two surfaces: the endpoint that posts the turn, and the card that offers
# --------------------------------------------------------------------------- #

HEAD_SHA = "5ada1213a0a62a8d928fbf37c12d70acec4f2893"


class _Req:
    """Minimal Starlette-shaped request: session + app.state.store."""

    def __init__(self, store, email, body=None):
        self.session = {"user": {"email": email}} if email else {}
        self._body = body or {}
        self.app = type("A", (), {"state": type("S", (), {"store": store})()})()

    async def json(self):
        return self._body


class _Store:
    """Every branch here already has a task, so resolve() never invents one."""

    def get_task(self, n):
        return {"task_number": int(n), "thread_ts": f"web-{n}", "owner_email": ALEX}


@pytest.fixture()
def route(ep, monkeypatch):
    """The real route module against the throwaway ledger.

    VULCAN_MULTI_USER is pinned because the promotion gate's env has none and
    a role check that silently single-users would pass for the wrong reason.
    """
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    from neo.web.routes import selfmod as mod

    monkeypatch.setattr(ep, "_is_super_admin", lambda email: email == ALEX)
    monkeypatch.setattr(ep, "branch_signals", lambda *a, **k: {})
    monkeypatch.setattr(mod, "_staging_state", lambda b: (False, None))
    monkeypatch.setattr(mod, "_git", lambda *a: HEAD_SHA)
    return mod


@pytest.mark.asyncio
async def test_the_second_tap_posts_no_second_turn(route, ep, monkeypatch):
    """THE BUG. Repeated taps each posted an identical refusal turn.
    The second tap must be ANSWERED, not obeyed — the turn it would post
    tells Neo nothing it is not already working on."""
    from neo.web.routes import tasks as tasks_mod

    posted = []
    monkeypatch.setattr(tasks_mod, "_run_composer_message",
                        lambda **kw: posted.append(kw["body"]))
    ep.remember_branch_task(ASK_BRANCH, 3051)
    _promotion(ep, ASK_BRANCH, "refused")
    body = {"branch": ASK_BRANCH, "reason": "another promotion has held the lock"}

    first = await route.resolve(_Req(_Store(), ALEX, body))
    second = await route.resolve(_Req(_Store(), ALEX, body))

    assert len(posted) == 1, f"the second tap posted another turn: {posted}"
    assert first["task_number"] == 3051 and not first.get("already_asked")
    assert second["already_asked"] is True
    assert second["task_number"] == 3051      # it says where Neo is working
    assert second["asked_at"] == first["asked_at"]


@pytest.mark.asyncio
async def test_a_fresh_refusal_may_be_handed_back_again(route, ep, monkeypatch):
    """The guard is a dedupe, not a lock. New work, newly refused, is a new
    thing to ask about."""
    from neo.web.routes import tasks as tasks_mod

    posted = []
    monkeypatch.setattr(tasks_mod, "_run_composer_message",
                        lambda **kw: posted.append(kw["body"]))
    ep.remember_branch_task(ASK_BRANCH, 3051)
    _promotion(ep, ASK_BRANCH, "refused")
    body = {"branch": ASK_BRANCH, "reason": "1 test(s) fail on this branch"}

    await route.resolve(_Req(_Store(), ALEX, body))
    _promotion(ep, ASK_BRANCH, "refused", sha="99999999")   # it tried, and failed again
    again = await route.resolve(_Req(_Store(), ALEX, body))

    assert len(posted) == 2
    assert not again.get("already_asked")


def test_the_card_stops_offering_a_refusal_the_ledger_approved_past(route, ep, monkeypatch):
    """THE LIVE EXAMPLE. brief-evals: row 514 'refused' 20:36, row 523
    'approved' 21:29 at the commit the card is showing. The card read the
    audit log's refusal, found no if-branch that let a newer approval win,
    and kept rendering a dead refusal with a button under it."""
    now = int(time.time())
    conn = ep._conn()
    try:
        conn.execute(
            "INSERT INTO selfmod_promotions (branch, sha, approver, status,"
            " detail, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (ASK_BRANCH, HEAD_SHA, ALEX, "approved", None, now))
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(route, "_recent_events", lambda b, **k: [
        {"event": "refused", "ts": now - 3000, "reason": "another promotion holds the lock"}])

    out = route.card_status_payload({"branch": ASK_BRANCH}, ALEX)["selfmod"]

    assert out["status"] == "approved", out
    assert out["resolve_ask"] is None       # nothing left to offer to resolve


def test_the_card_says_echo_is_resolving_instead_of_offering_again(route, ep, monkeypatch):
    """What the human sees on reload and in the second tab: the hand-off,
    not the button that posts turn number seventeen."""
    now = int(time.time())
    _promotion(ep, ASK_BRANCH, "refused", sha=HEAD_SHA)
    ep.record_resolve_ask(ASK_BRANCH, asked_by=ALEX, task_number=3051)
    monkeypatch.setattr(route, "_recent_events", lambda b, **k: [
        {"event": "refused", "ts": now - 10, "reason": "another promotion holds the lock"}])

    out = route.card_status_payload({"branch": ASK_BRANCH}, ALEX)["selfmod"]

    assert out["status"] == "refused"
    assert out["resolve_ask"]["task_number"] == 3051
    assert out["resolve_ask"]["asked_by"] == ALEX


@pytest.mark.asyncio
async def test_a_turn_that_never_posted_takes_its_ask_back(route, ep, monkeypatch):
    """The ask promises that a turn EXISTS. If the post blew up, no turn
    exists, and holding the button shut until the TTL would leave the human
    staring at 'Neo is resolving' while nothing resolves."""
    from neo.web.routes import tasks as tasks_mod

    def _boom(**kw):
        raise RuntimeError("composer is down")

    monkeypatch.setattr(tasks_mod, "_run_composer_message", _boom)
    ep.remember_branch_task(ASK_BRANCH, 3051)
    _promotion(ep, ASK_BRANCH, "refused")

    with pytest.raises(RuntimeError):
        await route.resolve(_Req(_Store(), ALEX, {"branch": ASK_BRANCH, "reason": "x"}))

    assert ep.live_resolve_ask(ASK_BRANCH) is None
