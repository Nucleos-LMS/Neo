"""Hourly triage moved off Slack and onto the `hourly_triage` dashboard card.

Alex: "I want to move echo triage off of slack and onto an echo
app with a dashboard card."

Two things are load-bearing and both are tested here:

  * the Slack sink is gated in ONE place (_post_slack), so "off" means every
    caller — the sweep, the all-clear, the Read.AI follow-ups, the error line —
    and not just the ones somebody remembered to audit;
  * the card keeps a rolling HISTORY, because what Slack actually gave Alex
    was scrollback. A card that only ever shows the newest fire is a
    regression dressed as a migration.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

# Imported from THIS tree's neo package, never the deployed one: the
# promotion gate runs this suite in a detached worktree (CLAUDE.md, "Tests
# import the tree they live in").
from neo.domain import triage  # noqa: E402


# --------------------------------------------------------------------------
# The Slack gate
# --------------------------------------------------------------------------

def test_slack_post_is_off_by_default(monkeypatch):
    """No TRIAGE_SLACK_POST in the env at all → nothing reaches Slack."""
    monkeypatch.delenv("TRIAGE_SLACK_POST", raising=False)
    with patch("neo.domain.triage.urllib.request.urlopen") as urlopen_mock:
        assert triage._post_slack("hourly sweep text") is None
    assert urlopen_mock.call_count == 0, (
        "triage posted to Slack with TRIAGE_SLACK_POST unset — the migration "
        "off Slack is what this whole change is for."
    )


@pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
def test_slack_post_stays_off_for_falsey_values(monkeypatch, value):
    monkeypatch.setenv("TRIAGE_SLACK_POST", value)
    with patch("neo.domain.triage.urllib.request.urlopen") as urlopen_mock:
        triage._post_slack("hourly sweep text")
    assert urlopen_mock.call_count == 0


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_slack_post_can_be_put_back(monkeypatch, value):
    """The posting path is FLAGGED, not deleted: one env var restores it."""
    monkeypatch.setenv("TRIAGE_SLACK_POST", value)
    monkeypatch.setattr(triage, "_bot_token", lambda: "xoxb-not-a-real-token")
    with patch("neo.domain.triage.urllib.request.urlopen") as urlopen_mock:
        urlopen_mock.return_value.__enter__.return_value.read.return_value = (
            json.dumps({"ok": True, "ts": "1.2"}).encode()
        )
        assert triage._post_slack("hourly sweep text") == "1.2"
    assert urlopen_mock.call_count == 1


def test_gate_is_read_at_call_time_not_import_time(monkeypatch):
    """The web process imports this module; a flag frozen at import would be
    frozen at whatever THAT process booted with."""
    monkeypatch.setenv("TRIAGE_SLACK_POST", "1")
    assert triage._slack_enabled() is True
    monkeypatch.setenv("TRIAGE_SLACK_POST", "0")
    assert triage._slack_enabled() is False


def test_empty_text_still_short_circuits(monkeypatch):
    monkeypatch.setenv("TRIAGE_SLACK_POST", "1")
    with patch("neo.domain.triage.urllib.request.urlopen") as urlopen_mock:
        assert triage._post_slack("   ") is None
    assert urlopen_mock.call_count == 0


# --------------------------------------------------------------------------
# The card: history
# --------------------------------------------------------------------------

class _FakeAppUI:
    """Stands in for the app_ui data store. Mirrors the real one's contract:
    keyed by (slug, key, scope, viewer), values are strings."""

    def __init__(self):
        self.store: dict[tuple, str] = {}
        self.puts: list[str] = []

    def data_get(self, slug, key, *, scope="user", viewer):
        return self.store.get((slug, key, scope, viewer))

    def data_put(self, slug, key, value, *, scope="user", viewer):
        self.store[(slug, key, scope, viewer)] = value
        self.puts.append(key)
        return {"key": key}


@pytest.fixture
def fake_card(monkeypatch):
    """Registers the app record and swaps the data store for a fake."""
    from neo.domain import app_ui, org_apps
    ui = _FakeAppUI()
    monkeypatch.setattr(app_ui, "data_get", ui.data_get)
    monkeypatch.setattr(app_ui, "data_put", ui.data_put)
    monkeypatch.setattr(org_apps, "get_spec", lambda slug: {"slug": slug})
    return ui


VIEWER = "alex@example.com"


def test_sweep_writes_latest_and_history(fake_card):
    ok = triage._publish_dashboard_sweep(
        "3 actionable, 7 FYI.",
        [{"priority": "high", "title": "Acme renewal", "summary": "",
          "source_kind": "email", "source_ref": ""}],
        owner_email=VIEWER,
    )
    assert ok is True
    latest = json.loads(fake_card.store[("hourly_triage", "latest", "user", VIEWER)])
    assert latest["summary"] == "3 actionable, 7 FYI."
    assert latest["counts"]["high"] == 1
    hist = json.loads(fake_card.store[("hourly_triage", "history", "user", VIEWER)])
    assert len(hist) == 1 and hist[0]["summary"] == "3 actionable, 7 FYI."


def test_history_is_newest_first_and_capped(fake_card):
    for i in range(triage._DASH_HISTORY_MAX + 5):
        triage._publish_dashboard_sweep(f"sweep {i}", [], owner_email=VIEWER)
    hist = json.loads(fake_card.store[("hourly_triage", "history", "user", VIEWER)])
    assert len(hist) == triage._DASH_HISTORY_MAX, "history grew past its cap"
    assert hist[0]["summary"] == f"sweep {triage._DASH_HISTORY_MAX + 4}", (
        "newest sweep is not first — the card would read bottom-up"
    )


def test_history_trims_by_bytes_keeping_the_newest(fake_card):
    """Entries are model prose, so a count cap is not a byte bound. The value
    store refuses an oversized write, and the write it would refuse is the one
    carrying the newest sweep."""
    # A realistic FULL fire: prose clamped at _DASH_MAX_SUMMARY plus the item
    # cap, each item carrying a real summary. 24 of these blow past 256 KB,
    # which is why the byte trim exists at all and not just the count cap.
    big = "x" * 20000
    items = [{"priority": "low", "title": f"item {n}", "summary": "y" * 400,
              "source_kind": "email", "source_ref": "z" * 200}
             for n in range(triage._DASH_MAX_ITEMS)]
    # The index goes FIRST: prose is clamped to _DASH_MAX_SUMMARY, so a marker
    # at the tail is the part that gets cut.
    for i in range(triage._DASH_HISTORY_MAX):
        triage._publish_dashboard_sweep(f"sweep-{i:03d} {big}", items,
                                        owner_email=VIEWER)
    raw = fake_card.store[("hourly_triage", "history", "user", VIEWER)]
    assert len(raw.encode()) <= triage._DASH_HISTORY_MAX_BYTES
    hist = json.loads(raw)
    assert len(hist) < triage._DASH_HISTORY_MAX, "byte trim never kicked in"
    assert hist[0]["summary"].startswith(
        f"sweep-{triage._DASH_HISTORY_MAX - 1:03d}"), "byte trim dropped the NEWEST"


def test_readai_followups_do_not_stomp_the_headline(fake_card):
    """A meeting follow-up arrives on the same timer as the sweep. If it
    overwrote `latest`, the hour's inbox summary would vanish off the card."""
    triage._publish_dashboard_sweep("inbox sweep", [], owner_email=VIEWER)
    triage._publish_dashboard_sweep(
        "follow up with Acme", [], owner_email=VIEWER, kind="readai")
    latest = json.loads(fake_card.store[("hourly_triage", "latest", "user", VIEWER)])
    assert latest["summary"] == "inbox sweep"
    hist = json.loads(fake_card.store[("hourly_triage", "history", "user", VIEWER)])
    assert [h["kind"] for h in hist] == ["readai", "sweep"]


