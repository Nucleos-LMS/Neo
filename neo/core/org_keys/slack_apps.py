"""Which Slack app sends UNBOUND outbound.

During the @echobot -> @neo overlap, a conversation is answered by the bot it
was addressed to (neo/channels/slack/apps.py bindings). Everything else --
notifications, reminders, approval DMs, the usage report -- has no inbound to
follow, and goes out as this app. Read per call: flipping it needs no deploy
and no restart. ``neo`` only takes effect while the Neo app's bot token is in
the vault; without it everything stays on echo.
"""

KEYS = {
    "slack_outbound_app": (
        ("echo", "neo"), "echo",
        "Which Slack channel sends messages that are not replies to a conversation "
        "(notifications, reminders, approval requests). Replies always come "
        "from the bot the person wrote to. 'neo' needs the Neo Slack app's "
        "token in the vault, otherwise echo is used.",
        True,
    ),
    "slack_workspace": (
        str, "",
        "The Slack workspace Neo is set up in, as id|name. Written when an "
        "admin saves checked Slack keys; a key of another workspace is then "
        "refused until the admin confirms the move.",
        True,
    ),
}
