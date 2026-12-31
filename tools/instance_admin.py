#!/usr/bin/env python3
"""instance_admin.py — name the super admin of a FRESH Neo instance and sign
them in, with no Google/Microsoft OAuth app configured.

A box built by neo/install/install.sh has no OAuth client, so the
normal sign-in buttons cannot work. Its one login path is the dev-login magic
link (neo/web/routes/auth.py ``/auth/dev-login``): dead on prod (404 when
VULCAN_ENV=prod), signed with THIS box's VULCAN_SESSION_SECRET, valid 1 hour,
and only for an email the instance allows. This tool wires that up:

    # once (as the service user, or root): make <email> the instance's admin
    instance_admin.py --set devon@example.com
    # any time later: a fresh 1-hour sign-in link
    instance_admin.py --link devon@example.com

``--set`` is idempotent and does exactly three things:
  1. rewrites the instance-identity keys in the instance env file
     (paths.env_file(); ECHO_PRIMARY_USER, VULCAN_ALLOWED_EMAILS, ECHO_OWNER_NOTIFY_EMAIL,
     ECHO_ADMIN_USER) IN PLACE — every other line, secrets included, is left
     byte-for-byte as it was;
  2. upserts the users row: role super_admin, is_primary=1, and clears
     is_primary on the bootstrap placeholder;
  3. restarts the web and session-worker units (root only; otherwise prints
     the command) so the new env is live.

It REFUSES on a prod deployment (VULCAN_ENV=prod in the env file): this is for
a new org's own box, never for rewriting a running production's identity.
It never prints a secret; the link it prints is a short-lived sign-in token.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from neo.core import paths  # noqa: E402  (stdlib-only)
from neo.core.units import unit  # noqa: E402

ENV_FILE = paths.env_file()
IDENTITY_KEYS = (
    "ECHO_PRIMARY_USER",
    "VULCAN_ALLOWED_EMAILS",
    "ECHO_OWNER_NOTIFY_EMAIL",
    "ECHO_ADMIN_USER",
)
PLACEHOLDER = "admin@example.invalid"
EMAIL_RE = re.compile(r"^[^@\s,]+@[^@\s,]+\.[^@\s,]+$")


def _read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v
    return out


def _set_env_keys(path: Path, values: dict[str, str]) -> None:
    """Replace KEY= lines in place (append if absent). Nothing else changes."""
    lines = path.read_text().splitlines() if path.exists() else []
    seen: set[str] = set()
    for i, line in enumerate(lines):
        if "=" in line and not line.lstrip().startswith("#"):
            k = line.split("=", 1)[0].strip()
            if k in values:
                lines[i] = f"{k}={values[k]}"
                seen.add(k)
    lines += [f"{k}={v}" for k, v in values.items() if k not in seen]
    tmp = path.with_suffix(".env.tmp")
    tmp.write_text("\n".join(lines) + "\n")
    st = path.stat() if path.exists() else None
    if st is not None:
        os.chmod(tmp, st.st_mode & 0o777)
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except PermissionError:
            pass
    os.replace(tmp, path)


def _state_db() -> Path:
    env = _read_env(ENV_FILE)
    return Path(env.get("NEO_STATE_DB") or paths.state_db_path())


def _refuse_on_prod() -> None:
    if _read_env(ENV_FILE).get("VULCAN_ENV", "").strip() == "prod":
        sys.exit(f"refusing: {ENV_FILE} has VULCAN_ENV=prod — this tool is for a fresh instance only")


def _upsert_admin(email: str) -> dict:
    """The users row. The database is in the service user's folder, where any name can
    be a link and a file root makes locks Neo out: so root does this as that user."""
    db = _state_db()
    if os.geteuid() == 0 and (own := os.stat(db.parent)).st_uid != 0:
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG")}
        r = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), "--row", email, str(db)],
                           user=own.st_uid, group=own.st_gid, extra_groups=[], start_new_session=True,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, cwd="/", env=env, timeout=60)
        if r.returncode != 0:
            sys.exit("the users row was not written (see above)")
        row = json.loads(r.stdout)
        return {k: row[k] for k in ("email", "role", "is_primary")}
    return _upsert_row(db, email)


def _upsert_row(db: Path, email: str) -> dict:
    if not db.exists():
        sys.exit(f"{db} does not exist yet — start the web unit once so the schema is created")
    now = int(time.time())
    with sqlite3.connect(str(db), timeout=10) as c:
        c.execute(
            "INSERT INTO users (id, email, name, provider, role, is_primary, "
            "created_at, last_seen_at) VALUES (?, ?, NULL, 'dev-link', "
            "'super_admin', 1, ?, ?) ON CONFLICT(email) DO UPDATE SET "
            "role='super_admin', is_primary=1",
            (uuid.uuid4().hex, email, now, now),
        )
        # Only one primary. The placeholder row the first boot seeded (or a
        # previous admin) stops being primary but keeps its row and history.
        c.execute("UPDATE users SET is_primary=0 WHERE email != ? AND is_primary=1", (email,))
        if email != PLACEHOLDER:
            c.execute("DELETE FROM users WHERE email = ?", (PLACEHOLDER,))
        row = c.execute(
            "SELECT email, role, is_primary FROM users WHERE email = ?", (email,)
        ).fetchone()
    return {"email": row[0], "role": row[1], "is_primary": bool(row[2])}


def make_link(email: str) -> str:
    env = _read_env(ENV_FILE)
    secret = env.get("VULCAN_SESSION_SECRET", "").strip()
    if not secret:
        sys.exit(f"VULCAN_SESSION_SECRET missing from {ENV_FILE}")
    from itsdangerous import TimestampSigner

    token = TimestampSigner(secret, salt="dev-login").sign(email.encode()).decode()
    base = (env.get("NEO_PUBLIC_BASE") or env.get("ECHO_PUBLIC_BASE")
            or "http://127.0.0.1").rstrip("/")
    return f"{base}/auth/dev-login?token={token}"


def _restart() -> None:
    cmd = ["systemctl", "restart", unit("web"), unit("sessions")]
    if os.geteuid() != 0:
        print("restart needed (as root): " + " ".join(cmd))
        return
    subprocess.run(cmd, check=True)
    print("restarted " + " + ".join(cmd[2:]))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--row"] and len(argv) == 3:   # the part root hands to the service user
        print(json.dumps(_upsert_row(Path(argv[2]), argv[1])))
        return 0
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--set", metavar="EMAIL", help="make EMAIL this instance's super admin")
    g.add_argument("--link", metavar="EMAIL", help="print a fresh 1-hour sign-in link")
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--base", help="URL the link should use (e.g. http://localhost:8080)")
    a = ap.parse_args(argv)
    _refuse_on_prod()
    email = (a.set or a.link).strip().lower()
    if not EMAIL_RE.match(email):
        sys.exit(f"not an email address: {email!r}")
    if a.set:
        if not ENV_FILE.exists():
            sys.exit(f"{ENV_FILE} missing — run neo/install/install.sh first")
        _set_env_keys(ENV_FILE, {k: email for k in IDENTITY_KEYS})
        print("env: " + ", ".join(IDENTITY_KEYS) + f" -> {email}")
        print("user:", _upsert_admin(email))
        if not a.no_restart:
            _restart()
    else:
        allowed = _read_env(ENV_FILE).get("VULCAN_ALLOWED_EMAILS", "")
        if email not in {e.strip().lower() for e in allowed.split(",")}:
            print(f"note: {email} is not in VULCAN_ALLOWED_EMAILS; the link only works "
                  "if they are a member in the users table", file=sys.stderr)
    link = make_link(email)
    if a.base:
        link = a.base.rstrip("/") + link[link.index("/auth/"):]
    print("sign-in link (valid 1 hour, single box):")
    print(link)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
