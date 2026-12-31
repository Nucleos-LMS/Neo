"""A swipe scrolls the page even while Neo drives.

On a phone the right-pane browser could not be scrolled at all with Neo at
the wheel: the server dropped every 'wheel' along with taps and keys. A
scroll only moves the VIEW, so it now goes through; taps, keystrokes and
field reveals are still dropped, since those would fight Neo's clicks.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT.parent.parent))

from neo.web.routes import browser_session as bs  # noqa: E402


def test_scroll_goes_through_while_neo_drives():
    assert bs._human_input_blocked("wheel", "neo") is False


@pytest.mark.parametrize("t", ["m", "txt", "key", "reveal"])
def test_taps_and_keys_are_still_dropped_while_neo_drives(t):
    assert bs._human_input_blocked(t, "neo") is True


@pytest.mark.parametrize("t", ["m", "wheel", "txt", "key", "reveal"])
def test_nothing_is_dropped_while_the_human_drives(t):
    assert bs._human_input_blocked(t, "you") is False


def test_the_socket_loop_uses_the_predicate():
    # The predicate is only worth testing if the input loop actually asks it.
    src = Path(bs.__file__).read_text()
    assert 'elif _human_input_blocked(t, holder.get("control")):' in src
    assert '("m", "wheel", "txt", "key", "reveal") and holder.get("control") == "neo"' not in src
