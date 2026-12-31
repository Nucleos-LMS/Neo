"""Prior-work recall must not cross the tenant boundary.

PRIOR_WORK_POLICY tells EVERY turn, on every
surface, to run ``store.search_tasks_by_topic(<topic>)`` before answering a
"what have we done on X" ask. If that method searches the whole ``tasks``
table, one member's turn can read out another member's private task. The API
layer's ScopedStore is not in that path; the model
calls the Store directly, exactly as the prompt tells it to.

Two halves, both pinned here:
  * the base Store REFUSES an unscoped topic search (there is no safe default —
    a turn that forgets the scope must fail, not leak), and
  * the prompt that drives the call names the turn's owner and tells the model
    to check ``tasks.owner_email`` before citing anything.

Plus the second leak on the same path: finding a task and READING it are
separate calls, and ``list_vulcan_messages`` was ungated on ScopedStore.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import shared_prompts  # noqa: E402
from neo.core import storage  # noqa: E402

ALEX = "alex@example.com"
HARP = "person13@example.com"
TOPIC = "quarterly renewal pricing"


def _task(st: storage.Store, *, owner: str | None, message: str, n: int) -> int:
    num, _ = st.get_or_create_task(
        thread_ts=f"t-{n}",
        session_uuid=f"s-{n}",
        conversation_id=f"c-{n}",
        local_task_id=str(n),
        user_message=message,
        now=int(time.time()),
        task_kind="dm_claude",
        owner_email=owner,
    )
    return num


@pytest.fixture()
def seeded(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    st = storage.Store(tmp_path / "state.db")
    nums = {
        "alex": _task(st, owner=ALEX, message=f"draft the {TOPIC} email", n=1),
        "harp": _task(st, owner=HARP, message=f"what is our {TOPIC} policy", n=2),
        "legacy": _task(st, owner=None, message=f"old {TOPIC} thread", n=3),
    }
    st.append_vulcan_message(
        task_number=nums["alex"], author="echo", source="web",
        body="Alex's private draft body", now=int(time.time()),
    )
    return st, nums


# --------------------------------------------------------------------------- #
# The storage half
# --------------------------------------------------------------------------- #

def test_unscoped_topic_search_refuses(seeded):
    """No safe default: an unscoped call must raise, not span every owner."""
    st, _ = seeded
    with pytest.raises(ValueError) as exc:
        st.search_tasks_by_topic(TOPIC)
    assert "owner" in str(exc.value).lower()


def test_member_search_sees_only_their_own(seeded):
    st, nums = seeded
    got = {t["task_number"] for t in st.search_tasks_by_topic(TOPIC, owner_email=HARP)}
    assert got == {nums["harp"]}, (
        "a member's topic search returned another owner's task"
    )


def test_member_does_not_inherit_legacy_null_owner_rows(seeded):
    """Legacy single-tenant rows are Alex's history, not a new member's."""
    st, nums = seeded
    got = {t["task_number"] for t in st.search_tasks_by_topic(TOPIC, owner_email=HARP)}
    assert nums["legacy"] not in got


def test_primary_keeps_their_own_plus_legacy(seeded):
    st, nums = seeded
    got = {t["task_number"] for t in st.search_tasks_by_topic(TOPIC, owner_email=ALEX)}
    assert got == {nums["alex"], nums["legacy"]}


def test_all_owners_flag_is_explicit_and_still_works(seeded):
    """The ranked /api search pool spans the table on purpose — its caller
    hands in a ScopedStore. The flag has to exist, and has to be opt-in."""
    st, nums = seeded
    got = {t["task_number"] for t in st.search_tasks_by_topic(TOPIC, all_owners=True)}
    assert got == set(nums.values())


def test_scoped_store_never_widens(seeded):
    """A ScopedStore ignores all_owners and refuses to answer for someone else."""
    st, nums = seeded
    harp_view = st.for_owner(HARP)
    assert {t["task_number"] for t in harp_view.search_tasks_by_topic(TOPIC)} == {
        nums["harp"]
    }
    assert {
        t["task_number"]
        for t in harp_view.search_tasks_by_topic(TOPIC, all_owners=True)
    } == {nums["harp"]}
    assert harp_view.search_tasks_by_topic(TOPIC, owner_email=ALEX) == []


def test_scoped_store_transcript_read_is_owner_gated(seeded):
    """Finding a task and reading it are two leaks. The second one is here:
    search -> list_vulcan_messages(n) handed over the message bodies."""
    st, nums = seeded
    harp_view = st.for_owner(HARP)
    assert harp_view.list_vulcan_messages(nums["alex"]) == []
    alex_view = st.for_owner(ALEX)
    bodies = [m["body"] for m in alex_view.list_vulcan_messages(nums["alex"])]
    assert "Alex's private draft body" in bodies


# --------------------------------------------------------------------------- #
# The prompt half
# --------------------------------------------------------------------------- #

def test_prompt_pins_the_turn_owner_into_the_snippet():
    """Now the scope is not a value the model fills in: the
    snippet names the scoped CLI, which reads the turn's principal token.
    No owner argument to get wrong, no raw Store at all."""
    text = shared_prompts.prior_work_policy(HARP)
    assert "neo store search" in text  # `neo` → tools/neo_turn_store.py
    assert "NEO_TURN_TOKEN" in text
    assert "Store(Path(" not in text and "owner_email=" not in text
    assert shared_prompts._TURN_OWNER_SENTINEL not in text


def test_prompt_without_an_address_leaves_a_placeholder_not_a_handle():
    """``user`` is the skills key and is a bare handle on some surfaces. The
    scope no longer rides the prompt at all — the turn's principal token
    carries it — so whatever the surface knows, the text names no owner
    and leaks no placeholder."""
    for value in (None, "", "alex", HARP):
        text = shared_prompts.prior_work_policy(value)
        assert shared_prompts._TURN_OWNER_SENTINEL not in text
        assert "owner_email" not in text
        assert "neo store " in text


def test_prompt_demands_an_ownership_check_before_citing():
    """Finding and reading share one scope: the CLI's task/messages answer
    only for the requester's own or shared tasks, and another owner's task
    does not exist for the turn."""
    text = shared_prompts.prior_work_policy(HARP)
    low = text.lower()
    assert "only way into the store from a turn" in low
    assert "`task <n>` and" in text and "`messages <n>`" in text
    assert "all_owners=true" in low  # names the flag so it isn't reached for
    assert "does not exist for this turn" in low
    assert "store.list_vulcan_messages" not in text and "s.get_task(" not in text


def test_core_prompt_carries_the_scoped_snippet():
    """The policy is only real if build_core_prompt renders it."""
    prompt = shared_prompts.build_core_prompt(surface="web", user=HARP)
    assert "neo store search" in prompt
    assert "Store(Path(" not in prompt


# --------------------------------------------------------------------------- #
# The ranked full-text search takes the same scope, for the same reason
# --------------------------------------------------------------------------- #

def _nums(rows):
    return {r["task_number"] for r in rows}


@pytest.mark.parametrize("scope", [{}, {"owner_email": None}, {"owner_email": "  "}])
def test_unscoped_fts_refuses(seeded, scope):
    st, _ = seeded
    with pytest.raises(ValueError, match="owner"):
        st.search_tasks_fts(TOPIC, **scope)


def test_unscoped_fts_refuses_even_an_empty_query(seeded):
    """A caller that forgot the scope must find out on its first call."""
    with pytest.raises(ValueError, match="owner"):
        seeded[0].search_tasks_fts("")


def test_fts_for_a_member_returns_only_their_rows(seeded):
    st, n = seeded
    assert _nums(st.search_tasks_fts(TOPIC, owner_email=HARP.upper())) == {n["harp"]}
    # a MESSAGE body match in somebody else's thread stays out too
    assert st.search_tasks_fts("private draft body", owner_email=HARP) == []


def test_fts_for_the_primary_includes_legacy_unowned_rows(seeded):
    st, n = seeded
    assert _nums(st.search_tasks_fts(TOPIC, owner_email=ALEX)) == {n["alex"], n["legacy"]}
    assert _nums(st.search_tasks_fts("private draft body", owner_email=ALEX)) == {n["alex"]}


def test_fts_all_owners_is_explicit(seeded):
    st, n = seeded
    assert _nums(st.search_tasks_fts(TOPIC, all_owners=True)) == set(n.values())


def test_scoped_store_fts_never_widens(seeded):
    st, n = seeded
    mine = st.for_owner(HARP)
    assert _nums(mine.search_tasks_fts(TOPIC)) == {n["harp"]}
    assert _nums(mine.search_tasks_fts(TOPIC, all_owners=True)) == {n["harp"]}
    assert _nums(mine.search_tasks_fts(TOPIC, owner_email=HARP)) == {n["harp"]}
    assert mine.search_tasks_fts(TOPIC, owner_email=ALEX) == []


def test_ranked_search_still_gets_its_full_text_candidates(seeded):
    """web/task_search swallows retrieval errors, so a refusal there would
    silently drop every message-body match instead of failing."""
    from neo.web import task_search
    st, n = seeded
    assert n["alex"] in task_search.retrieve(st, "private draft body")
    assert n["alex"] not in task_search.retrieve(st.for_owner(HARP), "private draft body")