def test_unregistered_record_writes_nothing(monkeypatch):
    """No record → silent no-op. A deployment that never asked for this card
    must not have rows written for it."""
    from neo.domain import app_ui, org_apps
    ui = _FakeAppUI()
    monkeypatch.setattr(app_ui, "data_get", ui.data_get)
    monkeypatch.setattr(app_ui, "data_put", ui.data_put)
    monkeypatch.setattr(org_apps, "get_spec", lambda slug: None)
    assert triage._publish_dashboard_sweep("x", [], owner_email=VIEWER) is False
    assert ui.store == {}


def test_corrupt_history_starts_over_rather_than_raising(fake_card):
    fake_card.store[("hourly_triage", "history", "user", VIEWER)] = "{not json"
    assert triage._publish_dashboard_sweep("fresh", [], owner_email=VIEWER) is True
    hist = json.loads(fake_card.store[("hourly_triage", "history", "user", VIEWER)])
    assert len(hist) == 1 and hist[0]["summary"] == "fresh"


def test_history_failure_never_costs_the_latest_snapshot(fake_card, monkeypatch):
    """The sweep is the product; the timeline is a convenience."""
    def boom(*a, **k):
        raise RuntimeError("history unavailable")
    monkeypatch.setattr(triage, "_append_dashboard_history", boom)
    assert triage._publish_dashboard_sweep("still here", [], owner_email=VIEWER) is True
    latest = json.loads(fake_card.store[("hourly_triage", "latest", "user", VIEWER)])
    assert latest["summary"] == "still here"


