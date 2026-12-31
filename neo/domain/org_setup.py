"""Setting an app up for the WHOLE org: the keys a super admin saves once.

An app record may declare ``org_credentials`` (the tokens the app itself runs
on, neo/domain/app_credentials.py) next to its ``oauth`` sign-in client. This
is the write side of both, for the one setup screen (neo/web/routes/setup.py):
which fields there are, which are saved, and "check everything, then save
everything". Storage is what the readers already use: system secrets
(neo/core/app_secrets.py) and the sign-in client file.

An app's own knowledge lives in its plugin (neo/domain/app_plugins/<slug>):

  * ``org_key_secrets() -> {cred: system-secret name}``: where its running
    code reads each token from (default ``app:<slug>:<cred>``);
  * ``org_key_values() -> {cred: value}``: what it runs on now;
  * ``check_org_keys(new, now, client, allow_other_workspace) -> Checked``;
  * ``org_keys_saved(checked, by) -> str``: what happens next, in a sentence;
  * ``ORG_KEYS_KEPT``: what stays when the app is removed, in a sentence.

A key's value never leaves this module: not in an answer, not in a log line,
not in an exception text.
"""
from __future__ import annotations

import contextlib
import fcntl
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger("neo.org_setup")

CLIENT_FIELDS = (
    ("client_id", "Client ID", False),
    ("client_secret", "Client Secret", True),
)
MAX_VALUE = 4096


@dataclass
class Checked:
    """What a provider said about the keys. ``errors`` = refuse, save nothing."""
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: {"from": name, "to": name} when the only objection is the workspace
    other_workspace: dict | None = None
    #: plain facts to show and remember ("workspace", "bot", ids)
    facts: dict[str, str] = field(default_factory=dict)


class SaveFailed(Exception):
    """Saving broke half way. ``undone``: everything written was put back."""

    def __init__(self, why: str, *, undone: bool) -> None:
        super().__init__(why)
        self.undone = undone


