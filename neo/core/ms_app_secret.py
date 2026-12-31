"""The ONE place the Microsoft app's client secret is resolved.

Why: an expired client secret breaks Microsoft sign-in and every Graph
refresh, and rotating it by hand would mean editing several files from a
terminal and restarting services. Nobody should need a terminal for that.

Now a rotation is a SECRET_CARD the admin pastes the new value into:

    target {"kind": "creds_file", "file": "microsoft_app_secret.json"}
    fields [{"key": "client_secret", "secret": true}]

The card writer (neo/core/secret_write.py) lands it 0640 in the creds dir and
records it as card-managed, so the NEXT rotation can overwrite it the same
way. Every reader calls ``client_secret()`` at USE time, so the new value is
live on the next sign-in / token refresh — no .env edit, no restart.

UPDATE (same day, Avery: "if that app password doesn't use the vault then time
to make it"): the vault entry ``app_secrets.get("microsoft_app")`` comes first;
the card target is {"kind":"vault","system_secret":"microsoft_app"}. The file
and env below are legacy fallbacks only.

Precedence after the vault: the rotated file wins (it only exists because an admin rotated),
then MICROSOFT_CLIENT_SECRET env, then m365_oauth_client.json's field.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

ROTATED_FILE = "microsoft_app_secret.json"


def _creds_dir() -> Path:
    from neo.core.paths import creds_dir
    return creds_dir()


def _field(path: Path, key: str = "client_secret") -> str:
    try:
        with open(path) as fh:
            return str((json.load(fh) or {}).get(key) or "").strip()
    except (OSError, ValueError, AttributeError):
        return ""


def rotated_secret() -> str:
    """The admin-rotated secret from the card-written file, or ''."""
    return _field(_creds_dir() / ROTATED_FILE)


def client_secret() -> str:
    """Current Microsoft app client secret ('' when none is configured)."""
    from neo.core import app_secrets
    v = app_secrets.get("microsoft_app")       # the vault is the home now
    if v:
        return v
    v = rotated_secret()
    if v:
        return v
    v = (os.environ.get("MICROSOFT_CLIENT_SECRET") or "").strip()
    if v:
        return v
    m365 = os.environ.get("M365_OAUTH_CLIENT_PATH") or str(
        _creds_dir() / "m365_oauth_client.json")
    return _field(Path(m365))
