"""Org settings for scheduled Neo releases.

A publisher instance can cut releases on a calendar instead of by hand: at
each scheduled slot it builds a beta from the commit this Neo is running (only
when beta does not already carry it), and once that beta has sat on the beta
channel for the soak period it publishes the same version to stable. Every
publisher gate (``publisher_enabled``, the vault signing key, the leak gate)
still runs on each job. See neo/release/auto_release.py.

``auto_release_by`` is written by the Releases page, never typed: the super
admin who turned the schedule on. Jobs run in their name and the schedule
pauses itself if that person stops being a super admin.
"""

KEYS = {
    "auto_release_cadence": (
        ("off", "daily", "weekly", "monthly", "quarterly"), "off",
        "Cut a Neo release on this schedule: a beta from the running commit, "
        "then stable after the soak period. Daily at the release hour; weekly "
        "on Mondays; monthly on the 1st; quarterly on Jan/Apr/Jul/Oct 1st.",
        True,
    ),
    "auto_release_hour": (
        tuple(str(h) for h in range(24)), "10",
        "Local hour (in auto_release_tz) a scheduled release starts.",
        True,
    ),
    "auto_release_tz": (
        str, "America/Los_Angeles",
        "Time zone the release schedule is read in.",
        True,
    ),
    "auto_release_soak_hours": (
        ("0", "4", "24", "72", "beta_only"), "24",
        "Hours a scheduled beta stays on beta before it is published to "
        "stable. beta_only never publishes to stable automatically.",
        True,
    ),
    "auto_release_by": (
        str, "",
        "Super admin the scheduled release jobs run as (set by the Releases "
        "page when the schedule is turned on).",
        True,
    ),
}
