"""System app secrets live in the VAULT, rotated by a vault card.

Why: the Microsoft app's client secret expired
and the fix was a terminal job, then a one-off creds file.
So a secret that Neo ITSELF runs on (an OAuth client secret,
an app-only API key: not a person's login) is a vault entry with a fixed
label, written by a SECRET_CARD and read here at USE time. Rotating it is the
same card again: the entry is updated in place, no restart, no .env.

Adding the next one is one row in ``SYSTEM_SECRETS`` plus a reader that calls
``get(<name>)`` before its legacy env/file fallback. The card:

    [SECRET_CARD: {"card_id":"...","title":"...","reason":"...",
      "target":{"kind":"vault","system_secret":"<name>"},
      "fields":[{"key":"password","label":"Secret value","secret":true}]}]

Trust: only an entry owned by a SUPER ADMIN (or a legacy unowned entry) is
honoured. Any member can write their own vault, and a member's entry that
merely copies the label must not be able to swap the secret sign-in uses.
"""
from __future__ import annotations

import re
import threading
from typing import Any

# name -> fixed vault label. The label is the lookup key, so the card target
# names the secret and the server picks the label; the model never types it.
SYSTEM_SECRETS: dict[str, dict[str, str]] = {
    "microsoft_app": {
        "label": "Neo system: Microsoft app client secret",
        "what": "Entra app client secret (Microsoft sign-in, Outlook/Graph, mail channel)",
    },
    # The second Slack app, @neo, runs beside @echobot
    # during the overlap. Read by neo/channels/slack/apps.py.
    # Per-org OAuth apps for the connection providers:
    # read by neo/core/conn_providers before their legacy env/file fallback.
    "google_app": {
        "label": "Neo system: Google OAuth client secret",
        "what": "Google OAuth client secret (Google sign-in and connect)",
    },
    "slack_app": {
        "label": "Neo system: Slack app client secret",
        "what": "Slack app Client Secret (per-person Slack connect)",
    },
    "slack_neo_bot_token": {
        "label": "Neo system: Slack Neo bot token",
        "what": "Bot User OAuth token (xoxb-) of the Neo Slack app",
    },
    "slack_neo_app_token": {
        "label": "Neo system: Slack Neo app-level token",
        "what": "App-level token (xapp-, connections:write) for the Neo Slack app's Socket Mode",
    },
}

# APP-DECLARED org credentials (Slack de-hardcoding S2): an app
# record's ``org_credentials`` (neo/domain/app_credentials.py) names the org
# tokens the app runs on -- a bot token, an app-level token. Each one is a
# system secret here WITHOUT a row above: its name is DERIVED from (slug,
# credential) and so is its label, so a record never chooses a label and can
# never alias a fixed row. Same trust rule as every system secret: only a
# super admin's entry is honoured.
_APP_SECRET_RE = re.compile(
    r"^app:([a-z][a-z0-9_]{1,40}):([a-z][a-z0-9_]{0,30})$")
_APP_LABEL_RE = re.compile(
    r"^Neo system: app ([a-z][a-z0-9_]{1,40}) ([a-z][a-z0-9_]{0,30}) token$")


def app_secret_name(slug: str, cred: str) -> str:
    """``app:<slug>:<cred>`` -- raises UnknownSystemSecret on a bad part."""
    name = f"app:{slug}:{cred}"
    if not _APP_SECRET_RE.match(name):
        raise UnknownSystemSecret(name)
    return name


_lock = threading.Lock()
_cache: dict[str, Any] = {"stamp": None, "values": {}}


class UnknownSystemSecret(KeyError):
    pass


def label_for(name: str) -> str:
    name = (name or "").strip()
    spec = SYSTEM_SECRETS.get(name)
    if spec:
        return spec["label"]
    m = _APP_SECRET_RE.match(name)
    if m:
        return f"Neo system: app {m.group(1)} {m.group(2)} token"
    raise UnknownSystemSecret(name)


def _name_for_label(label: str, fixed: dict[str, str]) -> str | None:
    if label in fixed:
        return fixed[label]
    m = _APP_LABEL_RE.match(label)
    return f"app:{m.group(1)}:{m.group(2)}" if m else None


def is_system_label(label: str | None) -> bool:
    """Is this vault entry one of the secrets the server itself runs on?"""
    fixed = {spec["label"]: name for name, spec in SYSTEM_SECRETS.items()}
    return _name_for_label((label or "").strip(), fixed) is not None


def _trusted_owner(owner: str) -> bool:
    if not owner:
        return True          # legacy unowned entries are the primary's
    try:
        from neo.domain.org_people import is_super_admin_email
        return is_super_admin_email(owner)
    except Exception:  # noqa: BLE001 — fail closed: an unknown owner is untrusted
        return False


class _RolesUnreadable(Exception):
    pass


def _entry_trusted(owner: str) -> bool:
    """Like :func:`_trusted_owner`, but "cannot tell just now" is no answer:
    a locked user list must not make saved keys look gone."""
    if _trusted_owner(owner):
        return True
    from neo.domain import org_people
    if not org_people.roles_readable():
        raise _RolesUnreadable()
    return False


