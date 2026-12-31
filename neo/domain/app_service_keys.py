"""Taking a stored key away from a service app that runs, and giving it back.

A running service keeps the copy of its key that it was started with, and its
units read the key file again at every start. So pausing a connection, or no
longer sharing it, did nothing to an app that ran. Now the unit names a link in
Neo's credentials folder (``service-keys/<app>``). The link is there only while
the app may have the key: taken away, the app cannot start with it again, and a
restart takes the copy it had.

Neo's account may not restart units on a normal install. It files the app's name
in ``app-key-changes`` and root's ``neo-app-keys.path`` does one fixed thing for
it (``neo/install/app_key_changes.py``): no sudo rule is needed.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import subprocess
import time
from pathlib import Path

from neo.domain import app_cred_unit, app_service as svc, org_apps

log = logging.getLogger(__name__)

PATH_UNIT = "neo-app-keys.path"
REQUESTS = "app-key-changes"
WAIT_S = 15.0
RUN = Path("/run")


def _creds() -> Path:
    from neo.core import connections  # noqa: WPS433
    return Path(connections._base())


def folder() -> Path:
    return _creds() / "service-keys"


def link_path(slug: str) -> Path:
    org_apps.service_unit_name(slug)            # refuses a name no unit can have
    return folder() / slug


def _taken(slug: str) -> Path:
    """There from the moment a key is taken until its app is known not to have it."""
    return folder() / f"{slug}.taken"


@contextlib.contextmanager
def _locked(slug: str):
    with svc._as_folder_owner(slug):
        folder().mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(folder() / ".lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _linked(slug: str) -> str | None:
    try:
        return os.readlink(link_path(slug))
    except (FileNotFoundError, OSError):
        return None


def _set_link(slug: str, target: str | None) -> None:
    link = link_path(slug)
    if target is None:
        link.unlink(missing_ok=True)
        return
    tmp = folder() / f".{slug}.new"
    tmp.unlink(missing_ok=True)
    os.symlink(target, tmp)
    os.replace(tmp, link)


# --- pausing: by key file, so it also counts for an app installed meanwhile ---

def _pause_mark(key: str | Path) -> Path:
    name = hashlib.sha256(os.path.realpath(key).encode()).hexdigest()
    return folder() / f"{name}.paused"


def mark_paused(keys: list[Path], flag: Path | None) -> None:
    folder().mkdir(mode=0o700, parents=True, exist_ok=True)
    for key in keys:
        _pause_mark(key).write_text(json.dumps({"flag": str(flag) if flag else None}))


def clear_paused(keys: list[Path]) -> None:
    for key in keys:
        _pause_mark(key).unlink(missing_ok=True)


def paused(key: str | Path) -> bool:
    """Paused by a person and not switched on since. A connection that never had a
    switch file is not paused; one that is connected again has it back."""
    try:
        flag = json.loads(_pause_mark(key).read_text()).get("flag")
    except FileNotFoundError:
        return False
    except (OSError, ValueError, AttributeError):
        return True
    return not (flag and os.path.exists(flag))


# --- what the app may have now ---

def granted(slug: str) -> str | None:
    """The key file the app may have now. Raises when that could not be found out,
    which is never the same as "none"."""
    from neo.core import connections  # noqa: WPS433
    owner = org_apps._owner_of(slug)
    if not owner:
        raise LookupError(f"{slug} has no owner")
    g = connections.credentials_for(owner, slug, action="app_service")
    if not getattr(g, "available", False) or not g.token_path:
        return None
    return None if paused(g.token_path) else str(g.token_path)


def publish(slug: str, credential: str | None) -> str | None:
    """For install and restart: the path the app's unit must name, or None. Asked
    again under the lock: the key may have been taken since ``credential`` was read."""
    with _locked(slug):
        if credential is not None and granted(slug) != credential:
            credential = None
        if _linked(slug) != credential:
            _set_link(slug, credential)
        return str(link_path(slug)) if credential else None


def forget(slug: str) -> None:
    """The app is deleted: the next one of its name starts without its link."""
    with contextlib.suppress(OSError, ValueError):
        with _locked(slug):
            _set_link(slug, None)
            _taken(slug).unlink(missing_ok=True)


def _settle(slug: str) -> str:
    """Make the link what the app may have now. "ok", "take" (the app still has a
    copy it must lose) or "kept" (it could not even be kept from reading it again)."""
    with _locked(slug):
        want, have, source = granted(slug), _linked(slug), svc._credential_source(slug)
        link = str(link_path(slug))
        if source and source != link and source != want:
            # Installed before there was a link: its unit names the key file itself.
            _taken(slug).touch()
            _set_link(slug, want)
            if _root_does_it():
                return "take"           # root has its unit name the link first
            unit = org_apps.service_unit_name(slug)
            if (svc.UNIT_DIR / unit).read_text().find(app_cred_unit.load_line(unit)) < 0:
                return "kept"
            svc._write_unit(app_cred_unit.unit_name(unit),
                            app_cred_unit.copy_unit_text(unit, link, app_cred_unit.reader(link)))
            if svc._systemctl("daemon-reload").returncode != 0:
                return "kept"
        elif have != want:
            if have is not None:
                _taken(slug).touch()
            _set_link(slug, want)
        return "take" if _taken(slug).exists() else "ok"


# --- restarting ---

def _root_does_it() -> bool:
    return os.geteuid() != 0 and (svc.UNIT_DIR / PATH_UNIT).is_file()


def _facts(unit: str) -> dict[str, str]:
    r = svc.subprocess.run(["systemctl", "show", "-p", "ActiveState,InvocationID", unit],
                           capture_output=True, text=True, timeout=20)
    got = dict(ln.split("=", 1) for ln in (r.stdout or "").splitlines() if "=" in ln)
    if r.returncode or not got.get("ActiveState"):
        raise RuntimeError("systemd did not answer")
    return got


def _without_copy(slug: str, before: dict[str, str]) -> bool:
    """Started anew since, or down with root's copy gone, and its unit reads the link."""
    if svc._credential_source(slug) not in (None, str(link_path(slug))):
        return False
    now = _facts(org_apps.service_unit_name(slug))
    if now.get("InvocationID") and now["InvocationID"] != before.get("InvocationID"):
        return True
    return not svc._running(now) and not os.path.lexists(
        RUN / app_cred_unit.unit_name(org_apps.service_unit_name(slug))[: -len(".service")])


