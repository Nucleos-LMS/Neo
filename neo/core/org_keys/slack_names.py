"""Org settings for who the assistant answers to by NAME in shared Slack
channels.

The wake name itself is ``assistant_name`` (org_keys/H1). These keys add the
names an org used for it BEFORE (back-compat after a rename) and the roster of
human teammates whose leading vocative ("Alex, can you...") marks a message as
side-talk. Both are org data, never product code.
"""

KEYS = {
    "assistant_name_aliases": (
        str, "echo, echobot, echo bot",
        "Comma-separated OTHER names the assistant answers to in shared Slack "
        "threads, besides assistant_name and the product name (e.g. its name "
        "before a rename). A space inside a name also matches no space "
        "(\"echo bot\" = \"echobot\").",
        True,
    ),
    "slack_side_talk_names": (
        str, "",
        "Comma-separated first names (or \"first last\") of the org's people. "
        "A shared-channel message that OPENS by addressing one of them "
        "(\"Alex, can you...\") is side-talk the assistant stays out of. "
        "Empty = name-based side-talk detection is off.",
        True,
    ),
}
