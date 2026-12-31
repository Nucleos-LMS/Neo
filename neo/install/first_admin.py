#!/usr/bin/env python3
"""Fallback first-admin bootstrap for a fresh Neo instance.

Used by install.sh only when the release has no one-time /setup flow (D's
NEO_SETUP_TOKEN_FILE). Runs with the release's venv, as the service user,
with the instance env loaded. It:

  1. upserts <email> into the users table and gives it role super_admin;
  2. prints a ONE-HOUR sign-in link: /auth/dev-login?token=<signed email>,
     signed with this instance's VULCAN_SESSION_SECRET.

dev-login is dead when VULCAN_ENV=prod (404), so this only works on an
instance that has not been switched to prod yet — which is exactly the
first-boot window. The email must also be on VULCAN_ALLOWED_EMAILS;
install.sh appends it there.

    first_admin.py <email> <public-base>
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))


def main(argv: list[str]) -> int:
    if len(argv) != 2 or "@" not in argv[0]:
        print("usage: first_admin.py <email> <public-base>", file=sys.stderr)
        return 2
    email, base = argv[0].strip().lower(), argv[1].rstrip("/")
    if (os.environ.get("VULCAN_ENV") or "prod") == "prod":
        print("refusing: VULCAN_ENV=prod disables dev-login; set up the admin before "
              "switching the instance to prod", file=sys.stderr)
        return 3
    secret = os.environ.get("VULCAN_SESSION_SECRET")
    if not secret:
        print("VULCAN_SESSION_SECRET is not set in the instance env", file=sys.stderr)
        return 3
    allowed = {e.strip().lower() for e in (os.environ.get("VULCAN_ALLOWED_EMAILS") or "").split(",")}
    if email not in allowed:
        print(f"{email} is not on VULCAN_ALLOWED_EMAILS; dev-login would refuse it", file=sys.stderr)
        return 3
    from neo.core.storage import Store
    from itsdangerous import TimestampSigner

    from neo.core import paths
    db = Path(paths.state_db_path())
    store = Store.system(db, reason="installer: first super admin")
    store.upsert_user(email, email.split("@")[0], "installer")
    store.set_user_role(email, "super_admin")
    token = TimestampSigner(secret, salt="dev-login").sign(email.encode()).decode()
    print(f"{base}/auth/dev-login?token={token}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
