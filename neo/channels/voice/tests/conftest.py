"""Pin the spoken name the voice fixtures address.

Now the bot's spoken name comes from the org's ``assistant_name``
setting (else the product name "Neo"); ``ECHO_NAME`` stays a per-box
override. The fixtures in this suite address the assistant as "Neo, ...", so
the suite pins that override (the neutral product name), the same way the
neo/tests/ and neo/web/tests/ conftests pin their example org. Tests are excluded from releases.
"""
import os

os.environ.setdefault("ECHO_NAME", "Neo")
# Seat tokens are checked live with Anthropic on save; never from a test.
os.environ["NEO_SEAT_VALIDATE"] = "off"
