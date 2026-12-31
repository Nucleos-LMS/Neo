#!/usr/bin/env python3
"""Root-run GitHub App installation-token refresher.

Neo runs as the service user (``NEO_USER``, default ``neo``) and (by design)
cannot read the GitHub App private key under the root-only secrets directory
(root:root 0600). So the service user can never *mint* an installation token
itself. This job runs as ROOT on a timer, mints a fresh 1-hour token via the
broker, and writes the service-user-readable cache
(github_installation_token.json, 0640 + a read ACL for the service user). As
long as it runs more often than the token's 1h lifetime, Neo's get_token()
always finds a fresh cached token and never needs the key.

Wired by the github-token timer (unit("github-token"), every 30 min):
root holds the secret, the service user gets the
short-lived derived credential.
"""
import sys
from pathlib import Path

if str(Path(__file__).resolve().parents[1]) not in sys.path:  # neo.* lives at the repo root
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from neo.domain.github_app import GithubDisabled, get_token  # noqa: E402


def main() -> int:
    try:
        tok = get_token(force=True)
    except GithubDisabled as e:
        # Flag off / not connected — not an error, just nothing to do.
        print(f"github disabled, skipping: {e}")
        return 0
    except Exception as e:  # noqa: BLE001 - surface mint failures in the journal
        print(f"github token refresh FAILED: {e}", file=sys.stderr)
        return 1
    print(f"github token refreshed (len={len(tok)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