def test_sweep_is_scoped_to_the_person_whose_inbox_it_describes(fake_card):
    """Per-user triage: one member's mail must never land in another's card."""
    triage._publish_dashboard_sweep("drew's inbox", [],
                                    owner_email="drew@example.com")
    assert ("hourly_triage", "latest", "user", "drew@example.com") in fake_card.store
    assert ("hourly_triage", "latest", "user", VIEWER) not in fake_card.store


# --------------------------------------------------------------------------
# The sweep text: artifact, not transcript
# --------------------------------------------------------------------------
#
# `final_text` is every assistant text block joined. Published raw, it put the
# model's own narration at the top of the sweep and left the machine trailer
# on the bottom, and both were carried into the card's history. These pin the artifact/transcript distinction so the card does not
# just become a nicer surface for the same mess.

_NARRATION = (
    "I'll pull Alex's unread inbox messages from the last 75 minutes via "
    "MS Graph.\n\nNow let me check for any stale follow-ups outside the "
    "75-minute window."
)
_SWEEP = (
    ":robot_face: *Hourly inbox triage — Oct 28 1:11pm PT* — 2 actionable, "
    "6 FYI, 11 noise.\n\n*Actionable (2):*\n1. *Neo / selfmod approval* — "
    "three commits are blocked on your sign-off."
)
_TRAILER = "\n\n[TOOLS: outlook, readai]\n[SUMMARY: Hourly triage]\n[TITLE: Hourly Email Triage]"


class _Result:
    def __init__(self, final_text, final_block=""):
        self.final_text = final_text
        self.final_block = final_block


def test_sweep_drops_the_narration_and_keeps_the_summary():
    prose, full = triage._sweep_text(
        _Result(final_text=_NARRATION + "\n\n" + _SWEEP + _TRAILER,
                final_block=_SWEEP + _TRAILER))
    assert prose.startswith(":robot_face:"), (
        "the sweep still opens with the model's narration "
        "instead of the summary"
    )
    assert "I'll pull Alex's unread inbox" not in prose
    assert "2 actionable, 6 FYI, 11 noise" in prose
    # The whole turn is still handed back so the machine block can be mined
    # from it even when the summary alone was published.
    assert "I'll pull Alex's unread inbox" in full


@pytest.mark.parametrize("tag", ["[TOOLS: outlook, readai]",
                                 "[SUMMARY: Hourly triage]",
                                 "[TITLE: Hourly Email Triage]"])
def test_machine_trailer_never_reaches_the_card(tag):
    prose, _ = triage._sweep_text(
        _Result(final_text=_SWEEP + _TRAILER, final_block=_SWEEP + _TRAILER))
    assert tag not in prose, f"{tag} leaked into the published sweep"


def test_strip_turn_meta_handles_a_bare_trailer():
    assert triage._strip_turn_meta("body text" + _TRAILER) == "body text"


def test_tiny_last_block_falls_back_to_the_whole_turn():
    """A turn that ended on a stray 'Done.' must not publish an empty card.
    A sweep with narration in front is readable; a vanished one is not."""
    prose, _ = triage._sweep_text(
        _Result(final_text=_SWEEP + "\n\nDone.", final_block="Done."))
    assert "2 actionable" in prose


def test_missing_final_block_falls_back_to_final_text():
    """Older runner results / the CLI path may not carry final_block."""
    prose, full = triage._sweep_text(_Result(final_text=_SWEEP, final_block=""))
    assert "2 actionable" in prose and prose == full


def test_items_are_recovered_when_a_turn_splits_them():
    """The machine block is specified to ride with the summary. If a run ever
    splits them, the Home tile must not silently lose every action item."""
    block = ('[TRIAGE_ITEMS]\n{"priority":"high","title":"Acme renewal",'
             '"summary":"needs sign-off","source_kind":"email",'
             '"source_ref":"https://example.invalid"}\n[/TRIAGE_ITEMS]')
    _, items = triage._extract_triage_items(_SWEEP + "\n\n" + block)
    assert len(items) == 1 and items[0]["title"] == "Acme renewal"
    # ...and the summary published alongside it carries no machine block.
    clean, _ = triage._extract_triage_items(_SWEEP + "\n\n" + block)
    assert "[TRIAGE_ITEMS]" not in clean
