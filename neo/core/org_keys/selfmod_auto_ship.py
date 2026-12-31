"""Org settings for auto-shipping a super admin's own selfmod promotions.

The instance switch comes first: while ``selfmod_auto_ship_enabled`` is off,
no one's personal "Auto-ship my promotions" toggle is offered or honoured.
With it on, a super admin who turned their toggle on has the open selfmod
cards in threads they OWN approved in one batch, the same "approve selected"
a tap runs, when EITHER enough cards are waiting OR the oldest has waited long
enough, whichever comes first.

Defaults come from typical card arrival rates: on a busy instance about five
cards arrive in an hour, so 5 / 60 min
fire at roughly the same moment and cap busy-hour restarts near one an hour.
"""

KEYS = {
    "selfmod_auto_ship_enabled": (
        bool, False,
        "Allow super admins to auto-approve the selfmod promotions in threads "
        "they own (each still turns it on for themselves in Settings). Every "
        "promotion gate still runs.",
        True,
    ),
    "selfmod_auto_ship_batch": (
        ("1", "3", "5", "10"), "5",
        "Auto-ship as soon as this many of a person's cards are waiting.",
        True,
    ),
    "selfmod_auto_ship_wait_mins": (
        ("15", "30", "60", "120", "240"), "60",
        "...or once the oldest waiting card has waited this many minutes, "
        "whichever comes first.",
        True,
    ),
    "selfmod_auto_ship_max_load": (
        ("0.5", "0.7", "0.85", "1.0", "off"), "0.85",
        "Hold auto-ship while the 1-minute load average per CPU is above this "
        "(a promotion restarts every service). A queue at twice the batch size "
        "or three times the wait ships anyway.",
        True,
    ),
}
