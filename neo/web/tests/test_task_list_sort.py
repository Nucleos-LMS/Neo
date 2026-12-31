"""The task list's sort pills: what they offer, and what they order.

the super admin: *"if prices are turned on, an option to sort the task list
by cost; descending, on either root list or a search query. Should add also
option to sort by date, oldest, newest, and most messages."*

Three things have to hold and are easy to break by accident:

1. Cost sort is tied to the cost BADGE setting. Sorting by a column you
   cannot see is a riddle, and a saved 'cost' preference outlives the switch
   that offered it, so turning the badge off has to take its sort with it.
2. The same pills work on search results. That was the explicit ask, and it
   is the half most likely to be dropped, because search had its own
   ranked-order branch that ignored the sort entirely.
3. A search hit older than the loaded page is built from the DETAIL payload,
   not from a list row. If that payload has no msg_count, the row sorts as
   if the thread were empty.

Python over the TSX for the UI half, same as test_task_header_layout: there
is no JS test runner in web and these are shape assertions.
Run with ECHO_ALLOW_ANY_BRANCH=1 on a selfmod branch.
"""
from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_LIST = _REPO / "web" / "src" / "pages" / "TaskListPage.tsx"
_API = _REPO / "neo" / "web" / "routes" / "api.py"


def _code() -> str:
    return _LIST.read_text()


def test_every_order_the_owner_asked_for_exists():
    code = _code()
    m = re.search(r"type SortKey = ([^\n]+)", code)
    assert m, "SortKey is gone — if it moved, update this gate"
    keys = set(re.findall(r"'([a-z]+)'", m.group(1)))
    for want in ("recent", "oldest", "messages", "cost"):
        assert want in keys, f"the {want!r} sort disappeared from SortKey"
    labels = dict(re.findall(r"key: '([a-z]+)', label: '([^']+)'", code))
    assert labels.get("recent") == "Newest", "newest-first lost its label"
    assert labels.get("oldest") == "Oldest"
    assert labels.get("messages") == "Messages"
    assert labels.get("cost") == "Cost"


def test_cost_sort_is_hidden_and_inert_without_the_badge():
    """Both halves: the pill is filtered out of the options, AND a saved
    'cost' falls back — a filtered pill alone would still order the list."""
    code = _code()
    assert "o => !o.needsCost || showCost" in code, (
        "the Cost pill is no longer filtered by the cost preference"
    )
    assert "needsCost: true" in code, "Cost stopped being marked as needing the badge"
    assert re.search(
        r"key === 'cost' && !showCost \? 'recent'", code
    ), "a stored 'cost' sort no longer falls back when the badge is off"
    for name in ("listSort", "resultSort"):
        assert f"const {name} = effectiveSort(" in code, (
            f"{name} stopped going through the cost guard, so a hidden number "
            f"could still be ordering the rows"
        )
    # And the guarded value, not the raw preference, is what actually sorts.
    assert "sortTasks(tasks, listSort)" in code
    assert "sortTasks(rows, resultSort)" in code
    assert "sortTasks(tasks, sort)" not in code, (
        "the root list sorts by the raw saved key again, bypassing the guard"
    )


def test_cost_and_messages_sort_descending_with_a_recency_tiebreak():
    """Descending was the explicit ask: the question is 'what is costing me
    money', so the most expensive thread is row one."""
    code = _code()
    assert "spend(b) - spend(a) || ts(b) - ts(a)" in code, (
        "cost no longer sorts biggest-first with a recency tiebreak"
    )
    assert "msgs(b) - msgs(a) || ts(b) - ts(a)" in code, (
        "messages no longer sorts most-first with a recency tiebreak"
    )
    # Missing numbers must read as zero rather than NaN — one NaN comparator
    # result scrambles the whole array.
    assert "isFinite(t.cost_usd) ? t.cost_usd : 0" in code
    assert "typeof t.msg_count === 'number' ? t.msg_count : 0" in code


def test_the_pills_also_order_search_results():
    code = _code()
    assert "setSearchSort(key)" in code, (
        "tapping a sort pill during a search no longer re-orders the results"
    )
    assert "{ key: 'relevance', label: 'Best match' }" in code, (
        "search lost the ranked order as an option, so there is no way back "
        "to the server's ranking once you sort"
    )
    assert "return arr // search rank" in code, (
        "'relevance' must leave the server's order alone"
    )
    assert "setSearchSort('relevance')" in code, (
        "clearing the box must reset the search order, or the next search "
        "silently opens in the previous one"
    )
    # The search order is kept apart from the saved root-list preference.
    body = code.split("const chooseSort")[1]
    assert body.index("setSearchSort(key)") < body.index("setSort(key)"), (
        "choosing a sort during a search falls through to the root list's "
        "saved preference"
    )
    assert "SORT_OPTIONS.some(o => o.key === saved)" in code, (
        "the saved preference is no longer validated against the real options; "
        "'relevance' must never restore as a root-list sort"
    )


def test_a_search_hit_outside_the_loaded_page_carries_its_message_count():
    """The row comes from GET /api/tasks/{n}; the list's count is a separate
    grouped query. Both must use the same helper or Messages sorting lies."""
    api = _API.read_text()
    assert "def _msg_counts(" in api, "the shared message-count helper is gone"
    assert api.count("_msg_counts(") >= 3, (
        "the detail endpoint stopped reusing the list's count helper"
    )
    assert 'header["msg_count"] = int(_msg_counts(base, [task_number])' in api, (
        "task detail no longer returns msg_count, so a search hit older than "
        "the loaded page sorts as an empty thread"
    )
    # One grouped query, never a per-task loop.
    helper = api.split("def _msg_counts(")[1].split("\n@router")[0]
    assert "GROUP BY task_number" in helper
    assert helper.count("c.execute(") == 1, "the helper grew into an N+1"