def _ask_root(slugs: list[str]) -> set[str]:
    """Through ``neo-app-keys.path``. Returns the apps that are known to be without
    the old copy; systemd says so, not the request."""
    from neo.core import paths  # noqa: WPS433
    asked = paths.data() / REQUESTS
    before: dict[str, dict[str, str]] = {}
    for slug in slugs:
        try:
            before[slug] = _facts(org_apps.service_unit_name(slug))
            asked.mkdir(mode=0o700, exist_ok=True)
            (asked / slug).touch()
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            before.pop(slug, None)
            log.warning("app_service: could not ask for a restart of %s: %s", slug, e)
    done: set[str] = set()
    until = time.monotonic() + WAIT_S
    while before.keys() - done:
        for slug in before.keys() - done:
            with contextlib.suppress(OSError, RuntimeError, subprocess.SubprocessError):
                if _without_copy(slug, before[slug]):
                    done.add(slug)
        if time.monotonic() >= until:
            break
        time.sleep(0.3)
    return done


def _with_sudo(slug: str) -> bool:
    unit = org_apps.service_unit_name(slug)
    try:
        # Not waited for: the answer is about whether systemd took the order.
        r = svc._systemctl("--no-block", "try-restart", unit)
        why = (r.stderr or "").strip() or r.returncode if r.returncode else None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        why = e
    if why:
        log.warning("app_service: %s may still use the credential that was "
                    "withdrawn: %s", slug, why)
        return False
    if not svc._running(svc._unit_facts(unit)):
        svc.drop_credential_copy(slug)
    return True


def take_back(slugs: list[str]) -> list[str]:
    """Restart each app, or clear the copy of one that is down. Its unit still asks
    for the key, so it stays down until that is back, as after a reboot. Returns
    the apps that may still have the old copy; they are tried again next time."""
    if _root_does_it():
        done = _ask_root(slugs)
    else:
        done = {s for s in slugs if _with_sudo(s)}
    kept = []
    for slug in slugs:
        with contextlib.suppress(OSError):
            with svc._as_folder_owner(slug):
                if slug in done:
                    _taken(slug).unlink(missing_ok=True)
                elif folder().is_dir():
                    _taken(slug).touch()
        if slug not in done:
            kept.append(slug)
            log.warning("app_service: %s may still use a credential that was withdrawn", slug)
    return kept


def _uses(slug: str, files: set[str]) -> bool:
    if _taken(slug).exists():
        return True
    for p in (_linked(slug), svc._credential_source(slug)):
        if p and os.path.realpath(p) in files:
            return True
    with contextlib.suppress(Exception):
        from neo.core import connections  # noqa: WPS433
        g = connections.credentials_for(org_apps._owner_of(slug), slug, action="app_service")
        return bool(g.token_path) and os.path.realpath(g.token_path) in files
    return False


def changed(conn_slug: str, files: list[Path], org: str = "default") -> list[str]:
    """After a connection was paused, switched on, or shared with more or fewer
    people. Returns the apps that may still have a key they should not. Never raises."""
    real = {os.path.realpath(p) for p in files}
    kept, take = [], []
    try:
        slugs = [e[0] for e in svc.service_entries(org)]
    except Exception:  # noqa: BLE001 — the change was made already; say so all the same
        log.warning("app_service: could not look up who uses a changed credential",
                    exc_info=True)
        return ["?"]
    for slug in slugs:
        try:
            if slug != conn_slug and not _uses(slug, real):
                continue
            state = _settle(slug)
        except Exception as e:  # noqa: BLE001
            log.warning("app_service: %s may still use a credential that was "
                        "withdrawn: %s", slug, e)
            state = "kept"
        if state == "take":
            take.append(slug)
        elif state == "kept":
            kept.append(slug)
    return kept + (take_back(take) if take else [])


def heal(slug: str) -> None:
    """For the regular check on service apps: put back a link its app may have again
    (a connection made anew), and try again where a key could not be taken. It never
    takes a key by itself: an answer that failed must not stop an app. An app installed
    before there were links gets one, and root's next update run has its unit read it."""
    try:
        if svc._credential_source(slug) is None:
            return
        with _locked(slug):
            if _linked(slug) is None:
                want = granted(slug)
                if want:
                    _set_link(slug, want)
            again = _taken(slug).exists()
        if again:
            take_back([slug])
    except Exception as e:  # noqa: BLE001
        log.info("app_service: the key of %s was not looked at: %s", slug, e)
