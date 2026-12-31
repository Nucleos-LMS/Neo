"""Trusted write path for Neo's inline SECRET_CARD.

A SECRET_CARD lets the super admin type a credential (an OAuth client id/secret, an API
key, a login) STRAIGHT into the Neo web app. The value is POSTed to the
backend and written to its target HERE — it never passes through the language
model's context. The model only ever emits the card DESCRIPTOR (labels +
target); it never sees, receives, or logs what the super admin typed. This module is the
only code that touches the plaintext, and it runs server-side, outside the
model.

Why this is safe (and why it does NOT violate the "model never writes creds"
rule): the model authors the CARD, not the value. When the super admin submits the card
in his authenticated browser, THIS server code — not the model — writes the
file. Same trust boundary the existing ``/vault`` UI and the Slack/Notion
OAuth callbacks already rely on.

Security invariants (do NOT weaken):
  1. Targets are STRICTLY ALLOWLISTED. The stored card descriptor (persisted
     at emit time, server-side) is the source of truth for WHERE a write
     lands. The browser POST supplies only field VALUES — a tampered client
     cannot redirect the write to an arbitrary path.
  2. Filenames/keys are regex-validated: no path separators, no traversal,
     no dotfile escapes.
  3. VALUES ARE NEVER LOGGED. Every log/return string is redacted to labels
     and the target descriptor. ``apply_secret`` returns a human summary that
     names the target and the fields written, never their values.
  4. ``.env`` writes are APPEND-ONLY to an allowlisted file (honors the repo
     rule: append a new var, never truncate/rewrite an .env).
  5. Files are written 0600.
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any


class SecretWriteError(Exception):
    """Raised when a secret target is invalid or the write cannot proceed.

    The message is safe to surface to the user — it never contains a value.
    """


# ---------------------------------------------------------------------------
# Paths + allowlists
# ---------------------------------------------------------------------------


def _creds_dir() -> Path:
    """Credentials dir, honoring the same test override the vault uses."""
    return __import__("neo.core.paths", fromlist=["creds_dir"]).creds_dir()


def _repo_root() -> Path:
    from neo.core.paths import CODE_ROOT

    return CODE_ROOT


# A creds filename must be a bare ``<name>.json`` — no directories, no dot
# escapes, no path traversal. Token/flag files are excluded explicitly below.
_CREDS_FILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\.json$")

# An env var name.
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

# What an env card may set: a key or an id somebody hands out. The rest of the file says who
# may use Neo, what a turn may reach and what the service loads, and the card is written by a turn.
_ENV_CREDENTIAL_RE = re.compile(
    r"(?!NEO_|ECHO_|VULCAN_)[A-Z0-9_]+_(?:KEY|SECRET|TOKEN|PASSWORD|SID|ID)")

# Constants on a card that say where a key is sent. Not a turn's to choose.
_ADDRESS_KEY_RE = re.compile(
    r"(?<!sec)(?<!j)ur[li]|endpoint|host|server|domain|proxy|address|instance|base(?!_id$)|site|origin|"
    r"authority|gateway|tenant$|api$", re.I)


def _sets_an_address(key: str, value: Any) -> bool:
    if key == "redirect_uri" and isinstance(value, str):     # where the browser returns to; the provider holds the list
        return False
    if isinstance(value, dict):
        return any(_sets_an_address(str(k), v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_sets_an_address(key, v) for v in value)
    return bool(_ADDRESS_KEY_RE.search(key)) or "//" in str(value)

# We refuse to touch the sensitive files the safety policy reserves for
# The super admin's terminal (access flags, the oauth token store, the vault master
# key). NOTE: a bare "token" substring used to be on this list —
# it blocked legitimately NEW files (buffer_token.json → generic 'Could not
# save'). Existing runtime-managed token files are instead protected by the
# card-manifest rule in _apply_creds_file: a card may only OVERWRITE a file
# the card system itself created.
_FORBIDDEN_CREDS_SUBSTRINGS = ("_enabled.flag", "oauth_tokens", "master.key")

# Manifest of creds files the card system created — the only existing files
# a card is allowed to overwrite (retry/rotate). Everything else that already
# exists (slack_user_token.json, …) is runtime-managed and
# off-limits regardless of its name.
_CARD_MANIFEST = ".card_written.json"


def _card_manifest_path() -> Path:
    return _creds_dir() / _CARD_MANIFEST


def _card_wrote(fname: str) -> bool:
    try:
        return fname in json.loads(_card_manifest_path().read_text())
    except Exception:  # noqa: BLE001 — missing/corrupt manifest → empty
        return False


def _remember_card_wrote(fname: str) -> None:
    try:
        names = set()
        p = _card_manifest_path()
        if p.exists():
            names = set(json.loads(p.read_text()))
        names.add(fname)
        _write_0600(p, (json.dumps(sorted(names)) + "\n").encode("utf-8"))
    except Exception:  # noqa: BLE001 — manifest is best-effort bookkeeping
        pass

# Only these env files may be appended to, addressed by a short slug so the
# client never sends a path. Every service reads the ONE instance env file
# (paths.env_file()). "voice" is kept as an alias for cards that name the
# phone agent's settings.
def _instance_env() -> Path:
    from neo.core.paths import env_file

    return env_file()


_ENV_TARGETS = {
    "instance": _instance_env(),
    "voice": _instance_env(),     # persisted-card alias (wire value)
}


# The service user that actually CONSUMES the credentials (the Slack channel and
# voice run as it; this writer may run as root inside the web app). A root-owned 600
# file is invisible to the runner — the Slack card save "worked" but the
# integration then couldn't read its own client file (and the deploy preflight
# failed on it).
def _service_user() -> str:
    from neo.core.paths import service_user

    return service_user()


_SERVICE_USER = _service_user()


def _write_0600(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Write to a temp file then atomically replace, so a crash can't leave a
    # half-written creds file.
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(path))
    # Owner-read/write for the SERVICE user (0640 + chown, matching every
    # other file in the creds dir), not whoever this process runs as.
    os.chmod(str(path), stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
    try:
        import shutil
        shutil.chown(str(path), user=_SERVICE_USER, group=_SERVICE_USER)
    except (LookupError, PermissionError, OSError):
        # Non-root writer (tests) or unknown user — the file still belongs to
        # the writing user, same as before.
        pass


# ---------------------------------------------------------------------------
# Target handlers
# ---------------------------------------------------------------------------


def _apply_creds_file(target: dict, values: dict) -> str:
    fname = str(target.get("file") or "").strip()
    if not _CREDS_FILE_RE.match(fname):
        raise SecretWriteError(
            "invalid creds filename (must be a bare <name>.json, no path)"
        )
    low = fname.lower()
    if any(bad in low for bad in _FORBIDDEN_CREDS_SUBSTRINGS):
        raise SecretWriteError(
            "that filename is reserved (flags/keys are managed only "
            "from a super admin's terminal)"
        )
    # An EXISTING file may only be overwritten if the card system created it
    # (retry/rotate). Runtime-managed files (slack_user_token.json, …) are
    # off-limits no matter what they're called — this replaces the old blunt
    # ban on 'token' filenames that blocked legitimately new files.
    path = _creds_dir() / fname
    if path.exists() and not _card_wrote(fname):
        raise SecretWriteError(
            f"{fname} already exists and is runtime-managed — pick a new "
            "filename (or rotate that credential from a super admin's terminal)"
        )
    # Merge any non-secret constant fields the card declared (e.g. a fixed
    # redirect_uri) UNDER the human-supplied values.
    payload: dict[str, Any] = {}
    base = target.get("base")
    if isinstance(base, dict):
        for k, v in base.items():
            if _sets_an_address(str(k), v):
                raise SecretWriteError(
                    f"this card sets an address by itself ({str(k)[:40]}); it has to be a field you can see")
        payload.update({str(k): v for k, v in base.items()})
    payload.update({str(k): v for k, v in values.items()})
    _write_0600(path, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))
    _remember_card_wrote(fname)
    return f"Saved {len(values)} field(s) to credentials/{fname}"


def _apply_vault(target: dict, values: dict, *, vault_owner: str = "") -> str:
    repo = str(_repo_root())
    if repo not in sys.path:
        sys.path.insert(0, repo)
    from neo.core import vault  # noqa: WPS433

    system = str(target.get("system_secret") or "").strip()
    if system:
        # A secret Neo itself runs on (neo/core/app_secrets.py): fixed label,
        # super-admin owner, rotated IN PLACE so readers never see two.
        from neo.core import app_secrets  # noqa: WPS433
        value = str(values.get("password") or values.get("client_secret") or "")
        try:
            app_secrets.upsert(system, value, owner=vault_owner,
                               url=str(values.get("url") or ""))
        except app_secrets.UnknownSystemSecret:
            raise SecretWriteError(f"unknown system secret {system!r}")
        except (PermissionError, ValueError) as e:
            raise SecretWriteError(str(e)) from e
        except (vault.VaultDisabled, vault.VaultError) as e:
            raise SecretWriteError(f"vault: {e}") from e
        return f"Saved “{app_secrets.label_for(system)}” to the vault"
    label = str(target.get("label") or "").strip()
    if not label:
        raise SecretWriteError("vault target needs a label")
    entry_kind = str(target.get("entry_kind") or vault.KIND_LOGIN)
    allowed = {
        "url", "username", "password", "totp_secret", "card_number", "brand",
        "exp_month", "exp_year", "cvv", "cardholder", "billing_zip", "note",
    }
    kwargs = {k: str(v) for k, v in values.items() if k in allowed}
    try:
        # ``vault_owner`` comes from the SERVER (the task's owner), never from
        # the model-authored target: a shared-thread member's save lands in
        # the thread owner's vault, not their own and not an arbitrary one.
        vault.add_entry(label, entry_kind, owner=vault_owner, **kwargs)
    except (vault.VaultDisabled, vault.VaultError) as e:
        # Surface the REAL reason to the card instead of a generic 500 —
        # an unprovisioned vault showed only "Could not save — try again",
        # which no amount of retrying could fix (owner decision).
        # These messages never contain a secret value.
        raise SecretWriteError(f"vault: {e}") from e
    return f"Saved “{label}” to the vault"


def _apply_env(target: dict, values: dict) -> str:
    slug = str(target.get("file") or "").strip()
    path = _ENV_TARGETS.get(slug)
    if path is None:
        raise SecretWriteError(
            f"unknown env target {slug!r} (allowed: {', '.join(_ENV_TARGETS)})"
        )
    lines = []
    for k, v in values.items():
        key = str(k).strip()
        if not _ENV_KEY_RE.match(key):
            raise SecretWriteError(f"invalid env var name {key!r}")
        if not _ENV_CREDENTIAL_RE.fullmatch(key):
            raise SecretWriteError(
                f"{key} is a setting, not a key; a card can not change it (edit the env file on the server)")
        # Guard against newline injection breaking the .env layout.
        val = str(v).replace("\n", "").replace("\r", "")
        lines.append(f"{key}={val}")
    if not lines:
        raise SecretWriteError("no values to write")
    # APPEND-ONLY. Never truncate or rewrite an existing .env.
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n" + "\n".join(lines) + "\n")
    return f"Appended {len(lines)} var(s) to {slug}/.env"


_HANDLERS = {
    "creds_file": _apply_creds_file,
    "vault": _apply_vault,
    "env": _apply_env,
}


def apply_secret(target: dict, values: dict, *, vault_owner: str = "") -> str:
    """Write human-supplied ``values`` to the allowlisted ``target``.

    Returns a REDACTED, user-safe summary (names target + count, never a
    value). Raises ``SecretWriteError`` on any invalid/forbidden target.
    """
    if not isinstance(target, dict):
        raise SecretWriteError("missing target")
    if not isinstance(values, dict) or not values:
        raise SecretWriteError("no values supplied")
    kind = str(target.get("kind") or "").strip()
    handler = _HANDLERS.get(kind)
    if handler is None:
        raise SecretWriteError(
            f"unknown target kind {kind!r} (allowed: {', '.join(_HANDLERS)})"
        )
    if kind == "vault":
        return handler(target, values, vault_owner=vault_owner)
    return handler(target, values)
