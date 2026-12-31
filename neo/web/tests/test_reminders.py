"""Reminders: timezone anchoring, recurrence, catch-up, and ownership.

The two behaviours worth a test are the two a naive implementation gets
wrong, silently, in production:

  * a repeating reminder must hold its WALL CLOCK across a DST change (a
    plain ``+86400`` drifts an hour twice a year and nobody files a bug, they
    just stop trusting it), and
  * a reminder missed during downtime must produce ONE catch-up delivery and
    then a future slot, never a backlog burst.

Hermetic: a throwaway SQLite Store, no notification stack (``fire_due`` takes
the delivery callable so the engine is testable on its own).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import reminders  # noqa: E402
from neo.core.storage import Store  # noqa: E402

PT = "America/Los_Angeles"
USER = "alex@example.com"


@pytest.fixture()
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


# --- timezone resolution --------------------------------------------------
def test_zone_defaults_to_pacific_not_the_servers_utc(store: Store) -> None:
    """The box runs UTC. Falling back to it would shift every reminder."""
    assert reminders.resolve_tz(store, USER) == reminders.DEFAULT_TZ
    assert reminders.DEFAULT_TZ != "UTC"


def test_user_setting_beats_the_default(store: Store) -> None:
    store.set_user_settings(USER, {"timezone": "Europe/London"},
                            now=int(time.time()))
    assert reminders.resolve_tz(store, USER) == "Europe/London"


def test_explicit_override_beats_the_user_setting(store: Store) -> None:
    store.set_user_settings(USER, {"timezone": "Europe/London"},
                            now=int(time.time()))
    assert reminders.resolve_tz(store, USER, "Asia/Tokyo") == "Asia/Tokyo"


def test_unknown_override_raises_rather_than_silently_falling_back(
    store: Store,
) -> None:
    """Reinterpreting "9am Mars/Olympus" as 9am Pacific is worse than a 400."""
    with pytest.raises(reminders.ReminderError):
        reminders.resolve_tz(store, USER, "Mars/Olympus")


def test_a_typo_never_overwrites_a_good_stored_zone(store: Store) -> None:
    now = int(time.time())
    store.set_user_settings(USER, {"timezone": "Europe/London"}, now=now)
    store.set_user_settings(USER, {"timezone": "Not/AZone"}, now=now)
    assert store.get_user_settings(USER)["timezone"] == "Europe/London"


# --- wall clock <-> epoch -------------------------------------------------
def test_naive_local_time_is_read_in_the_given_zone() -> None:
    pacific = reminders.to_epoch("2026-09-25T11:00:00", PT)
    tokyo = reminders.to_epoch("2026-09-25T11:00:00", "Asia/Tokyo")
    assert pacific != tokyo
    assert reminders.local(pacific, PT).hour == 11
    assert reminders.local(tokyo, "Asia/Tokyo").hour == 11


def test_an_offset_bearing_timestamp_is_refused() -> None:
    """The zone must be stored separately or recurrences can't be recomputed."""
    for bad in ("2026-09-25T11:00:00Z", "2026-09-25T11:00:00-07:00"):
        with pytest.raises(reminders.ReminderError):
            reminders.to_epoch(bad, PT)


def test_label_always_carries_the_zone() -> None:
    text = reminders.label(reminders.to_epoch("2026-09-25T11:00:00", PT), PT)
    assert "11:00 AM" in text and "PDT" in text


# --- recurrence -----------------------------------------------------------
def test_daily_holds_its_wall_clock_across_the_fall_dst_change() -> None:
    """2026-11-01 is the US fall-back. A naive +86400 lands at 10am."""
    before = reminders.to_epoch("2026-10-31T11:00:00", PT)
    after = reminders.next_occurrence(before, "daily", PT)
    assert after - before == 25 * 3600  # the day really is 25 hours long
    assert reminders.local(after, PT).hour == 11


def test_daily_holds_its_wall_clock_across_the_spring_dst_change() -> None:
    before = reminders.to_epoch("2027-03-13T11:00:00", PT)
    after = reminders.next_occurrence(before, "daily", PT)
    assert after - before == 23 * 3600
    assert reminders.local(after, PT).hour == 11


