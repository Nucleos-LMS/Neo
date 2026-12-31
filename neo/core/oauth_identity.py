#!/usr/bin/env python3
"""One-time OAuth flow to authorize the assistant's own Gmail mailbox
(full ``https://mail.google.com/`` scope).

Run it AFTER the mailbox account exists in the org's Google Workspace. It
opens the installed-app OAuth flow and writes the token file next to the
OAuth client so the email tooling can find it once copied into the
instance's credentials directory (``neo.core.paths.creds_dir()``).

Usage (on a machine with browser access):

    pip install google-auth-oauthlib google-api-python-client
    python oauth_identity.py /path/to/oauth_client.json \\
        --account assistant@example.com [--out oauth_tokens_gmail_aibot.json]

Sign in as the --account address -- NOT as a human's own mailbox. Env
GMAIL_AIBOT_TOKENS overrides --out. Falls back to the console flow when no
browser is available.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

try:
    from neo.core.oauth_personal_calendar import mint
except ImportError:  # run as a loose script next to its sibling
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from neo.core.oauth_personal_calendar import mint  # type: ignore

SCOPES = ["https://mail.google.com/"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("client", help="path to the OAuth client JSON")
    ap.add_argument("--account", default="", help="the assistant mailbox to sign in as")
    ap.add_argument("--out", default="oauth_tokens_gmail_aibot.json")
    a = ap.parse_args(argv)
    client_path = Path(a.client)
    if not client_path.exists():
        print(f"client file not found: {client_path}", file=sys.stderr)
        return 1
    out = os.environ.get("GMAIL_AIBOT_TOKENS") or a.out
    mint(client_path, Path(out) if os.sep in out else client_path.parent / out,
         a.account, SCOPES, consent=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