@contextlib.contextmanager
def one_at_a_time(slug: str):
    """Check and save as one step, across processes: two admins at once must
    not end up with one's bot token next to the other's app-level token."""
    from neo.core.integrations_registry import creds_dir
    fd = os.open(creds_dir() / f".org_setup_{slug}.lock",
                 os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _shipped_spec(slug: str) -> dict:
    from neo.domain import app_seed
    spec = (app_seed.seeds().get(slug) or {}).get("spec")
    return spec if isinstance(spec, dict) else {}


def declared(slug: str) -> dict[str, dict]:
    """The SHIPPED record's org credentials. A row somebody added or edited
    in this install never decides where a pasted key is sent or saved."""
    from neo.domain import app_credentials
    block = _shipped_spec(slug).get("org_credentials")
    if not isinstance(block, dict) or app_credentials.validate_org_credentials(block):
        return {}
    return block


def _hook(slug: str, name: str) -> Callable | None:
    from neo.core import app_plugins
    return app_plugins.hook(slug, name)


def secret_names(slug: str) -> dict[str, str]:
    from neo.domain import app_credentials
    names = {c: app_credentials.org_secret_name(slug, c) for c in declared(slug)}
    fn = _hook(slug, "org_key_secrets")
    if fn:
        names.update({c: n for c, n in fn().items() if c in names})
    return names


def values_now(slug: str) -> dict[str, str]:
    fn = _hook(slug, "org_key_values")
    if fn:
        got = fn()
        return {c: str(got.get(c) or "") for c in declared(slug)}
    from neo.domain import app_credentials
    return {c: app_credentials.org_token(slug, c) for c in declared(slug)}


def client_now(slug: str) -> dict[str, str]:
    """The sign-in client the connect flow uses now ({} = none)."""
    from neo.domain import app_auth
    try:
        c = app_auth.load_client(slug) or {}
    except Exception:  # noqa: BLE001 -- unreadable = not set up
        return {}
    return {k: str(c.get(k) or "") for k in ("client_id", "client_secret", "redirect_uri")}


def fields(slug: str) -> list[dict[str, Any]]:
    """The form: every field with its words and whether a value is saved.
    [] when the app has no org keys of its own (the plain sign-in form)."""
    decl = declared(slug)
    if not decl:
        return []
    now = values_now(slug)
    out = [{"key": f"{c}_token", "label": d.get("label") or d.get("what") or c,
            "help": d.get("help") or "", "secret": True, "is_set": bool(now.get(c))}
           for c, d in decl.items()]
    client = client_now(slug)
    out += [{"key": k, "label": label, "help": "", "secret": secret,
             "is_set": bool(client.get(k))} for k, label, secret in CLIENT_FIELDS]
    return out


def missing(slug: str) -> list[str]:
    return [f["label"] for f in fields(slug) if not f["is_set"]]


def is_ready(slug: str) -> bool:
    f = fields(slug)
    return bool(f) and all(x["is_set"] for x in f)


def read_fields(slug: str, body: dict) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """(new tokens, new client, errors) from a posted form. Blank = keep."""
    from neo.domain import app_credentials
    new: dict[str, str] = {}
    errs: list[str] = []
    for c, d in declared(slug).items():
        val = str(body.get(f"{c}_token") or "").strip()
        if not val:
            continue
        label = d.get("label") or c
        pre = d.get("prefix") or ""
        if len(val) > MAX_VALUE or not app_credentials._token_charset_ok(val):
            errs.append(f"{label}: this is not one single key. Copy it again, without spaces.")
        elif pre and not val.startswith(pre):
            errs.append(f"{label}: this key does not start with {pre}, so it is a different key. "
                        f"{d.get('help') or ''}".strip())
        else:
            new[c] = val
    client = {k: str(body.get(k) or "").strip()[:MAX_VALUE] for k, _l, _s in CLIENT_FIELDS}
    client = {k: v for k, v in client.items() if v}
    if len(client) == 1:
        lone = "Client Secret" if "client_id" in client else "Client ID"
        errs.append(f"The Client ID and the Client Secret belong together: {lone} is missing.")
    if not new and not client and not errs:
        errs.append("Fill in at least one key.")
    return new, client, errs


def check(slug: str, new: dict[str, str], client: dict[str, str], *,
          allow_other_workspace: bool = False) -> Checked:
    fn = _hook(slug, "check_org_keys")
    if fn is None:
        return Checked(notes=["Saved without asking the service: this app has no key check."])
    return fn(new, values_now(slug), client, allow_other_workspace)


def _declare_on_record(slug: str, by: str) -> Callable[[], None] | None:
    """Put the shipped declaration back on a stored record that lost it, or
    never had it (a row somebody edited is not refreshed by the seeder).
    ``org_token`` only honours what the record declares. Returns the undo."""
    from neo.domain import org_apps
    spec = org_apps.get_spec(slug)
    if spec is None:
        return None
    had = spec.get("org_credentials")
    block = {**declared(slug), **(had if isinstance(had, dict) else {})}
    if block == had:
        return None

    def put(value: Any) -> None:
        org_apps.update_app(slug, {"org_credentials": value}, actor=by)
    put(block)
    return lambda: put(had)


def save(slug: str, new: dict[str, str], *, by: str,
         save_client: Callable[[], Callable[[], None]] | None = None) -> None:
    """Write every key or none. ``save_client`` writes the sign-in client and
    returns its own undo. The keys belong to Neo ("" = no person): they must
    go on working when the admin who typed them in (``by``) leaves."""
    from neo.core import app_secrets
    names = secret_names(slug)
    undo: list[Callable[[], None]] = []

    def _put_back(name: str, old: str) -> Callable[[], None]:
        def run() -> None:
            if old:
                app_secrets.upsert(name, old, owner="")
            else:
                app_secrets.remove(name, owner="")
        return run

    try:
        restored = _declare_on_record(slug, by) if new else None
        if restored:
            undo.append(restored)
        for c, val in new.items():
            undo.append(_put_back(names[c], app_secrets.get(names[c]) or ""))
            app_secrets.upsert(names[c], val, owner="")
        if save_client:
            undo.append(save_client())
        now = values_now(slug)
        for c, val in new.items():
            if now.get(c) != val:      # saved, but the app would not use it
                raise RuntimeError(f"{slug}:{c} does not read back")
    except Exception as e:  # noqa: BLE001 -- put everything back, then say so
        undone = True
        for fn in reversed(undo):
            try:
                fn()
            except Exception as e2:  # noqa: BLE001
                undone = False
                log.error("org_setup: %s could not be put back (%s)", slug, type(e2).__name__)
        log.warning("org_setup: saving %s failed (%s)", slug, type(e).__name__)
        raise SaveFailed(type(e).__name__, undone=undone) from None


def saved(slug: str, checked: Checked, *, by: str) -> str:
    fn = _hook(slug, "org_keys_saved")
    try:
        return str(fn(checked, by) or "") if fn else ""
    except Exception:  # noqa: BLE001 -- the keys ARE saved
        log.warning("org_setup: after-save hook of %s failed", slug, exc_info=True)
        return ""


def remove_note(slug: str) -> str:
    """What "Remove from Neo" does to a shipped app, or "" for any other."""
    from neo.core import app_plugins
    from neo.domain import app_seed
    if slug not in app_seed.seeds():
        return ""
    kept = getattr(app_plugins.plugin(slug), "ORG_KEYS_KEPT", "") if declared(slug) else ""
    from neo.domain import org_apps
    gone = org_apps.removal_deletes_sign_ins(slug)
    return " ".join(x for x in (
        "This takes it away for everyone"
        + (", and each person's saved sign-in to it on this Neo is deleted." if gone else
           ". The sign-ins people saved stay on this Neo and work again when it is added back."),
        str(kept or ""), "A super admin can add it back.") if x)
