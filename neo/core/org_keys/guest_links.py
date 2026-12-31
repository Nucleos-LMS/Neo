"""Org setting for task guest links (cross-instance sharing step 1).

With ``guest_links_enabled`` on, a task-share invite email carries a signed
link that opens that ONE task, read-only, in a guest session on this
instance: no account, no password. Every guest open on a new device first
verifies a one-time code mailed to the invited address.

DEFAULT OFF. With it off the share flow, the invite email and every route
behave exactly as they did before the feature existed; the guest endpoints
answer 404. See ``neo/core/guest_links.py``.
"""

KEYS = {
    "guest_links_enabled": (
        bool, False,
        "Task-share invites include a signed guest link: the invitee opens "
        "that one task read-only, after confirming a one-time code sent to "
        "the invited address. No account is created. Off = shares work as "
        "before (the invitee signs in).",
        True,
    ),
}
