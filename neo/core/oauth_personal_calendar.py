#!/usr/bin/env python3
"""Re-authorize a connected personal Google account WITH Calendar write scope.

A personal-identity token that carries gmail.readonly + gmail.compose +
drive.readonly but no calendar scope cannot create events. This re-runs
Google consent asking for those scopes PLUS calendar.readonly +
calendar.events.

Run this on a machine WITH a browser (a laptop), not a headless server:

    pip install google-auth-oauthlib google-api-python-client
    python oauth_personal_calendar.py /path/to/oauth_client.json \\
        --account person@example.com --out oauth_tokens_gmail_<name>.json

*** Sign in as the --account address when the browser opens. ***
*** Approve the Calendar permission on the consent screen. ***

Then copy the resulting file into the instance's credentials directory
(Settings shows it; ``neo.core.paths.creds_dir()``), overwriting the old
token file that identity's row names. Env PERSONAL_TOKENS overrides --out.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# the personal identity's existing scopes + calendar read (to list/resolve a
# named calendar) + calendar write (create/edit events)
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/calendar.events",
]


def mint(client_path: Path, out_path: Path, account: str, scopes: list[str],
         *, consent: bool = True) -> Path:
    """Run the installed-app consent flow and write the token file (0600)."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(client_path), scopes)
    print(f"\n*** Sign in as {account or 'the intended account'} when the "
          "browser opens. ***\n*** Approve every permission requested. ***\n")
    kw = {"prompt": "consent"} if consent else {}
    try:
        creds = flow.run_local_server(port=0, open_browser=True, **kw)
    except Exception:  # noqa: BLE001
        print("local server flow failed — falling back to console")
        creds = flow.run_console()
    payload = {
        "access_token": creds.token,
        "refresh_token": creds.refresh_token,
        "scope": " ".join(creds.scopes or []),
        "token_type": "Bearer",
        "expiry": creds.expiry.isoformat() if creds.expiry else None,
    }
    out_path.write_text(json.dumps(payload, indent=2))
    out_path.chmod(0o600)
    print(f"\nwrote {out_path}")
    print("Now copy this file into the instance's credentials directory, "
          "overwriting the old token file for this identity.")
    return out_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("client", help="path to the OAuth client JSON")
    ap.add_argument("--account", default="", help="address to sign in as")
    ap.add_argument("--out", default="", help="token file to write")
    a = ap.parse_args(argv)
    client_path = Path(a.client)
    if not client_path.exists():
        print(f"client file not found: {client_path}", file=sys.stderr)
        return 1
    out = os.environ.get("PERSONAL_TOKENS") or a.out
    if not out:
        print("--out is required (the token file name this identity's row "
              "names)", file=sys.stderr)
        return 2
    mint(client_path, Path(out) if os.sep in out else client_path.parent / out,
         a.account, SCOPES)
    return 0


if __name__ == "__main__":
    sys.exit(main())
