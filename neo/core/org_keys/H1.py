"""Org settings owned by the core/channels layer (H1).

Shape: {key: (type, default, description, admin_only)} -- see org_config.
"""
KEYS = {
    "assistant_name": (str, "Neo", "The assistant's persona name: how it "
                       "introduces itself in prompts, replies and email "
                       "sign-offs. The product is Neo either way.", False),
    "paths_creds_dir": (str, "", "Directory holding this instance's credential "
                        "files (vault key, OAuth token files, enable flags). "
                        "Env NEO_CREDS_DIR wins over it; unset falls back "
                        "to $NEO_DATA/credentials.", True),
    "domain_internal_extra": (str, "", "Comma-separated mail domains that count "
                              "as the org's own staff IN ADDITION to "
                              "allowed_email_domains (e.g. a parent company's "
                              "domain). Sign-in is still governed by "
                              "allowed_email_domains.", True),
    "paths_protected_extra": (str, "", "Comma-separated extra directories a "
                              "guarded (non-super-admin) turn may neither write "
                              "nor read, beyond the credentials directory (e.g. "
                              "the directory that holds it).", True),
    "voice_allowed_callers": (str, "", "Comma-separated E.164 numbers allowed "
                              "to reach the voice agent. Env "
                              "VOICE_ALLOWED_CALLERS wins. Empty = nobody.", True),
    "voice_from_number": (str, "", "E.164 number outbound calls and SMS are "
                          "placed from. Env TWILIO_PHONE_NUMBER wins.", True),
    "owner_phone_number": (str, "", "E.164 number of the primary user, for "
                           "voice call-backs and approval texts. Env "
                           "NEO_OWNER_PHONE wins.", True),
    "voice_sidetalk_names": (str, "", "Comma-separated first names of people "
                             "the primary user often talks to in the room; a "
                             "call utterance that opens '<name>,' is side-talk, "
                             "not addressed to the assistant.", True),
}
