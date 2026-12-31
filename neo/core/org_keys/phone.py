"""Org settings for phone-number verification (PSTN auth, slice 3)."""

KEYS = {
    # None = follow configuration: env PHONE_VERIFY_CHANNEL, else "call".
    # "call" is the default because US carriers drop texts from numbers that
    # are not registered for A2P 10DLC (Twilio error 30034) while Twilio still
    # answers 201 — a "sent" code that never arrives. A voice call needs no
    # registration.
    "phone_verify_channel": (
        ("call", "sms"), None,
        "How phone-number verification codes are delivered: 'call' (a voice "
        "call reads the 6 digits) or 'sms' (a text; needs A2P 10DLC "
        "registration for US mobiles). Unset = PHONE_VERIFY_CHANNEL env, "
        "else 'call'.",
        True,
    ),
}
