"""A selfmod card whose promotion already landed is NOT "awaiting your action".

Selfmod card rows are never stamped settled: the Approve & ship tap runs the
promotion engine, which writes the selfmod_promotions ledger, and the card's
live status is resolved from that ledger at poll time (card_status_payload) —
the stored draft meta stays byte-identical. So _card_is_pending must consult
the same ledger, or every promoted card counts pending forever. That is what
put "76 cards awaiting your action" on the owner's screen:
"cards that have already had an action completing them taken".

Semantics under test:
  1. branch's latest ledger row terminal (promoted/rolled_back/retired/
     refused/superseded/killed) → settled;
  2. latest row non-terminal (asked/approved) → pending, even if an OLDER
     terminal row exists (a re-check after a refusal re-arms the card);
  3. no ledger row / no branch in meta → pending (default unchanged);
  4. ledger unreadable → fail open: pending (show, never hide).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import pytest

from neo.web.routes import api  # noqa: E402
from neo.web.routes import selfmod as sm_mod  # noqa: E402


class _Conn:
    def __init__(self, rows):
        self._rows = rows
        self.closed = False

    def execute(self, sql):  # noqa: ARG002 — one query shape
        class _Cur:
            def __init__(self, rows):
                self._rows = rows

            def fetchall(self):
                return list(self._rows)

        return _Cur(self._rows)

    def close(self):
        self.closed = True


def _wire_ledger(monkeypatch, rows):
    """Point _settled_selfmod_branches at a fake ledger and drop the cache.

    Patch the REAL module's _promoter: the implementation does
    ``from . import selfmod``, which resolves via the package attribute when
    the module is already imported — a sys.modules fake is ignored in a full
    suite run (this is exactly how the first CI run went red while the file
    passed alone).
    """
    class _Engine:
        def _conn(self):
            return _Conn(rows)

    monkeypatch.setattr(sm_mod, "_promoter", lambda: _Engine())
    monkeypatch.setattr(api, "_settled_selfmod_cache", (0.0, frozenset()))


def _meta(branch="selfmod/x-2026-11-10"):
    return {"type": "selfmod", "branch": branch, "sha": "abc123",
            "title": "x", "draft_id": f"selfmod--{branch.split('/')[-1]}"}


def test_promoted_branch_card_is_settled(monkeypatch):
    _wire_ledger(monkeypatch, [("selfmod/x-2026-11-10", "asked"),
                               ("selfmod/x-2026-11-10", "promoted")])
    assert api._card_is_pending("draft", _meta(), 0) is False


@pytest.mark.parametrize("status", api._SELFMOD_TERMINAL_STATUSES)
def test_every_terminal_status_settles(monkeypatch, status):
    _wire_ledger(monkeypatch, [("selfmod/x-2026-11-10", status)])
    assert api._card_is_pending("draft", _meta(), 0) is False


def test_waiting_branch_card_stays_pending(monkeypatch):
    _wire_ledger(monkeypatch, [("selfmod/x-2026-11-10", "asked")])
    assert api._card_is_pending("draft", _meta(), 0) is True


def test_recheck_after_refusal_rearms_the_card(monkeypatch):
    # refused, then a fresh --check (new 'asked' row): latest row wins.
    _wire_ledger(monkeypatch, [("selfmod/x-2026-11-10", "refused"),
                               ("selfmod/x-2026-11-10", "asked")])
    assert api._card_is_pending("draft", _meta(), 0) is True


def test_stray_asked_row_after_a_promotion_does_not_rearm_the_card(monkeypatch):
    # A card re-check writes an 'asked' row seconds AFTER the promotion, for
    # the very sha that shipped (six such branches in an earlier task).
    # Promoted anywhere = shipped: the card is a record, not an ask.
    _wire_ledger(monkeypatch, [("selfmod/x-2026-11-10", "asked"),
                               ("selfmod/x-2026-11-10", "promoted"),
                               ("selfmod/x-2026-11-10", "asked")])
    assert api._card_is_pending("draft", _meta(), 0) is False


def test_unknown_branch_and_missing_branch_stay_pending(monkeypatch):
    _wire_ledger(monkeypatch, [("selfmod/other", "promoted")])
    assert api._card_is_pending("draft", _meta(), 0) is True
    meta = _meta()
    meta.pop("branch")
    assert api._card_is_pending("draft", meta, 0) is True


def test_only_selfmod_cards_consult_the_ledger(monkeypatch):
    # An email draft is pending regardless of any ledger content.
    _wire_ledger(monkeypatch, [("selfmod/x-2026-11-10", "promoted")])
    assert api._card_is_pending(
        "draft", {"type": "email", "body": "hi"}, 0) is True


def test_broken_ledger_fails_open_to_pending(monkeypatch):
    def _boom():
        raise RuntimeError("ledger unreadable")

    monkeypatch.setattr(sm_mod, "_promoter", _boom)
    monkeypatch.setattr(api, "_settled_selfmod_cache", (0.0, frozenset()))
    assert api._card_is_pending("draft", _meta(), 0) is True


def test_cache_short_circuits_the_ledger(monkeypatch):
    _wire_ledger(monkeypatch, [("selfmod/x-2026-11-10", "promoted")])
    assert api._card_is_pending("draft", _meta(), 0) is False

    # Ledger now explodes, but the 30s cache still answers.
    def _boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(sm_mod, "_promoter", _boom)
    assert api._card_is_pending("draft", _meta(), 0) is False
