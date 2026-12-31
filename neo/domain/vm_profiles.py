"""Home VM browser PROFILES: one Chromium ``--user-data-dir`` per account.

WHY. If every thread's tab on the home VM is a window of ONE Chromium
profile, one cookie jar holds every account. One task's sign-in then lands in
the same cookie jar as an account another app relies on, and can get that
other session signed out server side. Google judges a browser by its whole cookie jar, so the fix is
isolation: each account (and each app that signs in) gets its own Chromium
instance with its own ``--user-data-dir``, and other tasks never touch it.

NAMES.
  * ``default``: the VM's original profile (``~/.config/chromium``, the one
    ``neo-chromium.service`` keeps running). It is never moved or deleted;
    an app record can claim it with ``vm_profile: "default"``.
  * ``scratch``: where a task with no profile lands. Shared by unnamed work,
    owned by no app, so an ad-hoc ``neo vm new-tab`` never lands in an
    account's cookie jar.
  * anything else: ``~/.neo-profiles/<name>`` in the VM, started on first use.

WHO REACHES A NAMED PROFILE. Only an app record whose ``vm_profile`` names it
(its runs) or an explicit ``--profile`` from a thread. Nothing picks one by
default.

THE GUARD. A Google sign-in page opened in a profile that an app record owns,
by anything other than that app, is refused (409) and logged: a second
account's SSO in another app's cookie jar is exactly the failure above. The
human in the pane is not guarded; they can sign in wherever they choose.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

DEFAULT = "default"
SCRATCH = "scratch"
RESERVED = (SCRATCH,)               # no app record may claim these
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")

# accounts.google.com paths that start or continue a sign-in (or add an
# account to the jar). Matched case-insensitively against the path.
_SIGNIN_HOSTS = ("accounts.google.com",)
_SIGNIN_PATHS = re.compile(
    r"^/(?:servicelogin|signin|v3/signin|accountchooser|addsession|"
    r"interactivelogin|o/oauth2|signinchooser|embedded/setup)",
    re.IGNORECASE)


class ProfileRefused(RuntimeError):
    """A sign-in in a profile another app owns. HTTP 409."""

    code = 409


def valid(name: Any) -> str:
    """A profile name, normalised; raises ``ValueError`` when it is not one."""
    n = str(name or "").strip().lower()
    if not _NAME_RE.match(n):
        raise ValueError(f"bad VM profile {name!r}: 1-40 chars of [a-z0-9_-]")
    return n


def resolve(explicit: Any = None, spec: dict | None = None) -> str:
    """The profile a tab or run uses: an explicit ``--profile`` first, then
    the app record's ``vm_profile``, else ``scratch``. Never ``default`` by
    accident: reaching the original profile takes one of the two names."""
    if explicit not in (None, ""):
        return valid(explicit)
    if spec and spec.get("vm_profile"):
        return valid(spec["vm_profile"])
    return SCRATCH


def run_profile(spec: dict | None) -> str | None:
    """An app run's profile: the record's ``vm_profile``, or None when the
    record names none (the run then drives the front window as before, so a
    deployed app keeps working until its record opts in)."""
    if spec and spec.get("vm_profile"):
        return valid(spec["vm_profile"])
    return None


def validate_field(value: Any) -> list[str]:
    """``org_apps.validate_spec`` errors for a record's ``vm_profile``."""
    if value is None:
        return []
    try:
        n = valid(value)
    except ValueError as e:
        return [f"vm_profile: {e}"]
    if n in RESERVED:
        return [f"vm_profile: {n!r} is reserved for tasks with no profile"]
    return []


def user_data_dir(name: str) -> str:
    """The ``--user-data-dir`` inside the VM, relative to ``$HOME`` (the
    shell side, homevm.sh, computes the same thing)."""
    n = valid(name)
    return ".config/chromium" if n == DEFAULT else f".neo-profiles/{n}"


def is_signin(url: str) -> bool:
    try:
        u = urlsplit(str(url or ""))
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return host in _SIGNIN_HOSTS and bool(_SIGNIN_PATHS.match(u.path or "/"))


# -- who owns a profile ---------------------------------------------------------

def _specs_default(requester: str | None) -> Iterable[dict]:
    from neo.domain import org_apps
    return org_apps.list_specs(viewer=requester)


def owners(profile: str, requester: str | None, *,
           specs: Callable[[str | None], Iterable[dict]] | None = None) -> set[str]:
    """Slugs of the app records (visible to ``requester``) that claim
    ``profile``. Empty for ``scratch`` and for an unclaimed name. A lookup
    failure is logged and treated as unclaimed: the guard must never take
    down a step that is not a sign-in (callers only ask for sign-in URLs)."""
    try:
        n = valid(profile)
    except ValueError:
        return set()
    if n in RESERVED:
        return set()
    try:
        rows = list((specs or _specs_default)(requester))
    except Exception:  # noqa: BLE001
        log.warning("vm_profiles: app lookup failed", exc_info=True)
        return set()
    out = set()
    for s in rows:
        if s.get("_archived"):
            continue
        vp = str(s.get("vm_profile") or "").strip().lower()
        if vp == n and s.get("slug"):
            out.add(str(s["slug"]))
    return out


def check_signin(profile: str | None, url: str, *, requester: str | None,
                 app: str | None = None, task: int | None = None,
                 specs: Callable[[str | None], Iterable[dict]] | None = None) -> None:
    """Refuse a Google sign-in URL in a profile another app record owns.

    ``app`` is the caller's app slug (an app run), None for a thread. Raises
    ``ProfileRefused``; returns None when the step may go ahead."""
    if not profile or not is_signin(url):
        return
    own = owners(profile, requester, specs=specs)
    if not own or (app and app in own):
        return
    log.warning("vm_profiles: refused a Google sign-in in profile %r (owned by %s) "
                "from %s task=%s", profile, sorted(own),
                f"app {app}" if app else "a thread", task)
    raise ProfileRefused(
        f"refused: profile {profile!r} belongs to the app {', '.join(sorted(own))}; "
        "a Google sign-in there from anything else would mix a second account into "
        "its cookie jar. Use your own profile (neo vm new-tab <url> --profile "
        "<name>, or the default scratch profile), or let the person sign in from "
        "the pane.")
