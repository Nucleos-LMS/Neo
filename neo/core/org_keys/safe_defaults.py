"""Settings that start SAFE on a new install and change nothing on an old one.

Each default is None = "decided by the kind of install": a fresh install gets
the safe answer, an install that was running before org_kv existed keeps what
it did (``org_config.legacy_fallback``). A super admin's own choice always
wins. The effective answers are read through ``org_config.caller_id_required``
and ``update_record_days`` -- never with a bare get().
"""

UPDATE_RECORD_DAYS = ("0", "30", "90", "180", "365")

KEYS = {
    "caller_id_required": (
        bool, None,
        "A phone caller counts as a member only when the phone company "
        "confirms the number (STIR/SHAKEN, full 'A' level). Anyone else hears "
        "a refusal. VOICE_STIR_REQUIRED=true turns it on whatever this says. "
        "Unset = on for a new install, off on one from before this setting.",
        True,
    ),
    "update_record_days": (
        UPDATE_RECORD_DAYS, None,
        "For an instance that publishes releases: the days until a signed "
        "update record expires, so an old one cannot be served for ever. "
        "Publish again within that time. '0' = never. NEO_POINTER_TTL_DAYS "
        "wins when set. Unset = 90 on a new install, 0 on one from before "
        "this setting.",
        True,
    ),
}