def test_weekdays_skips_the_weekend() -> None:
    friday = reminders.to_epoch("2026-09-25T09:00:00", PT)  # a Friday
    nxt = reminders.next_occurrence(friday, "weekdays", PT)
    assert reminders.local(nxt, PT).strftime("%a") == "Mon"
    assert reminders.local(nxt, PT).hour == 9


def test_monthly_clamps_instead_of_overflowing() -> None:
    """Jan 31 + 1 month is Feb 28, not March 3."""
    jan31 = reminders.to_epoch("2027-01-31T08:00:00", PT)
    feb = reminders.next_occurrence(jan31, "monthly", PT)
    assert reminders.local(feb, PT).strftime("%Y-%m-%d") == "2027-02-28"


def test_yearly_clamps_leap_day() -> None:
    leap = reminders.to_epoch("2028-02-29T08:00:00", PT)
    nxt = reminders.next_occurrence(leap, "yearly", PT)
    assert reminders.local(nxt, PT).strftime("%Y-%m-%d") == "2029-02-28"


def test_interval_rules_are_elapsed_time() -> None:
    start = reminders.to_epoch("2026-09-25T11:00:00", PT)
    assert reminders.next_occurrence(start, "every:90m", PT) - start == 5400
    assert reminders.next_occurrence(start, "every:2h", PT) - start == 7200


def test_a_one_off_has_no_next_occurrence() -> None:
    assert reminders.next_occurrence(int(time.time()), None, PT) is None


def test_rule_vocabulary_is_closed() -> None:
    assert reminders.normalize_rule("Daily") == "daily"
    assert reminders.normalize_rule("once") is None
    assert reminders.normalize_rule(None) is None
    for bad in ("fortnightly", "every:0d", "every:30s", "every:10"):
        with pytest.raises(reminders.ReminderError):
            reminders.normalize_rule(bad)


def test_downtime_produces_one_catch_up_not_a_backlog() -> None:
    """A week offline must not deliver seven pings on return."""
    anchor = reminders.to_epoch("2026-09-01T11:00:00", PT)
    now = reminders.to_epoch("2026-09-08T12:00:00", PT)
    nxt = reminders.advance_after(anchor, "daily", PT, now)
    assert nxt > now
    assert reminders.local(nxt, PT).strftime("%Y-%m-%d %H") == "2026-09-09 11"


