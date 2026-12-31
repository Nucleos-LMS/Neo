"""The thread header must never push the page wider than a phone.

The regression this pins: the hands-free headset toggle added ~30px to the
header meta row's right-end cluster, whose wrapper span carried shrink-0 —
so instead of the model label truncating, the steering wheel got shoved past
the viewport edge. Chromium clips it silently; iOS Safari widens the page
and the whole app pans sideways. Round THREE of this exact lesson (the
comment above the row already said "stays SHRINKABLE … can never force the
page wider than the screen again"), so now it is a gate, not a comment.

Deliberately Python over the TSX source, same as test_handsfree_audio_mode:
web has no JS test runner, and these are presence/shape assertions.
Run with ECHO_ALLOW_ANY_BRANCH=1 on a selfmod branch.
"""
from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_HEADER = _REPO / "web" / "src" / "components" / "TaskHeader.tsx"


def _code() -> str:
    return _HEADER.read_text()


def test_the_right_end_cluster_can_give_width_back():
    """The ml-auto cluster (model picker + hands-free + steering wheel) once
    carried shrink-0 and pushed the wheel off-screen. TaskHeader.tsx now keeps
    shrink-0 on the cluster on purpose (it never gives width back to the tools
    strip, which scrolls and truncates on its own), so the width has to come
    from INSIDE it: the model picker is min-w-0 and its label truncates, and
    hides outright on phone widths."""
    code = _code()
    m = re.search(r'className="ml-auto flex ([^"]*)"', code)
    assert m, "the header meta row's ml-auto cluster span is gone — if it was renamed, update this gate"
    assert "shrink-0" in m.group(1).split(), (
        "the cluster lost shrink-0 — the tools strip would squeeze the controls"
    )
    picker = code.split("function ModelPicker", 1)[1]
    assert "min-w-0" in picker, "the model picker can no longer shrink inside the cluster"


def test_the_status_pill_label_gives_way_not_the_page():
    """On the narrowest screens the pill's word truncates; a pill that cannot
    shrink reintroduces the overflow one block to the left."""
    code = _code()
    pill = code.split("function StatusPill", 1)[1].split("function ", 1)[0]
    assert "min-w-0" in pill, "StatusPill is no longer shrinkable"
    assert "shrink-0 items-center gap-1 rounded-pill" not in pill, (
        "StatusPill went back to shrink-0 — at 320px it shoves the toggles off-screen"
    )
    assert re.search(r'<span className="truncate[^"]*">\{label\}</span>', pill), (
        "StatusPill's label no longer truncates — a long word overflows the pill"
    )


def test_the_model_name_hides_on_phone_widths():
    """Both labels half-truncated ('wo…' + 'F..') read as a rendering bug; on
    phone widths the model name hides outright and the picker stays an icon."""
    code = _code()
    picker = code.split("function ModelPicker", 1)[1]
    assert re.search(r'className="truncate[^"]*max-\[430px\]:hidden[^"]*"', picker) or \
           re.search(r'className="[^"]*max-\[430px\]:hidden[^"]*truncate[^"]*"', picker), (
        "the model label no longer hides at phone widths — it will fight the "
        "status pill for space and both come out mangled"
    )


# ---------------------------------------------------------------------------
# Per-task spend badge: a dollar amount as a tiny icon, in the task itself
# and on the task list. The condition is
# that SEEING the number must not cost tokens, so the badge is fed by
# the CLI's own per-turn accounting — these tests pin the surface, and that
# the chip can never re-break the header width lesson above.
# ---------------------------------------------------------------------------

_LIST = _REPO / "web" / "src" / "pages" / "TaskListPage.tsx"
_MONEY = _REPO / "web" / "src" / "lib" / "money.ts"


def test_task_header_api_exposes_running_spend():
    """One serializer feeds both the thread header and the task list, so
    cost has to ride on _task_header or only one surface would show it."""
    import sys

    sys.path.insert(0, str(_REPO))
    from neo.web.routes.tasks import _task_header  # noqa: WPS433

    hdr = _task_header({"task_number": 7, "cost_usd": 0.4242, "cost_turns": 3})
    assert hdr["cost_usd"] == 0.4242
    assert hdr["cost_turns"] == 3
    # A task that has never run reports 0, not None — the UI hides it, but
    # the field must always be a number so the client never has to guard.
    bare = _task_header({"task_number": 8})
    assert bare["cost_usd"] == 0.0 and bare["cost_turns"] == 0


