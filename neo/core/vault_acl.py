"""Credential-vault filesystem ACLs — the one place the turn account is named.

Every per-user credential lives under ``<creds_dir>/users/<email>/`` (owner
root). Agent turns run as the TURN ACCOUNT (the ``echo`` service user; a
non-super-admin turn runs as a turn-pool user and reads through
its token-scoped surfaces instead). For a turn to read the requester's own
token file, the turn account needs:

  - ``x`` (traverse) on ``users/`` and on each ``users/<email>/`` directory,
  - ``r`` on the token / flag files themselves,
  - a DEFAULT ACL on the directories so newly created user dirs and files
    inherit the same grants.

Two historical defects motivated this module:

1. ``ACL_READ_USER`` everywhere in the codebase still named an OS account
   deleted in the service-user migration. Every ``setfacl``
   against it since then has been a silent no-op
   (``check=False`` swallowed "invalid user"), so new credentials got NO
   working grant for the turn account.
2. A manual repair had stamped ``u:echo:r--`` (no ``x``) on the vault
   directories, plus the same broken DEFAULT entry. A named ACL entry
   overrides ``other::r-x``, so the one account that was MEANT to read the
   vault was the only account that could not traverse it — and every new
   user dir inherited the same lockout.

``repair()`` fixes both, idempotently, and is called at neo-web startup
(which runs as root). ``TURN_ACCOUNT`` replaces the scattered hardcoded
account-name constants.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path

from neo.core import paths as _paths

log = logging.getLogger("neo.vault_acl")

#: The OS account agent turns run as: the configured service user
#: (``paths.service_user()`` — NEO_USER / NEO_SERVICE_USER, default "neo").
TURN_ACCOUNT: str = _paths.service_user()


def _setfacl(args: list[str]) -> bool:
    """Run setfacl best-effort; True on rc==0. Never raises."""
    if not shutil.which("setfacl"):
        return False
    try:
        proc = subprocess.run(
            ["setfacl", *args], check=False, capture_output=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        log.warning("vault_acl: setfacl %s failed to run", args, exc_info=True)
        return False
    if proc.returncode != 0:
        log.warning("vault_acl: setfacl %s rc=%s stderr=%s",
                    args, proc.returncode, proc.stderr.decode(errors="replace"))
        return False
    return True


def grant_read(path: Path | str, *, account: str | None = None) -> bool:
    """Grant the turn account read on one credential file (the per-file grant
    every persist path applies). ``rX`` so a directory argument also gets
    traverse. Best-effort; True when the grant applied."""
    acct = account or TURN_ACCOUNT
    return _setfacl(["-m", f"u:{acct}:rX", str(path)])


def repair(users_dir: Path | str | None = None, *,
           account: str | None = None) -> dict:
    """Make the per-user vault readable by the turn account, recursively.

    - ``users/`` and every existing ``users/<email>/...``: ``u:<acct>:rX``
      (``X`` = execute on directories only, read on files).
    - DEFAULT entries ``d:u:<acct>:rX`` on ``users/`` and its subdirectories
      so future user dirs and token files inherit working grants.

    Needs root (or ownership) to change ACLs on the root-owned vault; from
    any other account every setfacl fails and the result says so. Returns
    ``{"ok": bool, "users_dir": str, "steps": {name: bool}}``. Never raises.
    """
    acct = account or TURN_ACCOUNT
    if users_dir is None:
        try:
            from neo.core import connections as _conns
            users_dir = _conns._users_dir()  # noqa: SLF001 — same package
        except Exception:  # noqa: BLE001 — vault layout unavailable: nothing to do
            log.warning("vault_acl: users dir unresolvable", exc_info=True)
            return {"ok": False, "users_dir": None, "steps": {}}
    users_dir = Path(users_dir)
    if not users_dir.is_dir():
        return {"ok": False, "users_dir": str(users_dir), "steps": {}}

    steps = {
        # Recursive access + default entries over the whole tree. -R applies
        # d: entries to directories only; rX keeps files non-executable.
        "tree": _setfacl([
            "-R", "-m", f"u:{acct}:rX", "-m", f"d:u:{acct}:rX",
            str(users_dir),
        ]),
        # The PARENT dir's default ACL is what stamped r-- onto users/ at
        # creation; fix it so a recreated users/ inherits working grants.
        "parent_default": _setfacl([
            "-m", f"d:u:{acct}:rX", str(users_dir.parent),
        ]),
        "parent_traverse": _setfacl([
            "-m", f"u:{acct}:rX", str(users_dir.parent),
        ]),
    }
    ok = all(steps.values())
    (log.info if ok else log.warning)(
        "vault_acl: repair(%s) as uid=%s -> %s", users_dir, os.getuid(), steps,
    )
    return {"ok": ok, "users_dir": str(users_dir), "steps": steps}


def repair_at_startup() -> None:
    """Startup hook: self-heal the vault ACLs when running privileged.

    Skips quietly as a non-root account (a dev checkout, tests) — the repair
    is root's job and the grants are already right or out of reach."""
    try:
        if os.geteuid() != 0:
            return
        repair()
    except Exception:  # noqa: BLE001 — startup must never die on ACL repair
        log.warning("vault_acl: startup repair failed", exc_info=True)