# --- scheduling -----------------------------------------------------------
def test_schedule_roundtrips_with_the_users_zone(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    out = reminders.schedule(
        store, user_email=USER, text="Call the bike shop",
        when_local="2026-09-25T11:00:00", task_number=2893, now=now,
    )
    assert out["tz"] == PT
    assert out["repeat_rule"] is None
    assert "11:00 AM PDT" in out["when"]
    rows = reminders.upcoming(store, USER)
    assert [r["text"] for r in rows] == ["Call the bike shop"]
    assert rows[0]["task_number"] == 2893


def test_a_one_off_in_the_past_is_refused(store: Store) -> None:
    now = reminders.to_epoch("2026-09-25T12:00:00", PT)
    with pytest.raises(reminders.ReminderError):
        reminders.schedule(store, user_email=USER, text="too late",
                           when_local="2026-09-25T11:00:00", now=now)


def test_a_repeat_anchored_in_the_past_starts_at_its_next_slot(
    store: Store,
) -> None:
    """"every weekday at 9" set at 10am means tomorrow, not an error."""
    now = reminders.to_epoch("2026-09-25T10:00:00", PT)
    out = reminders.schedule(store, user_email=USER, text="standup",
                             when_local="2026-09-25T09:00:00",
                             repeat="weekdays", now=now)
    assert out["next_at"] > now
    assert reminders.local(out["next_at"], PT).strftime("%a %H") == "Mon 09"


def test_empty_text_is_refused(store: Store) -> None:
    with pytest.raises(reminders.ReminderError):
        reminders.schedule(store, user_email=USER, text="   ",
                           when_local="2099-01-01T09:00:00")


# --- firing ---------------------------------------------------------------
def _fire(store: Store, now: int, outcome=True) -> tuple[int, list]:
    seen: list = []

    def deliver(row):
        seen.append(row)
        return outcome

    return reminders.fire_due(store, deliver, now=now), seen


def test_a_one_off_fires_once_and_retires(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    out = reminders.schedule(store, user_email=USER, text="call",
                             when_local="2026-09-25T11:00:00", now=now)
    at = reminders.to_epoch("2026-09-25T11:00:30", PT)
    fired, seen = _fire(store, at)
    assert (fired, len(seen)) == (1, 1)
    assert store.get_reminder(out["id"])["status"] == "done"
    assert _fire(store, at + 3600)[0] == 0


def test_a_repeat_stays_pending_and_moves_to_the_next_slot(
    store: Store,
) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    out = reminders.schedule(store, user_email=USER, text="standup",
                             when_local="2026-09-25T09:00:00",
                             repeat="daily", now=now)
    at = reminders.to_epoch("2026-09-25T09:00:10", PT)
    assert _fire(store, at)[0] == 1
    row = store.get_reminder(out["id"])
    assert row["status"] == "pending"
    assert reminders.local(row["next_at"], PT).strftime("%Y-%m-%d %H") \
        == "2026-09-26 09"
    assert row["last_fired_at"] == at


def test_a_failed_delivery_stays_pending_for_the_next_sweep(
    store: Store,
) -> None:
    """A reminder nobody received has not happened."""
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    out = reminders.schedule(store, user_email=USER, text="call",
                             when_local="2026-09-25T11:00:00", now=now)
    at = reminders.to_epoch("2026-09-25T11:00:30", PT)
    assert _fire(store, at, outcome=False)[0] == 0
    assert store.get_reminder(out["id"])["status"] == "pending"
    assert _fire(store, at + 90)[0] == 1


def test_a_crashing_delivery_cannot_stop_the_others(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    for n in ("boom", "fine"):
        reminders.schedule(store, user_email=USER, text=n,
                           when_local="2026-09-25T11:00:00", now=now)
    at = reminders.to_epoch("2026-09-25T11:00:30", PT)

    def deliver(row):
        if row["text"] == "boom":
            raise RuntimeError("push service down")
        return True

    assert reminders.fire_due(store, deliver, now=at) == 1
    assert {r["text"] for r in reminders.upcoming(store, USER)} == {"boom"}


def test_nothing_fires_before_its_time(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    reminders.schedule(store, user_email=USER, text="call",
                       when_local="2026-09-25T11:00:00", now=now)
    assert _fire(store, reminders.to_epoch("2026-09-25T10:59:00", PT))[0] == 0


# --- ownership ------------------------------------------------------------
def test_one_person_cannot_cancel_anothers_reminder(store: Store) -> None:
    """Reminder ids are sequential, so ownership is enforced in the UPDATE."""
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    out = reminders.schedule(store, user_email=USER, text="private",
                             when_local="2026-09-25T11:00:00", now=now)
    assert reminders.cancel(store, out["id"], user_email="someone@else.example") \
        is False
    assert store.get_reminder(out["id"])["status"] == "pending"
    assert reminders.cancel(store, out["id"], user_email=USER) is True
    assert store.get_reminder(out["id"])["status"] == "canceled"


def test_listing_is_scoped_to_one_person(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    reminders.schedule(store, user_email=USER, text="mine",
                       when_local="2026-09-25T11:00:00", now=now)
    reminders.schedule(store, user_email="other@example.com", text="theirs",
                       when_local="2026-09-25T11:00:00", now=now)
    assert [r["text"] for r in reminders.upcoming(store, USER)] == ["mine"]


def test_a_cancelled_reminder_never_fires(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    out = reminders.schedule(store, user_email=USER, text="call",
                             when_local="2026-09-25T11:00:00", now=now)
    reminders.cancel(store, out["id"], user_email=USER)
    assert _fire(store, reminders.to_epoch("2026-09-25T11:00:30", PT))[0] == 0


# --- editing in place (the Scheduled tab's flick-to-edit) ------------------
def test_update_moves_the_wall_clock(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    out = reminders.schedule(store, user_email=USER, text="sweep",
                             when_local="2026-10-27T09:00:00",
                             repeat="monthly", now=now)
    fresh = reminders.update(store, out["id"], user_email=USER,
                             when_local="2026-10-25T07:30:00", now=now)
    assert fresh is not None
    assert "7:30 AM" in fresh["when"]
    assert fresh["repeat_rule"] == "monthly"
    assert fresh["schedule"] == "Monthly on the 25th at 7:30 AM"


def test_update_can_change_the_rule_alone(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    out = reminders.schedule(store, user_email=USER, text="sweep",
                             when_local="2026-10-27T09:00:00",
                             repeat="monthly", now=now)
    fresh = reminders.update(store, out["id"], user_email=USER,
                             repeat="weekly", now=now)
    assert fresh["repeat_rule"] == "weekly"
    assert fresh["next_at"] == out["next_at"]  # time untouched
    # And present-and-None means "make it a one-off", not "leave alone".
    fresh = reminders.update(store, out["id"], user_email=USER,
                             repeat=None, now=now)
    assert fresh["repeat_rule"] is None
    assert fresh["schedule"].startswith("Once")


def test_update_refuses_a_one_off_pointed_at_the_past(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    out = reminders.schedule(store, user_email=USER, text="call",
                             when_local="2026-09-25T11:00:00", now=now)
    with pytest.raises(reminders.ReminderError):
        reminders.update(store, out["id"], user_email=USER,
                         when_local="2026-09-20T11:00:00", now=now)


def test_update_is_owner_scoped(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    out = reminders.schedule(store, user_email=USER, text="private",
                             when_local="2026-09-25T11:00:00", now=now)
    assert reminders.update(store, out["id"],
                            user_email="someone@else.example",
                            text="hijacked", now=now) is None
    assert store.get_reminder(out["id"])["text"] == "private"


def test_paused_rows_do_not_fire_but_stay_listed(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    out = reminders.schedule(store, user_email=USER, text="sweep",
                             when_local="2026-09-25T09:00:00",
                             repeat="daily", now=now)
    reminders.update(store, out["id"], user_email=USER, paused=True, now=now)
    at = reminders.to_epoch("2026-09-25T09:00:30", PT)
    assert _fire(store, at)[0] == 0
    rows = reminders.upcoming(store, USER)
    assert [r["status"] for r in rows] == ["paused"]
    # Resume: the stale slot advances to the next FUTURE occurrence.
    fresh = reminders.update(store, out["id"], user_email=USER,
                             paused=False, now=at)
    assert fresh["status"] == "pending"
    assert fresh["next_at"] > at


def test_upcoming_rows_carry_a_schedule_description(store: Store) -> None:
    now = reminders.to_epoch("2026-09-24T22:00:00", PT)
    reminders.schedule(store, user_email=USER, text="standup",
                       when_local="2026-09-25T09:00:00",
                       repeat="weekdays", now=now)
    rows = reminders.upcoming(store, USER)
    assert rows[0]["schedule"] == "Weekdays at 9:00 AM"


def test_describe_covers_every_rule_shape() -> None:
    at = reminders.to_epoch("2026-10-27T09:00:00", PT)  # a Tuesday
    assert reminders.describe("daily", at, PT) == "Daily at 9:00 AM"
    assert reminders.describe("weekly", at, PT) == "Weekly on Tuesdays at 9:00 AM"
    assert reminders.describe("monthly", at, PT) == "Monthly on the 27th at 9:00 AM"
    assert reminders.describe("yearly", at, PT) == "Yearly on Oct 27 at 9:00 AM"
    assert reminders.describe("every:2w", at, PT) == "Every 2 weeks"
    assert reminders.describe("every:1d", at, PT) == "Every day"
    assert reminders.describe(None, at, PT).startswith("Once")