def _store_stamp():
    from neo.core import vault
    out = []
    for f in (vault._store_file(), _sealed_file()):
        try:
            st = f.stat()
            out.append((st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            out.append(None)
    return tuple(out) if any(out) else None


# ---------------------------------------------------------------------------
# An install whose vault was never turned on (``vault_enabled.flag`` is a
# terminal step, and it authorises keeping PEOPLE's passwords) still has the
# master key: seat tokens are sealed with it. The app's own org keys an admin
# saves on the setup screen are sealed the same way until there is a vault; a
# vault entry of the same name wins from then on.
# ---------------------------------------------------------------------------
SEALED_FILENAME = "neo_system_secrets.json"


def _sealed_file():
    from neo.core import vault
    return vault._creds_dir() / SEALED_FILENAME


def _sealed_read() -> dict[str, str]:
    import json
    try:
        raw = json.loads(_sealed_file().read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("the saved app keys file cannot be read")
    return {str(k): str(v) for k, v in raw.items()}


def _sealed_write(rows: dict[str, str]) -> None:
    """Same writer rules as the vault store: 0640 and the service account's."""
    import json
    import os
    import shutil
    import tempfile
    from neo.core import paths
    path = _sealed_file()
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(rows, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o640)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    user = paths.service_user()
    try:
        shutil.chown(str(path), user=user, group=user)
    except (LookupError, OSError):
        pass  # written by the service account itself


def _sealed_values() -> dict[str, str]:
    from neo.core import seat_token
    out: dict[str, str] = {}
    try:
        rows = _sealed_read()
    except Exception:  # noqa: BLE001 -- unreadable: the vault still answers
        return {}
    for name, sealed in rows.items():
        val = seat_token.unseal(sealed) if seat_token.is_sealed(sealed) else None
        if val:
            out[name] = val
    return out


def _drop_sealed(name: str) -> None:
    with _lock:
        rows = _sealed_read()
        if rows.pop(name, None) is not None:
            _sealed_write(rows)


def remove(name: str, *, owner: str) -> None:
    """Take back what :func:`upsert` wrote for ``owner`` (undo of a save that
    failed half way). A name nobody saved is fine."""
    from neo.core import vault
    label = label_for(name)
    owner = (owner or "").strip().lower()
    if not _trusted_owner(owner):
        raise PermissionError("only a super admin can remove a Neo system secret")
    if vault.is_provisioned():
        for e in vault._load_store():
            if ((e.get("label") or "").strip() == label
                    and (e.get("owner") or "").strip().lower() == owner):
                vault.delete_entry(str(e["id"]))
    _drop_sealed(name)
    _cache["stamp"] = None


def _resolve_all() -> dict[str, str]:
    from neo.core import vault
    return {**_sealed_values(), **(_vault_values() if vault.is_provisioned() else {})}


def _vault_values() -> dict[str, str]:
    from neo.core import vault
    labels = {spec["label"]: name for name, spec in SYSTEM_SECRETS.items()}
    best: dict[str, tuple[int, str]] = {}
    for e in vault._load_store():
        name = _name_for_label((e.get("label") or "").strip(), labels)
        if not name or not _entry_trusted((e.get("owner") or "").strip().lower()):
            continue
        val = str(e.get("password") or "").strip()
        if not val:
            continue
        ts = int(e.get("updated_at") or 0)
        if name not in best or ts >= best[name][0]:
            best[name] = (ts, val)
    return {n: v for n, (_, v) in best.items()}


def get(name: str) -> str:
    """Current value of system secret ``name`` from the vault, or ''.

    Re-reads the vault only when the store file changed, so a card save is
    live on the next call and a hot sign-in path doesn't decrypt every time.
    Never raises: a missing/unprovisioned vault means "use the fallback".
    """
    label_for(name)
    try:
        stamp = _store_stamp()
        with _lock:
            if stamp is None or stamp != _cache["stamp"]:
                _cache["values"] = _resolve_all() if stamp is not None else {}
                _cache["stamp"] = stamp
            return _cache["values"].get(name, "")
    except _RolesUnreadable:      # the last answer stands until it can be read
        return _cache["values"].get(name, "")
    except Exception:  # noqa: BLE001
        return ""


def upsert(name: str, value: str, *, owner: str, url: str = "") -> str:
    """Write/rotate a system secret (card writer only). Returns entry id."""
    from neo.core import vault
    label = label_for(name)
    # ``owner`` "" is how the secret-card route spells the PRIMARY user (the
    # deployment's own super admin) - the same legacy rule the vault applies
    # to unowned entries, and _trusted_owner("") honours it on the read side.
    # Refusing it here made the card unsavable for the very person it is for
    # ("Could not save - try again").
    owner = (owner or "").strip().lower()
    if not _trusted_owner(owner):
        raise PermissionError("only a super admin can set a Neo system secret")
    if not str(value or "").strip():
        raise ValueError("empty secret")
    if not vault.is_provisioned():
        from neo.core import seat_token
        sealed = seat_token.seal(str(value).strip())
        if not seat_token.is_sealed(sealed):
            raise vault.VaultDisabled("this server has no usable key to protect "
                                      "saved app keys with")
        with _lock:
            _sealed_write({**_sealed_read(), name: sealed})
            _cache["stamp"] = None
        return ""
    if owner:
        mine = vault.list_entries(owner=owner)
    else:
        mine = [e for e in vault.list_entries(owner="", owner_is_primary=True)
                if not (e.get("owner") or "").strip()]
    for e in mine:
        if (e.get("label") or "").strip() == label:
            fields = {"password": str(value).strip()}
            if url:
                fields["url"] = url
            vault.update_entry(str(e["id"]), **fields)
            _drop_sealed(name)
            _cache["stamp"] = None
            return str(e["id"])
    e = vault.add_entry(label, vault.KIND_LOGIN, password=str(value).strip(),
                        url=url, owner=owner)
    _drop_sealed(name)
    _cache["stamp"] = None
    return str(e["id"])