def test_spend_chip_renders_on_both_surfaces():
    header, lst = _code(), _LIST.read_text()
    assert "fmtUSD(costUsd)" in header, "thread header lost its spend chip"
    assert "fmtUSD(t.cost_usd)" in lst, "task list row lost its spend chip"


def test_spend_chip_cannot_widen_the_header():
    """Round FOUR of the header-width lesson: anything added to the meta row
    is shrink-0 only if it is tiny and fixed. The chip is <=6 chars, but it
    must still sit inside the row's existing shrink discipline, never in the
    ml-auto cluster that already pushed the page sideways."""
    header = _code()
    chip = header.split("fmtUSD(costUsd)")[1][:400]
    assert "shrink-0" in chip, "spend chip must not be shrinkable-ambiguous"
    assert "ml-auto" not in chip, "spend chip must stay out of the right cluster"


def test_money_formatter_never_prints_zero_dollars():
    """'$0.00' reads as 'this was free'. Sub-cent work shows '<$0.01' and a
    thread that has cost nothing shows NOTHING (empty string = chip hidden)."""
    money = _MONEY.read_text()
    assert "'<$0.01'" in money
    assert "if (n <= 0) return ''" in money
    # Big numbers drop the cents — a $100 thread should not read "$100.09".
    assert "Math.round(n)" in money


# ---------------------------------------------------------------------------
# The spend badge is OPT-IN: a user setting, off by
# default. The number keeps accumulating and the API keeps serving it — only
# the painting is gated — so these pin the gate on BOTH surfaces, the default,
# and the Settings control that flips it.
# ---------------------------------------------------------------------------

_SETTINGS_PAGE = _REPO / "web" / "src" / "pages" / "SettingsPage.tsx"
_API_TS = _REPO / "web" / "src" / "lib" / "api.ts"


def test_spend_chip_is_gated_on_the_preference():
    header, lst = _code(), _LIST.read_text()
    assert "showCost && fmtUSD(costUsd)" in header, (
        "the thread header's spend chip renders unconditionally again — it is "
        "opt-in, so it must be gated on useShowThreadCost()"
    )
    assert "showCost && fmtUSD(t.cost_usd)" in lst, (
        "the task-list spend chip renders unconditionally again"
    )
    for name, src in (("header", header), ("list", lst)):
        assert "useShowThreadCost" in src, f"{name} never reads the preference"


def test_preference_defaults_to_off_everywhere():
    """Off by default in the three places a default could leak in: the stored
    setting, the localStorage mirror, and the hook's server snapshot."""
    import sys

    sys.path.insert(0, str(_REPO))
    from neo.core.storage import DEFAULT_USER_SETTINGS  # noqa: WPS433

    assert DEFAULT_USER_SETTINGS["show_thread_cost"] is False

    money = _MONEY.read_text()
    # The mirror reads "1" for on: anything else (absent, blocked storage,
    # a stale value) is off.
    assert "=== '1'" in money, "the cached preference stopped being opt-in"
    assert "catch {\n    return false" in money, (
        "blocked localStorage must read as off, not throw or default on"
    )
    assert "() => false" in money, (
        "useSyncExternalStore's server snapshot must be false, or SSR/hydration "
        "would paint a badge the person never asked for"
    )


def test_settings_exposes_the_toggle():
    page = _SETTINGS_PAGE.read_text()
    assert "show_thread_cost: next" in page, "Settings can no longer save the preference"
    assert 'aria-label="Show thread cost"' in page, "the toggle switch is gone"
    assert "cacheShowThreadCost" in page, (
        "saving must refresh the cached copy, or the open task list keeps "
        "painting the old answer until a reload"
    )
    assert "show_thread_cost: boolean" in _API_TS.read_text(), (
        "UserSettings lost the field — the Settings page would save a key the "
        "type system no longer knows about"
    )
