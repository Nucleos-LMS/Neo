"""Tasks split view has ONE backdrop, and task rows are glass panes.

Avery: "the two bgs looks bad on tasks list expanded desktop view,
should be one bg, and the tasks themselves should be transparent glass like the
apps, not just nothing with a divider". Each lane painted its own ocean-topo +
glows, so the topo broke at the divider. Source-shape gate:
  * TaskDetailShell paints the shared backdrop and hands sharedBackdrop to the thread;
  * the thread drops its ocean-topo + glows when sharedBackdrop is set;
  * the lane list drops its fixed backdrop when inLane;
  * task rows are .task-glass panes in the shared CLEAR GLASS rule set, no divide-y.
"""
from __future__ import annotations

import re
from pathlib import Path

_SRC = Path(__file__).resolve().parents[3] / "web" / "src"
_SHELL = (_SRC / "components" / "TaskDetailShell.tsx").read_text()
_CHAT = (_SRC / "pages" / "TaskChatPage.tsx").read_text()
_LIST = (_SRC / "pages" / "TaskListPage.tsx").read_text()
_CSS = (_SRC / "styles" / "index.css").read_text()


def test_shell_paints_one_shared_backdrop():
    assert "data-shared-backdrop" in _SHELL
    m = re.search(r"data-shared-backdrop[^>]*>(.*?)\{split && lane(?:Open|Shown)", _SHELL, re.S)
    assert m and "ocean-topo" in m.group(1) and "aurora-soft" in m.group(1)
    assert "sharedBackdrop={split}" in _SHELL


def test_thread_skips_its_own_backdrop_in_split():
    assert "!sharedBackdrop && 'ocean-topo'" in _CHAT
    assert "'ocean-topo thread-glass" not in _CHAT
    assert re.search(r"\{!sharedBackdrop && \(\s*<div aria-hidden data-thread-glows", _CHAT)


def test_lane_list_skips_its_own_backdrop():
    assert re.search(r"\{!inLane && <>\s*<div aria-hidden className=\"ocean-topo", _LIST)


def test_task_rows_are_glass_not_dividers():
    assert "divide-y" not in _LIST
    assert "'task-glass group" in _LIST
    block = _CSS[_CSS.index("/* CLEAR GLASS FOR THREAD"):_CSS.index("/* GLASS LOGOS")]
    for sel in (".task-glass,", ".task-glass::before", ":root[data-theme='dark'] .task-glass,",
                ":root:not([data-theme]) .task-glass,"):
        assert sel in block, sel
