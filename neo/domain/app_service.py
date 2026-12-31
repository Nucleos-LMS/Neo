"""Run a kind="service" app: files from the record, a process under systemd.

The other app kinds are static (``app``) or a script that runs and exits
(``app_runner``). A ``service`` app is neither: it is a long-lived process on
loopback that nginx proxies to, which is the only shape that can host a real
server — Product13 is a React bundle AND an Express API, and no amount of static
hosting makes the API appear.

THE BOUNDARY is app_runner's, reused verbatim (``HARDENING``) and not
re-derived, because a second copy of a security policy is a second thing to
forget:

  * identity      a uid OF ITS OWN, allocated by systemd at start
                  (``DynamicUser=yes``) — not the shared apps user the
                  runner tier uses. With one uid for every app, 0600 on an
                  app's database means nothing BETWEEN apps, and app A can
                  read app B's rows; measured. An iOS app's data
                  container is private to that app, not to "apps in general".
                  On top of that: TemporaryFileSystem over the OS homes so
                  the process sees NONE of Neo's files — not state.db, not
                  the vaults, not the repo, not .env. Only its own release
                  tree (read-only) and its own state dir (writable) are bound
                  back.
  * network       IPAddressDeny=any except loopback. The ONLY way out is the
                  app's own egress proxy, a sidecar unit holding the same
                  domain allow-list the sandboxed automations get.
  * ports         Neo assigns (``org_apps.assign_service_port``); the record
                  cannot ask. Two apps choosing the same number is a
                  collision whose only symptom is the second one silently
                  failing to bind.
  * lifecycle     Type=simple + Restart=always, so a crash comes back. A HANG
                  does not — ``Restart=always`` fires on process EXIT, and
                  this codebase's own prod failures have been hangs — so
                  ``wait_healthy`` probes ``health_path`` after every start
                  and the caller stops a unit that came up deaf.

DERIVED STATE, DELIBERATELY. The DB is the source of truth for an app's
files; the directory on disk is an export. ``export_files`` writes a new
release tree and swaps a symlink, so a running process keeps the inode it
started with and a restart picks up the new one. Nothing is ever edited in
place under a live service.
"""
from __future__ import annotations


def _neo_oc():
    """org_config, importable from both the repo root and neo/core on sys.path
    (deployment identity: owner, mailbox, domains, public URL)."""
    from neo.core import org_config
    return org_config

import contextlib
import json
import logging
import os
from neo.core.config import setting
from neo.core import net_reach
from neo.core import units as _neo_units
import re
import secrets
import shutil
import stat
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from neo.domain import app_cred_unit
from neo.domain import app_ports
from neo.domain import app_ui
from neo.domain import org_apps
from neo.domain.app_runner import HARDENING

log = logging.getLogger("neo.app_service")

# Where release trees and state live. Under Neo's apps root, owned by the
# service user and not traversable by the apps user, so a sandboxed process
# cannot reach it by path at all — the unit gets its own tree only because
# systemd binds it in as root. That is a feature: no service app can read
# another's files by walking the filesystem.
from neo.core import paths as _paths
from neo.core.paths import deployed_repo as _deployed_repo
SERVICE_ROOT = Path(setting("APP_SERVICE_ROOT", "") or _paths.apps_root())
# The egress sidecar's port, derived from the service port rather than
# allocated separately: service ports are already unique, so port+100 is too,
# and there is no second number to keep in sync on the record.
EGRESS_PORT_OFFSET = 100
# systemd's own StateDirectory root. Overridable so tests can assert the
# path without writing to /var/lib.
STATE_ROOT = Path(setting("APP_STATE_ROOT", "/var/lib"))
RELEASES_KEPT = 5
HEALTH_TIMEOUT_S = int(setting("APP_SERVICE_HEALTH_TIMEOUT", "30"))

REPO = _deployed_repo()
PY_BIN = Path(_paths.venv_python())
# The REAL module, not a re-export shim: since E2 batch 9 the old path
# was a 10-line re-export shim, and a shim cannot run as __main__ inside
# the sandbox (the neo package is not mounted there). Binding it made every
# egress sidecar exit 1 under Restart=always — sample_app's crash-looped
# for 13 hours until the unit was patched by hand.
EGRESS_MOD = REPO / "neo" / "domain" / "app_egress_proxy.py"
_BOOTSTRAP_REL = Path("neo") / "domain" / "app_bootstrap"
BOOTSTRAP_DIR = REPO / _BOOTSTRAP_REL
BOOTSTRAP = BOOTSTRAP_DIR / "app_proxy_bootstrap.cjs"
SECRETS_BOOTSTRAP = BOOTSTRAP_DIR / "app_secrets_bootstrap.cjs"
UNIT_DIR = Path(setting("SYSTEMD_DIR", "/etc/systemd/system"))

# Mounted-in paths inside the unit. Fixed, so a unit file never leaks where
# Neo's repo lives on this box.
from neo.domain.app_runner import IN_APP, _OS_HOMES  # noqa: E402
IN_EGRESS_MOD = f"{IN_APP}/egress_proxy.py"
IN_BOOTSTRAP = f"{IN_APP}/proxy-bootstrap.cjs"
IN_SECRETS = f"{IN_APP}/secrets-bootstrap.cjs"
# The release is bound in at a FIXED path too, and not at the one it has on
# the host. Under a TemporaryFileSystem over an OS home, systemd recreates the
# mount-point path with the SOURCE's ownership, so the service user's home
# appears as 0750 <service user> inside the namespace — any other uid cannot
# traverse it and the unit dies 200/CHDIR before the app runs a line.
# Measured; it would have failed for the shared apps uid too,
# which is how far "the unit text looks right" gets you. Binding to IN_APP
# also stops the app learning where Neo keeps its trees.
IN_RELEASE = f"{IN_APP}/release"
# systemd copies the credential into a tmpfs dir it owns and exports
# the path as %d. The app never learns the real location.
CRED_ID = app_cred_unit.CRED_ID

_SH_SAFE = re.compile(r"^[^\n\r\x00]{1,400}$")
# LoadCredential's syntax is `ID:PATH`, and systemd expands `%` specifiers in
# unit values. A path carrying either character writes a DIFFERENT directive
# than the one intended, so it is refused rather than escaped.
_CRED_PATH_SAFE = re.compile(r"^/[^\s:%\n\r\x00]+$")

# The service tier's boundary = the runner's, plus the two directives that
# only make sense for a process that OUTLIVES its run.
SERVICE_HARDENING = list(HARDENING) + [
    # A uid per app, allocated at start and gone at stop. This is the whole
    # fix for cross-app reads: under the shared apps uid the runner
    # tier uses, mode 0600 on app B's sqlite file stopped nobody, because
    # app A ran as the same person. Proven both ways on this box
    # (shared uid: rows read; DynamicUser: ENOENT — /var/lib/private is
    # root-only, 0700). It also DELETES a provisioning step: no account, no
    # human, no name to keep in sync.
    "DynamicUser=yes",
    # NOT in the shared HARDENING, deliberately: the runner tier drives
    # Chromium, whose sandbox needs CLONE_NEWUSER, and the first thing this
    # would break is every browser automation. A service app is a server.
    # (An earlier probe reported this directive as parsed-off; that was
    # systemd-run syntax, not the directive — in a unit FILE `systemctl show`
    # reads back `RestrictNamespaces=yes`. Verified.)
    "RestrictNamespaces=yes",
    # DynamicUser= IMPLIES ProtectHome=read-only, and that implication is a
    # live foot-gun here: it fights the TemporaryFileSystem-over-homes + bind
    # pattern below and the unit dies 200/CHDIR, "Changing to the requested
    # working directory failed: Permission denied" — the release tree can
    # live under the service user's home. app_runner's HARDENING already
    # omits ProtectHome for the same reason (203/EXEC); here it
    # has to be turned OFF explicitly because something else turns it on. The
    # hiding is done by the tmpfs, which is strictly stronger: the homes are
    # EMPTY in the namespace, not merely read-only.
    "ProtectHome=no",
]

# systemd refuses a user name longer than this: measured on this box, 31 is
# the last length that starts and 32 fails the unit with
# `Failed to spawn 'start' task: Invalid argument` / result=resources. A slug
# may be 41 characters, so the name has to be derived, not concatenated.
_MAX_USER_NAME = 31


def unit_user(slug: str, *, egress: bool = False) -> str:
    """The name systemd registers the transient uid under.

    The APP and its PROXY get DIFFERENT names on purpose: the sidecar is
    Neo's code holding the app's allow-list, and it has no business being
    able to read the app's database either.
    """
    org_apps.service_unit_name(slug)          # validates the slug, or raises
    prefix = "neo-egr-" if egress else "neo-app-"
    name = f"{prefix}{slug}"
    if len(name) <= _MAX_USER_NAME:
        return name
    # Truncate and re-attach identity with a digest, so two long slugs that
    # share a prefix cannot land on one uid — which would put us straight
    # back in the shared-identity hole this exists to close.
    import hashlib
    keep = _MAX_USER_NAME - len(prefix) - 9
    digest = hashlib.sha256(slug.encode()).hexdigest()[:8]
    return f"{prefix}{slug[:keep]}-{digest}"


# ---------------------------------------------------------------- layout --

def app_root(slug: str) -> Path:
    org_apps.service_unit_name(slug)          # validates the slug, or raises
    return SERVICE_ROOT / slug


def releases_root(slug: str) -> Path:
    return app_root(slug) / "releases"


def current_dir(slug: str) -> Path:
    """The symlink the unit's WorkingDirectory points at."""
    return app_root(slug) / "current"


def state_dir(slug: str) -> Path:
    """The ONE writable path: sqlite, scratch, $HOME. Survives every swap.

    systemd's ``StateDirectory=``, not a directory we make ourselves. Neo
    runs as ``echo`` and the service runs as a uid that does not exist until
    the unit starts, so a dir created here would be owned by the wrong user
    and the service could not write to it — the fix for which is either a
    chown Neo has no sudo for or a world-writable mode. systemd creates it
    as root, chowns it to the unit's uid and adds it to the writable set,
    which is all three problems gone.

    Under ``DynamicUser=`` the real directory is ``/var/lib/private/<name>``
    with a symlink at this path; ``/var/lib/private`` is root-only 0700. So
    this path is what the APP sees, and NEO CANNOT READ IT — no backups, no
    peeking at an app's database to debug it. That is the deliberate price of
    one app not being able to read another's: an app that wants its data out
    exposes an endpoint. Flipping an existing app to a dynamic uid migrates
    the old directory rather than stranding it (systemd logs
    "Found pre-existing public StateDirectory=... migrating"; verified with
    live data on this box).
    """
    return STATE_ROOT / f"neo-app-{slug}"


def egress_unit_name(slug: str) -> str:
    """The sidecar proxy's unit. Distinct from the service's by construction:
    a slug may not contain ``-`` (``org_apps._SLUG_RE``), so no slug can make
    ``neo-app-<slug>.service`` collide with ``neo-app-<x>-egress.service``.
    """
    return org_apps.service_unit_name(slug)[: -len(".service")] + "-egress.service"


def egress_port(port: int) -> int:
    return int(port) + EGRESS_PORT_OFFSET


# ONE LOOPBACK ADDRESS PER SERVICE APP. The
# shared HARDENING allows IPAddressAllow=127.0.0.0/8, so a long-lived service
# could reach every local service: the web app on 127.0.0.1:8443 and its
# loopback-trusting routes, the brokers, other apps' ports. The one-shot tier
# was narrowed with a random 127.88 address per run; a service needs
# a STABLE address (nginx is configured with it), so it is derived from the
# Neo-assigned port: 127.89.<port hi>.<port lo>. Linux answers on all of
# 127/8 with no configuration, and every Neo service binds 127.0.0.1
# specifically, so <addr>:8443 is a refused connection, not the app.
# The cgroup filter checks the SOURCE of inbound packets too, so nginx and the
# health probe connect FROM the same address (proxy_bind / source_address);
# otherwise replies to 127.0.0.1 would be dropped.
# private_network apps are NOT changed: they run in their own net namespace
# and reach the host only through Neo's relay on 127.0.0.1.
SERVICE_LOOPBACK_PREFIX = "127.89"
# systemd-resolved's stub. DNS only; the app's HTTP still goes via the proxy.
RESOLVER_STUB = "127.0.0.53"
_HOST_LOOPBACK = "127.0.0.1"


def service_addr(port: int) -> str:
    """The plain service app's own loopback address, derived from its port."""
    port = int(port)
    if not 1 <= port <= 65535:
        raise ValueError(f"bad service port {port}")
    return f"{SERVICE_LOOPBACK_PREFIX}.{port >> 8}.{port & 0xFF}"


def keeps_host_loopback(slug: str, spec: dict | None) -> bool:
    """True when this app keeps the pre-narrowing loopback shape: a
    private_network app (its relay listens on 127.0.0.1 and its own netns is
    the boundary), or one a human granted ``host_loopback`` (declared on the
    record AND granted; org_apps.has_permission is the one check)."""
    sp = spec or {}
    if sp.get("private_network"):
        return True
    if "host_loopback" not in (sp.get("permissions") or []):
        return False        # pure path: no DB read for the common case
    return org_apps.has_permission(slug, "host_loopback", sp)


def upstream_host(slug: str, spec: dict | None, port: int) -> str:
    """Where the service (and its egress sidecar) listen."""
    if keeps_host_loopback(slug, spec):
        return _HOST_LOOPBACK
    return service_addr(port)


def proxy_url(port: int) -> str:
    return f"http://{_HOST_LOOPBACK}:{egress_port(port)}"


def _narrow_loopback(text: str, port: int) -> str:
    """Rewrite a PLAIN service unit so it lives on, and may reach, only its
    own address (plus DNS). Each swap asserts its line exists exactly once, so
    a future edit to the unit fails here instead of silently re-opening /8."""
    addr = service_addr(port)
    lines = text.split("\n")

    def swap(old: str, new: str) -> None:
        if lines.count(old) != 1:
            raise RuntimeError(f"service unit: expected exactly one {old!r}")
        lines[lines.index(old)] = new

    swap("Environment=HOST=127.0.0.1", f"Environment=HOST={addr}")
    old_px = f"http://127.0.0.1:{egress_port(port)}"
    new_px = f"http://{addr}:{egress_port(port)}"
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        swap(f"Environment={var}={old_px}", f"Environment={var}={new_px}")
    swap("Environment=NO_PROXY=127.0.0.1,localhost", f"Environment=NO_PROXY={addr}")
    swap("IPAddressAllow=127.0.0.0/8 ::1",
         f"IPAddressAllow={addr}/32 {RESOLVER_STUB}/32")
    return "\n".join(lines)


# ------------------------------------------------------------- the files --

def _folder_owner() -> tuple[int, int] | None:
    """Who must write in the apps folder when root runs this, or None: as it is."""
    if os.geteuid() != 0:
        return None
    folder = SERVICE_ROOT
    while not os.path.lexists(folder) and folder != folder.parent:
        folder = folder.parent
    st = os.lstat(folder)
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"{folder} must be a folder, not a link. Set NEO_APPS_ROOT to "
                         "the real folder")
    if st.st_uid:
        return st.st_uid, st.st_gid
    if os.lstat(folder.parent).st_uid:
        raise ValueError(f"{folder} belongs to root, but the folder it is in does not. "
                         "Give it to the account Neo runs as, then try again")
    return None


def _give_folders_back(names: tuple[str, ...], uid: int, gid: int) -> None:
    """Root used to write here as root, and Neo could then not delete it. To
    delete a file one only needs its folder, so folders are given back and
    files never are: a file here can be one that Neo moved or linked here from
    elsewhere, but root's folders cannot be moved here. Never by path."""
    top = os.open(SERVICE_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(top).st_uid != uid:        # swapped since it was looked at
            raise ValueError(f"{SERVICE_ROOT} changed while it was in use")
        for name in names:
            try:
                for _path, _dirs, _files, fd in os.fwalk(name, dir_fd=top,
                                                         follow_symlinks=False):
                    if os.fstat(fd).st_uid == 0:
                        os.fchown(fd, uid, gid)
            except FileNotFoundError:
                continue
    finally:
        os.close(top)


@contextlib.contextmanager
def _as_folder_owner(slug: str):
    """Work in the app's folder as the account that owns the apps folder.

    ``install`` is often run as root, in folders where Neo's account can put a
    link or swap a folder at any moment. As root, writing or deleting there
    could reach any file on the server. As that account it cannot do more than
    Neo itself, and Neo can delete the files later."""
    own = _folder_owner()
    if own is None:
        yield
        return
    if os.path.lexists(SERVICE_ROOT):
        _give_folders_back((slug, image_cache_dir().name), *own)
    gid, groups = os.getegid(), os.getgroups()
    os.setgroups([])
    os.setegid(own[1])
    os.seteuid(own[0])
    try:
        yield
    finally:
        os.seteuid(0)
        os.setegid(gid)
        os.setgroups(groups)


def _owners_pin(slug: str):
    """An app has one service, and it runs the version its OWNER gets: the
    release the owner pinned, or the app as it is. A pin that no longer checks
    out raises (app_pins.PinBroken, a ValueError), so nothing is started."""
    from neo.domain import app_pins                               # noqa: WPS433
    return app_pins.resolve(slug, org_apps._owner_of(slug))


def _owners_spec(slug: str, org: str) -> dict | None:
    pin = _owners_pin(slug)
    return pin.spec if pin else org_apps.get_spec(slug, org)


def _refuse_archived(slug: str) -> None:
    if org_apps.is_archived(slug):
        raise ValueError(f"'{slug}' is archived, so its service is not started. "
                         "Restore the app first.")


def _contents(slug: str) -> dict[str, bytes]:
    pin = _owners_pin(slug)
    if pin is not None:
        return pin.contents()
    out = {}
    for meta in app_ui.list_files(slug):
        blob = app_ui.get_file(slug, meta["path"])
        if blob is not None:                   # deleted between list and get
            c = blob["content"]
            out[meta["path"]] = c.encode() if isinstance(c, str) else c
    return out


def _require_approved_release(slug: str, org: str, spec: dict, rel: Path | None) -> None:
    """Before a unit gets the key: what was exported IS what the record holds
    now, and nothing in that waits for a yes. A build takes minutes, and a yes
    given meanwhile can be for other files than the exported ones."""
    moved = org_apps._record_moved(_owners_spec(slug, org), spec)
    if rel is not None and not moved:
        on_disk = {p.relative_to(rel).as_posix(): p.read_bytes() for p in rel.rglob("*") if p.is_file()}
        moved = on_disk != _contents(slug)
    if moved:
        raise RuntimeError(f"'{slug}' was changed while it was being installed. Try again.")
    _refuse_archived(slug)
    if _owners_pin(slug) is None:      # a pinned release holds nothing that waits for a yes
        org_apps.require_approved(slug)


def export_files(slug: str) -> Path:
    """Materialise the record's files into a fresh release tree; swap
    ``current`` onto it atomically. Returns the new release dir.

    Atomic because the swap is ``os.replace`` of a symlink: there is no
    instant where ``current`` points at a half-written tree, and a process
    already running keeps the directory it opened.
    """
    contents = _contents(slug)      # before the change of account: Neo's database is read
    if not contents:
        raise ValueError(f"'{slug}' has no files to run — put_file first")
    # After reading, before ``current`` moves: files or a record that a turn
    # changed never start next to a key without a person's yes. A unit on disk
    # that loads a key counts too: it can start again at any time.
    if credential_path(slug) or os.path.lexists(
            UNIT_DIR / app_cred_unit.unit_name(org_apps.service_unit_name(slug))):
        if _owners_pin(slug) is None:
            org_apps.require_approved(slug)
    from neo.domain import app_pins                               # noqa: WPS433
    app_pins.note_service(slug, None)
    with _as_folder_owner(slug):
        rel = releases_root(slug) / time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        if rel.exists():                           # same second, second export
            rel = Path(f"{rel}-{os.getpid()}")
        tmp = Path(f"{rel}.partial")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        for path, content in contents.items():
            dest = tmp / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            dest.chmod(0o444)
        os.replace(tmp, rel)
        # The service runs as another user: the tree must be traversable and
        # readable, and (being bound read-only anyway) nothing more.
        os.chmod(rel, 0o755)
        link_tmp = Path(f"{current_dir(slug)}.swap")
        if link_tmp.exists() or link_tmp.is_symlink():
            link_tmp.unlink()
        link_tmp.symlink_to(rel)
        os.replace(link_tmp, current_dir(slug))
        _prune_releases(slug, keep=rel)
    return rel


def _prune_releases(slug: str, *, keep: Path) -> None:
    """Keep the newest few, so a bad push can be rolled back by relinking."""
    live = current_dir(slug).resolve() if current_dir(slug).is_symlink() else None
    rels = sorted((p for p in releases_root(slug).glob("*") if p.is_dir()),
                  key=lambda p: p.name, reverse=True)
    for old in rels[RELEASES_KEPT:]:
        if old == keep or old == live:
            continue
        shutil.rmtree(old, ignore_errors=True)


# -------------------------------------------------------------- the unit --

def _node_options(with_secrets: bool) -> str:
    """Preloads, in the order they must run.

    Secrets first: the proxy preload and the app's own module-level config
    both read `process.env` as they load, and a secret that arrives after
    them is a secret the app never saw.
    """
    reqs = [IN_BOOTSTRAP] if not with_secrets else [IN_SECRETS, IN_BOOTSTRAP]
    return " ".join(f"--require {r}" for r in reqs)


_IMAGE_ID_RE = re.compile(r"^[0-9a-f]{64}$")


def _one_per_line(text: str, lines: list[str]) -> str:
    """The joined unit, refused when a value from the record would start a line of
    its own (or swallow the next one): root's systemd reads this file."""
    if any(re.search(r"[\n\r\x00]|\\$", ln) for ln in lines):
        raise ValueError("a value in the app's record has a line break: not written to a unit")
    return text


# OFF in this version. systemd starts such an app as root, from files Neo's own
# account can change. A constant and not a setting: nothing written outside the
# release may turn it on. The launcher, which is what root runs, has its own.
PRIVATE_NETWORK_APPS = False


def _refuse_private_network(slug: str, spec: dict | None, *, on_disk: bool = False) -> None:
    """``on_disk``: the caller starts the unit that is there, so that one counts
    too. A record can lose the field while an older install's unit stays."""
    if PRIVATE_NETWORK_APPS:
        return
    wanted = bool((spec or {}).get("private_network"))
    if not wanted and on_disk:
        from neo.domain import app_private_net as pnet             # noqa: WPS433
        try:
            wanted = pnet.IN_LAUNCHER in (UNIT_DIR / org_apps.service_unit_name(slug)).read_text()
        except (OSError, UnicodeDecodeError):
            pass                # no unit; or not ours to read, and its launcher refuses
    if wanted:
        raise ValueError(f"Private-network apps come in the next update. '{slug}' stays on record "
                         "but cannot be installed or started in this version.")


def _refuse_borrowed_key(slug: str) -> None:
    """An app that uses another app's key runs only after a super admin's yes."""
    why = org_apps.borrowed_key_refusal(slug)
    if why:
        raise ValueError(why)


def unit_text(slug: str, spec: dict, *, port: int, user: str | None = None,
              repo: Path | None = None, credential: str | None = None,
              image: dict | None = None, net: dict | None = None) -> str:
    """The service unit, rendered. A record declaring ``private_network``
    gets private_net_unit_text (``net`` = app_private_net.resolve's result,
    from install/restart); every other record renders exactly as it always
    has."""
    if (spec or {}).get("private_network"):
        return private_net_unit_text(slug, spec, port=port, repo=repo,
                                     credential=credential, image=image, net=net)
    plain = _plain_unit_text(slug, spec, port=port, user=user, repo=repo,
                             credential=credential, image=image)
    if keeps_host_loopback(slug, spec):
        return plain        # granted host_loopback: the old shape, on purpose
    return _narrow_loopback(plain, port)


def _plain_unit_text(slug: str, spec: dict, *, port: int, user: str | None = None,
                     repo: Path | None = None, credential: str | None = None,
                     image: dict | None = None) -> str:
    """The service unit, rendered. Pure, so every property is testable
    without systemd — which is the only way this gets tested at all, because
    installing a unit needs a box.

    ``image`` is app_image.ensure_image's result for a record that declares
    ``runtime_image``. A record that declares one and arrives WITHOUT it is
    refused rather than rendered on the host's userspace: the app would start
    without the binaries it exists to run and fail somewhere less obvious.
    With no runtime_image the output is byte-identical to what it was before
    images existed (pinned by a test)."""
    repo = repo or REPO
    if spec.get("runtime_image") and not image:
        raise ValueError(f"'{slug}' declares runtime_image but no image was "
                         f"built — app_image.ensure_image first")
    if image:
        if not _IMAGE_ID_RE.match(str(image.get("id") or "")):
            raise ValueError(f"runtime image id for '{slug}' is not a sha256")
        if not _CRED_PATH_SAFE.match(str(image.get("rootfs") or "")):
            raise ValueError(f"runtime image rootfs for '{slug}' must be absolute "
                             f"and free of spaces, ':' and '%'")
    user = user or unit_user(slug)
    cmd = str(spec.get("start_command") or "").strip()
    if not _SH_SAFE.match(cmd):
        raise ValueError(f"start_command for '{slug}' is empty or has a newline")
    health = str(spec.get("health_path") or "/healthz")
    if not org_apps.HEALTH_PATH_RE.fullmatch(health):
        raise ValueError(f"health_path for '{slug}' must be a plain path: no spaces, "
                         "quotes, '%' or line breaks")
    rel, state = current_dir(slug), state_dir(slug)
    unit = org_apps.service_unit_name(slug)
    props = [p for p in SERVICE_HARDENING]
    lines = [
        "[Unit]",
        f"Description=Echo service app {slug}",
        "After=network-online.target",
        "Wants=network-online.target",
        # The proxy is the app's only way out, so it comes up first and takes
        # the app down with it: a service that outlives its allow-list would
        # be a service with no egress and no error, which is the silent shape.
        f"After={egress_unit_name(slug)}",
        f"Requires={egress_unit_name(slug)}",
        *(app_cred_unit.app_unit_lines(unit) if credential else []),
        "",
        "[Service]",
        "Type=simple",
        f"User={user}",
        f"Group={user}",
        f"WorkingDirectory={IN_RELEASE}",
        # `exec` so the shell is REPLACED: without it systemd watches /bin/sh,
        # SIGTERM stops the wrapper and the real server is left orphaned.
        f"ExecStart=/bin/sh -c 'exec {cmd}'",
        "Restart=always",
        "RestartSec=2",
        # No RuntimeMaxSec: app_runner kills a run at its deadline, and this
        # is the one kind that is SUPPOSED to still be here tomorrow.
        f"Environment=PORT={port}",
        "Environment=HOST=127.0.0.1",
        "Environment=NODE_ENV=production",
        f"Environment=ECHO_APP_SLUG={slug}",
        f"Environment=ECHO_APP_STATE_DIR={state}",
        f"Environment=ECHO_APP_RELEASE={IN_RELEASE}",
        f"Environment=ECHO_APP_HEALTH_PATH={health}",
        f"Environment=HOME={state}",
        f"Environment=HTTP_PROXY=http://{_HOST_LOOPBACK}:{egress_port(port)}",
        f"Environment=HTTPS_PROXY=http://{_HOST_LOOPBACK}:{egress_port(port)}",
        f"Environment=http_proxy=http://{_HOST_LOOPBACK}:{egress_port(port)}",
        f"Environment=https_proxy=http://{_HOST_LOOPBACK}:{egress_port(port)}",
        "Environment=NO_PROXY=127.0.0.1,localhost",
        # Nothing in Node core honours HTTP_PROXY — not node:https, not the
        # built-in fetch. The preload installs a CONNECT agent so the proxy
        # is actually used; see app_proxy_bootstrap.cjs.
        # QUOTED, and that is load-bearing: systemd splits an unquoted
        # Environment= line on whitespace, so the bare form silently set
        # NODE_OPTIONS=--require and dropped the path — journal line
        # "Invalid environment assignment, ignoring: <IN_APP>/..."
        # Every preload below was therefore NOT loaded: no proxy agent, no
        # secrets. Caught by running a unit for real; the unit
        # text alone looked right.
        f'Environment="NODE_OPTIONS={_node_options(bool(credential))}"',
    ]
    if image:
        lines.append(f"Environment=ECHO_APP_RUNTIME_IMAGE={image['id']}")
    if credential:
        lines += [
            # Read by systemd AS ROOT at start and copied into a 0400 tmpfs
            # dir owned by User=. So: never in the unit file, never in
            # `systemctl show`, never readable by another app's user. Root
            # follows links, so it is given a root-only copy and never the
            # path in Neo's own folder (app_cred_unit).
            app_cred_unit.load_line(unit),
            f"Environment=ECHO_APP_SECRETS=%d/{CRED_ID}",
        ]
    lines += props
    if image:
        lines += [
            # The app's OWN userspace (app_image). Everything else in this
            # unit is unchanged and now applies INSIDE that root: systemd
            # resolves Bind* DESTINATIONS, TemporaryFileSystem= and
            # WorkingDirectory= under it, while Bind* SOURCES,
            # StateDirectory= ("always reside on the host and are mounted
            # from there", systemd.exec(5), v255) and LoadCredential= stay on
            # the host. ProtectSystem=strict makes the whole image read-only.
            f"RootDirectory={image['rootfs']}",
            # /proc /sys /dev /run inside the root. Explicit, not inferred
            # from which Protect*= happen to imply it.
            "MountAPIVFS=yes",
        ]
    lines += [
        *[f"TemporaryFileSystem={h}" for h in _OS_HOMES],
        # ONLY the current release, never the releases root: an app has no
        # business reading the tree it is about to be rolled back to.
        f"BindReadOnlyPaths={rel}:{IN_RELEASE}",
        f"BindReadOnlyPaths={repo / _BOOTSTRAP_REL / BOOTSTRAP.name}:{IN_BOOTSTRAP}",
        f"BindReadOnlyPaths={repo / _BOOTSTRAP_REL / SECRETS_BOOTSTRAP.name}:{IN_SECRETS}",
    ]
    if image:
        # The same resolver view the host-rooted unit has (on this box it is
        # the systemd-resolved stub on 127.0.0.53, which IPAddressAllow
        # already permits). `-`: a host without the file still starts.
        lines.append("BindReadOnlyPaths=-/etc/resolv.conf:/etc/resolv.conf")
    lines += [
        # systemd makes this one, as root, owned by User= and 0700. Neo
        # cannot chown and will not ship a world-writable directory.
        f"StateDirectory=neo-app-{slug}",
        "StateDirectoryMode=0700",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return _one_per_line("\n".join(lines), lines)


# -------------------------------------------------- private_network units --
# A record with ``private_network`` runs in its OWN user+net+mount+
# pid namespaces. The unit is the plain one, rendered, and then rewritten line
# by line: every directive not named below stays exactly what every other
# service app gets, and every rewrite asserts the line it replaces exists — a
# future HARDENING change cannot slip past silently.

_PNET_ENV_SAFE = re.compile(r"^[A-Za-z0-9 ._,/:;|+=-]*$")


def _private_net_preconditions(slug: str, spec: dict, net: dict | None,
                               image: dict | None) -> list[str]:
    from neo.domain import app_private_net as pnet                 # noqa: WPS433
    errs = org_apps.validate_private_network(spec.get("private_network"))
    # Re-checked at EVERY render (install, restart, sweep bounce): no
    # approval, a value that no longer matches the approved sha256, or an
    # approver who is no longer a super admin all stop here, before a
    # privileged unit reaches disk. A row written around org_apps has no
    # approval and stops here too.
    errs += org_apps.private_network_blockers(slug, spec)
    if not image:
        errs.append("private_network needs the app's runtime image")
    elif pnet.IN_RELAY_DIR.lstrip("/") not in (((image.get("manifest") or {})
                                          .get("overlay") or {}).get("mountpoints") or []):
        errs.append("the runtime image has no private-network mountpoints — "
                    "build it with app_private_net.overlay_for")
    if net is None:
        errs.append("private_network hosts were not resolved (app_private_net.resolve)")
    return errs


def private_net_unit_text(slug: str, spec: dict, *, port: int, repo: Path | None = None,
                          credential: str | None = None, image: dict | None = None,
                          net: dict | None = None) -> str:
    _refuse_private_network(slug, spec)
    from neo.domain import app_private_net as pnet                 # noqa: WPS433
    errs = _private_net_preconditions(slug, spec, net, image)
    if errs:
        raise ValueError(f"'{slug}': " + "; ".join(errs))
    repo = repo or REPO
    import ipaddress
    net = {"hosts": {h: [str(ipaddress.IPv4Address(i)) for i in ips]
                     for h, ips in (net.get("hosts") or {}).items()},
           "endpoints": [[str(ipaddress.IPv4Address(i)), int(p)]
                         for i, p in net.get("endpoints") or []]}
    user = unit_user(slug)
    lines = _plain_unit_text(slug, spec, port=port, user=user, repo=repo,
                             credential=credential, image=image).split("\n")
    cmd = str(spec.get("start_command") or "").strip()

    def swap(old: str, new: list[str]) -> None:
        if lines.count(old) != 1:
            raise RuntimeError(f"private_network unit: expected exactly one {old!r}")
        i = lines.index(old)
        lines[i:i + 1] = new

    env = pnet.launcher_env(spec, net=net, port=port, egress_port=egress_port(port),
                            scratch_max_mb=org_apps.app_scratch_max_mb())
    for k, v in env.items():
        if not _PNET_ENV_SAFE.match(v):
            raise ValueError(f"private_network unit: {k} has characters a unit "
                             "cannot carry")
    relay = pnet.relay_unit_name(slug)
    swap(f"Requires={egress_unit_name(slug)}",
         [f"Requires={egress_unit_name(slug)}", f"After={relay}", f"Requires={relay}"])
    # uid 0 of the HOST namespace, for stage 0 only: the launcher makes the
    # app's user namespace itself (below) and drops every host cap before
    # anything else runs.
    swap(f"User={user}", ["User=root"])
    swap(f"Group={user}", ["Group=root"])
    swap(f"ExecStart=/bin/sh -c 'exec {cmd}'",
         [f"ExecStart=/usr/bin/python3 -I {pnet.IN_LAUNCHER}"]
         + [f'Environment="{k}={v}"' for k, v in env.items()])
    swap("DynamicUser=yes", [
        # THE boundary — and NOT PrivateUsers=yes any more. On systemd 255
        # that makes the namespace with /proc/self/setgroups = "deny"
        # (measured: uid_map/gid_map "0 0 1", setgroups "deny"), so
        # an app's own setgroups()/initgroups() was EPERM whatever caps it
        # held, and a child namespace can never flip "deny" back (kernel
        # proc_setgroups_write) — the launcher could not repair it from
        # inside. Stage 0 of the launcher creates the user namespace instead:
        # a child unshare(CLONE_NEWUSER)s, stage 0 writes the same "0 0 1"
        # maps WITHOUT "deny", drops every cap, and only then lets the child
        # build the rest. A creator holding CAP_SYS_ADMIN over the host
        # namespace is exempt from the AppArmor restriction on unprivileged
        # user namespaces, so nothing is changed on the host to allow it.
        # The launcher refuses to run app setup outside that namespace.
        "PrivateUsers=no"])
    # Stage 0's bounding set, and nothing else: these are HOST caps, held by
    # Neo's launcher alone, until it drops them all. The app's declared caps
    # are NOT here and need not be: the kernel gives a user namespace's
    # creator a full cap set valid inside it, and the launcher hands the app
    # only what it declared (pnet.app_caps) from there.
    swap("CapabilityBoundingSet=",
         ["CapabilityBoundingSet=" + " ".join(pnet.STAGE0_CAPS)])
    # The same four, and ONLY them: measured on systemd 255, a
    # User=root + NoNewPrivileges unit with exactly this bounding set got
    # CapPrm 0x200140 — CAP_SETUID missing — so stage 0 could not write the
    # uid_map. Listing them here carries them through exec. They are host
    # caps of stage 0 alone: the child's unshare(CLONE_NEWUSER) clears its
    # ambient set, and stage 0's own capset() to nothing clears its ambient
    # set with the permitted one before the child is released. The app's
    # caps are NOT here (under PrivateUsers= they were, as userns-only caps);
    # here they would be host caps.
    swap("AmbientCapabilities=",
         ["AmbientCapabilities=" + " ".join(pnet.STAGE0_CAPS)])
    # user: stage 0's child has to create the app's user namespace. The
    # launcher sets that namespace's user.max_user_namespaces to 0 before
    # anything else, so the app cannot nest one of its own.
    # uts: the launcher's own UTS namespace replaces ProtectHostname= (below).
    swap("RestrictNamespaces=yes", ["RestrictNamespaces=user mnt net pid uts"])
    swap("RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
         ["RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK"])
    swap("IPAddressAllow=127.0.0.0/8 ::1",
         ["IPAddressAllow=" + " ".join(pnet.ip_allow(spec, net))])
    swap("SystemCallFilter=@system-service",
         ["SystemCallFilter=@system-service", "SystemCallFilter=mount umount2"])
    # These three overmount FILES under /proc, and a locked overmount makes
    # the launcher's fresh proc mount EPERM (fs/namespace.c
    # mount_too_revealing -> mnt_already_visible: every mount systemd made is
    # MNT_LOCKED in the mntns the launcher unshares from inside the user
    # namespace its stage 0 made (a child of the one owning systemd's mntns),
    # and a proc mount with a locked child over anything but a permanently
    # empty dir does not count as "fully visible"). Their job is done instead
    # by: ReadOnlyPaths=/sys here, and in the launcher a read-only /proc/sys
    # (bar the per-netns /proc/sys/net; that covers kernel/hostname and
    # kernel/domainname), the moby masked list and /proc/kmsg — on a proc
    # that shows only this unit's processes.
    swap("ProtectKernelTunables=yes", ["ProtectKernelTunables=no", "ReadOnlyPaths=/sys"])
    swap("ProtectKernelLogs=yes", ["ProtectKernelLogs=no"])
    # ProtectHostname=yes = a UTS namespace + a sethostname/setdomainname
    # seccomp deny + read-only binds of /proc/sys/kernel/{hostname,domainname}.
    # The binds are what broke the first real start. Replaced by:
    # the launcher's own CLONE_NEWUTS, the same syscall deny made explicit,
    # and the launcher's read-only /proc/sys. Changing the HOST name would
    # need CAP_SYS_ADMIN over init_user_ns, which nothing in this unit has.
    swap("ProtectHostname=yes", ["SystemCallFilter=~sethostname setdomainname"])
    # The netns has its own resolv.conf (launcher tmpfs; the app's tunnel
    # client may rewrite it — inside this mntns only).
    tun = ["DeviceAllow=/dev/net/tun rw", "BindPaths=/dev/net/tun:/dev/net/tun"] \
        if (spec.get("private_network") or {}).get("tun") else []
    swap("BindReadOnlyPaths=-/etc/resolv.conf:/etc/resolv.conf", [
        f"BindReadOnlyPaths={repo / 'neo' / 'domain' / 'app_private_net_launcher.py'}:{pnet.IN_LAUNCHER}",
        f"BindPaths=/run/{pnet.relay_runtime_name(slug)}:{pnet.IN_RELAY_DIR}",
        *tun,
    ])
    bad = [ln for ln in lines if _proc_overmount(ln)]
    if bad:
        raise RuntimeError("private_network unit: these overmount /proc and would "
                           "make the launcher's private proc mount EPERM: "
                           + ", ".join(bad))
    return "\n".join(lines)


# Directives with which systemd 255 puts a mount ON a file or non-empty dir
# inside /proc. Any one of them makes the launcher refuse to start (see the
# swaps above); checked at render time so a new HARDENING line fails here, in
# the test suite, rather than as a crash loop on the first real boot.
_PROC_OVERMOUNT_ON = ("ProtectKernelTunables=yes", "ProtectKernelLogs=yes",
                      "ProtectHostname=yes")
_PROC_OVERMOUNT_KEYS = ("ProtectProc=", "ProcSubset=")
_PATH_KEYS = ("ReadOnlyPaths=", "ReadWritePaths=", "InaccessiblePaths=",
              "ExecPaths=", "NoExecPaths=", "TemporaryFileSystem=",
              "BindPaths=", "BindReadOnlyPaths=")


def _proc_overmount(line: str) -> bool:
    if line in _PROC_OVERMOUNT_ON or line.startswith(_PROC_OVERMOUNT_KEYS):
        return True
    if line.startswith(_PATH_KEYS):
        bind = line.startswith("Bind")
        for tok in line.split("=", 1)[1].split():
            # Bind*: "[-]src[:dest[:opts]]" — only the DEST is a mount point.
            # Others: "[-+]path[:opts]".
            parts = tok.lstrip("-+").split(":")
            dest = parts[1] if bind and len(parts) > 1 else parts[0]
            if dest == "/proc" or dest.startswith("/proc/"):
                return True
    return False


def private_net_relay_unit_text(slug: str, spec: dict, *, port: int, net: dict,
                                repo: Path | None = None) -> str:
    """The relay sidecar: Neo's code, host network namespace, NO caps,
    IPAddressAllow = loopback + the declared hosts' pinned IPs."""
    _refuse_private_network(slug, spec)
    from neo.domain import app_private_net as pnet                 # noqa: WPS433
    if net is None:
        raise ValueError(f"'{slug}': the relay needs the resolved hosts")
    repo = repo or REPO
    import ipaddress
    eps = [(str(ipaddress.IPv4Address(i)), int(p)) for i, p in net.get("endpoints") or []]
    for _, p in eps:
        if not 1 <= p <= 65535:
            raise ValueError(f"'{slug}': bad endpoint port {p}")
    user = unit_user(slug, egress=True).replace("neo-egr-", "neo-npr-", 1)
    props = [p for p in SERVICE_HARDENING if p != "IPAddressAllow=127.0.0.0/8 ::1"]
    venv = PY_BIN.parent.parent
    rt = pnet.relay_runtime_name(slug)
    allow = ["127.0.0.1/32", *[f"{ip}/32" for ip in pnet.endpoint_ips(net)]]
    lines = [
        "[Unit]",
        f"Description=Echo service app {slug} - private network relay",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"User={user}",
        f"Group={user}",
        f"ExecStart={PY_BIN} {pnet.IN_RELAY_MOD}",
        "Restart=always",
        "RestartSec=2",
        f"Environment=ECHO_NETRELAY_SOCK=/run/{rt}/{pnet.RELAY_SOCK_NAME}",
        f"Environment=ECHO_NETRELAY_LISTEN_PORT={int(port)}",
        f"Environment=ECHO_NETRELAY_EGRESS_PORT={egress_port(port)}",
        f"Environment=ECHO_NETRELAY_ENDPOINTS={','.join(f'{i}:{p}' for i, p in eps)}",
    ]
    lines += props
    lines += [
        "IPAddressAllow=" + " ".join(allow),
        *[f"TemporaryFileSystem={h}" for h in _OS_HOMES],
        f"BindReadOnlyPaths={venv}",
        f"BindReadOnlyPaths={repo / 'neo' / 'domain' / 'app_private_net_relay.py'}:{pnet.IN_RELAY_MOD}",
        # The socket's directory. 0755 so the app unit's kuid 0 (which has no
        # CAP_DAC_OVERRIDE) can reach the 0666 socket; the relay checks the
        # peer is uid 0. Preserved across relay restarts so the app's bind
        # mount of it never points at a deleted directory.
        f"RuntimeDirectory={rt}",
        "RuntimeDirectoryMode=0755",
        "RuntimeDirectoryPreserve=yes",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return _one_per_line("\n".join(lines), lines)


def net_context(slug: str, spec: dict) -> dict | None:
    """Resolve what a private_network unit needs at render time, or None."""
    if not (spec or {}).get("private_network"):
        return None
    _refuse_private_network(slug, spec)
    from neo.domain import app_private_net as pnet                 # noqa: WPS433
    blockers = org_apps.private_network_blockers(slug, spec)
    if blockers:
        raise ValueError(f"'{slug}': " + "; ".join(blockers))
    return pnet.resolve(spec)


def egress_unit_text(slug: str, spec: dict, *, port: int, user: str | None = None,
                     repo: Path | None = None) -> str:
    """The sidecar that IS the app's egress.

    It cannot live inside the service's own unit: ``IPAddressDeny`` is a
    cgroup-level filter, so a proxy in that cgroup would be just as blocked
    as the thing it is proxying for. It therefore runs unfiltered — and is
    Neo's code, reading the allow-list from the record, never the app's.
    """
    repo = repo or REPO
    user = user or unit_user(slug, egress=True)
    domains = sorted(_domains(slug, spec))
    # Neo's own names: the sidecar holds one file and cannot look them up. A
    # new one counts from the app's next install or restart.
    never = sorted(h for h in org_apps._protected_hosts() if re.fullmatch(r"[a-z0-9._:*-]+", h))
    # Same hide-everything treatment, minus the IP filter this one exists to
    # cross. ProtectSystem/NoNewPrivileges/caps all still apply.
    props = [p for p in SERVICE_HARDENING if not p.startswith("IPAddress")]
    venv = PY_BIN.parent.parent
    lines = [
        "[Unit]",
        f"Description=Echo service app {slug} - egress allow-list",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"User={user}",
        f"Group={user}",
        f"ExecStart={PY_BIN} {IN_EGRESS_MOD}",
        "Restart=always",
        "RestartSec=2",
        f"Environment=ECHO_EGRESS_PORT={egress_port(port)}",
        # On the app's own address, the only loopback
        # address its unit may reach.
        f"Environment=NEO_EGRESS_HOST={upstream_host(slug, spec, port)}",
        f"Environment=ECHO_EGRESS_DOMAINS={','.join(domains)}",
        # The networks an administrator counts as inner: only what reads as one.
        "Environment=NEO_INNER_NETS=" + ",".join(map(str, net_reach.named_nets())),
        f"Environment=NEO_EGRESS_NEVER={','.join(never)}",
    ]
    lines += props
    lines += [
        *[f"TemporaryFileSystem={h}" for h in _OS_HOMES],
        f"BindReadOnlyPaths={venv}",
        f"BindReadOnlyPaths={repo / 'neo' / 'domain' / 'app_egress_proxy.py'}:{IN_EGRESS_MOD}",
        f"BindReadOnlyPaths={repo / 'neo' / 'core' / 'net_reach.py'}:{IN_APP}/net_reach.py",
        "",
        "[Install]",
        "WantedBy=multi-user.target",
        "",
    ]
    return _one_per_line("\n".join(lines), lines)


def _domains(slug: str, spec: dict) -> set[str]:
    """The registrable domains this service may reach. app_runner's rule,
    reused: the record's own URLs plus its declared egress_domains."""
    from neo.domain import app_runner
    return app_runner.egress_domains(spec or {})


# --------------------------------------------------------- the lifecycle --

def _sudo(argv: list[str], *, stdin: str | None = None) -> subprocess.CompletedProcess:
    # Under pytest this is REFUSED, not stubbed: a test that reaches it has
    # already escaped its fixture. At one point /etc/systemd/system held
    # thirteen pytest-minted units (neo-app-hello_service, dynprobe1-3,
    # probea-d, probesvc…) bound to /tmp/pytest-of-echo paths; the enabled
    # pair crash-looped every 2s for two days (restart counter 74,643) and
    # survived reboots. ECHO_TESTS_MAY_SUDO=1 is the deliberate exception.
    if os.environ.get("PYTEST_CURRENT_TEST") and not setting("TESTS_MAY_SUDO"):
        raise RuntimeError(
            "app_service._sudo called under pytest — stub it; a real call "
            f"would write to {UNIT_DIR} on this box: {argv[:3]}")
    return subprocess.run(["sudo", "-n", *argv], input=stdin, text=True,
                          capture_output=True, timeout=60)


def _write_unit(name: str, body: str) -> None:
    """With sudo. No install ships a rule that allows this: where the
    administrator has not added one, sudo refuses and the error says so. The
    name is re-validated by ``service_unit_name`` before it gets here."""
    if app_cred_unit._APP_UNIT.fullmatch(name) and REPO.name == "current":
        body = app_cred_unit.gated(body, str(REPO.parent / "restore-not-finished.json"))
    r = _sudo(["/usr/bin/tee", str(UNIT_DIR / name)], stdin=body)
    if r.returncode != 0:
        raise RuntimeError(f"could not write {name}: {r.stderr.strip() or r.returncode}")


_CHECK_UNIT = "neo-look-for-app-data.service"


def systemd_sees_nothing_at(paths: list[Path]) -> bool:
    """Have systemd, which is root, look where Neo's own account cannot.

    Only where Neo may write unit files, and there it matters: an install
    completes without root. A unit that does nothing asserts that the paths do
    not exist; systemd starts it only then. False for anything but a clear yes
    to the question asked here, which the random description marks. The unit
    stays up until stopped: systemd forgets the answer of one that has ended."""
    if os.geteuid() == 0 or not all(re.fullmatch(r"/[A-Za-z0-9_./-]+", str(p)) for p in paths):
        return False

    def said() -> dict[str, str]:
        r = subprocess.run(["systemctl", "show", "-p",
                            "Description,AssertResult,AssertTimestampMonotonic", _CHECK_UNIT],
                           capture_output=True, text=True, timeout=20)
        return dict(ln.split("=", 1) for ln in (r.stdout or "").splitlines() if "=" in ln)

    for i in range(3):                  # another app may be asking at the same time
        time.sleep(i * secrets.randbelow(1000) / 1000)
        title = f"Neo looks for old app data {secrets.token_hex(8)}"
        lines = ["[Unit]", f"Description={title}", "StartLimitIntervalSec=0"]
        for p in paths:
            lines += [f"AssertPathIsDirectory={p.parent}", f"AssertPathExists=!{p}",
                      f"AssertPathIsSymbolicLink=!{p}"]       # also a dangling link
        lines += ["[Service]", "Type=oneshot", "RemainAfterExit=yes", "User=nobody",
                  "ExecStart=/usr/bin/true", ""]
        try:
            _write_unit(_CHECK_UNIT, "\n".join(lines))
            if _systemctl("daemon-reload").returncode != 0:
                return False
            before = said()
            started = _systemctl("restart", _CHECK_UNIT).returncode == 0
            after = said()
            if (started and before.get("Description") == after.get("Description") == title
                    and after.get("AssertResult") == "yes"
                    and int(after["AssertTimestampMonotonic"])
                    > int(before["AssertTimestampMonotonic"])):
                return True
        except (OSError, RuntimeError, KeyError, ValueError, subprocess.SubprocessError) as e:
            log.info("app_service: systemd could not be asked about %s: %s", paths, e)
            return False
        finally:
            with contextlib.suppress(OSError, RuntimeError, subprocess.SubprocessError):
                _systemctl("stop", _CHECK_UNIT)
    return False


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return _sudo(["/usr/bin/systemctl", *args])


def _cred_unit_text(slug: str, credential: str | None) -> str | None:
    """The unit that fetches the credential for the app's own unit."""
    if not credential:
        return None
    return app_cred_unit.copy_unit_text(org_apps.service_unit_name(slug), credential,
                                        app_cred_unit.reader(credential))


def _credential_source(slug: str) -> str | None:
    """The file the credential of the installed app comes from, or None when its
    unit loads none. The unit that copies it stays behind when an app loses its key."""
    unit = org_apps.service_unit_name(slug)
    try:
        app = (UNIT_DIR / unit).read_text()
        if app_cred_unit.load_line(unit) not in app.splitlines():
            found = re.search(rf"^LoadCredential={CRED_ID}:(/.+)$", app, re.M)
        else:
            return app_cred_unit.key_path((UNIT_DIR / app_cred_unit.unit_name(unit)).read_text())
    except FileNotFoundError:
        return None
    return found[1] if found else None


def drop_credential_copy(slug: str) -> None:
    """Clear root's copy of the credential of an app that is down, which would
    stay in /run until a reboot. Never raises."""
    try:
        unit = app_cred_unit.unit_name(org_apps.service_unit_name(slug))
        if not os.path.lexists(UNIT_DIR / unit):
            return
        _systemctl("reset-failed", unit)        # a failed unit cannot be cleaned
        r = _systemctl("clean", "--what=runtime", unit)
        why = (r.stderr or "").strip() or r.returncode if r.returncode else None
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        why = e
    if why:
        log.warning("app_service: the credential copy of %s may be in /run until the "
                    "next reboot: %s", slug, why)


def credentials_withdrawn(gone: list[Path], org: str = "default") -> list[str]:
    """After a disconnect: restart each service whose credential file was one of ``gone``. A
    running one keeps the copy it was started with. Its unit still asks for the
    credential, so it is down until that is back, as after a reboot. Returns the
    apps that may still have it, because the restart failed. Never raises."""
    from neo.domain import app_service_keys                       # noqa: WPS433
    kept, take = [], []
    files = {os.path.realpath(p) for p in gone}
    try:
        slugs = [e[0] for e in service_entries(org)]
    except Exception:  # noqa: BLE001 — the key is gone already; say so all the same
        log.warning("app_service: could not look up who uses a withdrawn credential",
                    exc_info=True)
        return ["?"]
    for slug in slugs:
        try:
            source = _credential_source(slug)
            if (source is None or os.path.realpath(source) not in files
                    or os.path.exists(source)):
                continue
            take.append(slug)
        except (OSError, ValueError) as e:
            kept.append(slug)
            log.warning("app_service: %s may still use the credential that was "
                        "withdrawn: %s", slug, e)
    return kept + (app_service_keys.take_back(take) if take else [])


def spec_for(slug: str, org: str = "default") -> dict:
    spec = _owners_spec(slug, org)
    if spec is None:
        raise ValueError(f"no app '{slug}'")
    if spec.get("kind") != "service":
        raise ValueError(f"'{slug}' is kind={spec.get('kind')!r}, not 'service'")
    return spec


def credential_path(slug: str, org: str = "default") -> str | None:
    """Where this app's secret lives, via THE credential choke point — never
    a path assembled here.

    Resolved for the app's OWNER, because a service answers everyone who can
    view it and must not run on whichever viewer happened to wake it. An
    org-mode record therefore gets the org credential under the sharing
    policy, and a record with no grant gets None and runs without secrets
    (loudly: the app fails on its own missing env, not on a mystery).
    """
    owner = org_apps._owner_of(slug)
    if not owner:
        # NOT a harmless None: an unresolvable person still fails OPEN in the
        # choke point today (ECHO_PRINCIPAL_FAILOPEN) and would resolve to the
        # PRIMARY user's credential. A service app running on somebody's
        # personal grant by accident is exactly the thing this CR opened with.
        log.warning("app_service: %s has no owner — refusing to resolve a "
                    "credential rather than falling back to the primary user", slug)
        return None
    try:
        from neo.core import connections                                        # noqa: WPS433
        g = connections.credentials_for(owner, slug, action="app_service")
    except Exception as e:                                        # noqa: BLE001
        log.info("app_service: no credential grant for %s: %s", slug, e)
        return None
    if not getattr(g, "available", False) or not g.token_path:
        if getattr(g, "deny_reason", None):
            log.info("app_service: %s has no usable credential: %s",
                     slug, g.deny_reason)
        return None
    # Hand the unit a token that is fresh at start (opted-in oauth records).
    from neo.domain import app_auth                               # noqa: WPS433
    if app_auth.ensure_fresh(slug, g.token_path)[1] == "reconnect_needed":
        log.info("app_service: %s needs a reconnect", slug)
        return None
    return str(g.token_path)


def images_root(slug: str) -> Path:
    return app_root(slug) / "images"


def image_cache_dir() -> Path:
    """Verified downloads shared by every app's image builds (content-
    addressed, so sharing cannot mix one app's bytes into another's)."""
    return SERVICE_ROOT / ".image-cache"


def ensure_image(slug: str, spec: dict, *, refresh: bool = False) -> dict | None:
    """The runtime image for a record that declares one, else None.

    Cheap on the common path: an image for an unchanged spec younger than
    app_image.MAX_AGE_S is reused WITHOUT touching the network, so a restart
    never silently swaps an app's binaries. ``refresh`` re-resolves against
    the archive (security updates)."""
    ri = (spec or {}).get("runtime_image")
    if not ri:
        return None
    from neo.domain import app_image                               # noqa: WPS433
    with _as_folder_owner(slug):
        lock = images_root(slug) / ".lock"
        if lock.exists() and not os.access(lock, os.W_OK, effective_ids=True):
            lock.unlink()                      # an earlier build as root left it
        if (spec or {}).get("artifacts") or (spec or {}).get("private_network"):
            # The app's own sha256-pinned artifacts and (private_network) the
            # sandbox mountpoints + the launcher's packages, laid over the rootfs.
            from neo.domain import app_private_net as pnet             # noqa: WPS433
            ri = pnet.image_spec(spec) if spec.get("private_network") else ri
            return app_image.ensure_image(images_root(slug), ri, cache_dir=image_cache_dir(),
                                          refresh=refresh, overlay=pnet.overlay_for(slug, spec))
        return app_image.ensure_image(images_root(slug), ri, cache_dir=image_cache_dir(),
                                      refresh=refresh)


def install(slug: str, org: str = "default") -> dict:
    """Export the files, write both units, reload, ENABLE. Idempotent: run it
    again after a file change and it swaps the release and rewrites the units.

    Enabling is the difference between surviving a crash and surviving a
    reboot. ``Restart=always`` covers the first; only the ``[Install]``
    section being realised on disk covers the second, and writing a unit does
    not realise it — ``systemctl enable`` does. A service app that quietly
    fails to come back after the box reboots is the kind of outage nobody
    attributes to the install step months later.
    """
    _refuse_archived(slug)
    spec = spec_for(slug, org)
    _refuse_private_network(slug, spec)
    _refuse_borrowed_key(slug)
    from neo.domain import app_leftovers  # noqa: WPS433 — it imports this module
    registration = app_leftovers.claim_data(slug)
    if not spec.get("port") and any(_up(f) for f in _facts(slug).values()):
        # Not installed, yet running: an earlier app of this name was deleted
        # and its service was not. Starting a running unit does nothing, so the
        # old app would go on answering under the new one's name.
        take_down(slug, spec)
    port = org_apps.assign_service_port(slug, org)
    spec = spec_for(slug, org)                 # re-read: now carries the port
    _refuse_private_network(slug, spec)        # asked of the record that is used: it can change
    _refuse_borrowed_key(slug)
    rel = export_files(slug)
    # Built BEFORE any unit is written: a failed image build leaves the old
    # units (and the old image) running instead of a unit pointing at nothing.
    image = ensure_image(slug, spec)
    net = net_context(slug, spec)
    # Rendered BEFORE anything is written: a refused private_network unit (no
    # valid super-admin approval, a host that is not public) must not leave a
    # half-written set.
    credential = credential_path(slug, org)
    if credential:
        _require_approved_release(slug, org, spec, rel)
    from neo.domain import app_service_keys                       # noqa: WPS433
    credential = app_service_keys.publish(slug, credential)
    cred_unit = _cred_unit_text(slug, credential)
    app_unit = unit_text(slug, spec, port=port, credential=credential,
                         image=image, net=net)
    app_leftovers.own_data(slug, registration)      # an image build can take minutes
    _write_unit(egress_unit_name(slug), egress_unit_text(slug, spec, port=port))
    if net is not None:
        _write_unit(_relay_unit(slug),
                    private_net_relay_unit_text(slug, spec, port=port, net=net))
    if cred_unit:
        _write_unit(app_cred_unit.unit_name(org_apps.service_unit_name(slug)), cred_unit)
    _write_unit(org_apps.service_unit_name(slug), app_unit)
    r = _systemctl("daemon-reload")
    if r.returncode != 0:
        raise RuntimeError(f"daemon-reload failed: {r.stderr.strip()}")
    enabled = {}
    for unit in _sidecars(slug, spec) + [org_apps.service_unit_name(slug)]:
        e = _systemctl("enable", unit)
        enabled[unit] = e.returncode == 0
        if e.returncode != 0:
            log.warning("app_service: could not enable %s: %s", unit, e.stderr.strip())
    was = _unit_facts(org_apps.service_unit_name(slug))
    if was is not None and not _running(was):       # a running one keeps the old version
        _note_started(slug, spec, rel)
    return {"slug": slug, "port": port, "egress_port": egress_port(port),
            "release": str(rel), "unit": org_apps.service_unit_name(slug),
            "enabled": enabled, "runtime_image": image["id"] if image else None}


def _note_started(slug: str, spec: dict, rel: Path | None) -> None:
    from neo.domain import app_pins                               # noqa: WPS433
    if rel is None:             # nothing exported, so nothing to say about what runs
        app_pins.note_service(slug, None)
        return
    app_pins.note_service(slug, spec, {
        p.relative_to(rel).as_posix(): p.read_bytes() for p in rel.rglob("*") if p.is_file()})


def start(slug: str, org: str = "default", *, wait: bool = True) -> dict:
    """Start it, then PROVE it answers. A unit that started and never bound
    is `active` to systemd and dead to everyone else."""
    _refuse_archived(slug)
    spec = spec_for(slug, org)
    _refuse_private_network(slug, spec, on_disk=True)
    _refuse_borrowed_key(slug)
    port = org_apps.service_port(slug, org)
    if not port:
        raise ValueError(f"'{slug}' has no port yet — install() it first")
    from neo.domain import app_leftovers  # noqa: WPS433 — it imports this module
    app_leftovers.own_data(slug)
    r = _systemctl("start", org_apps.service_unit_name(slug))
    if r.returncode != 0:
        return {"ok": False, "stage": "start", "error": r.stderr.strip(),
                "journal": journal(slug)}
    if not wait:
        return {"ok": True, "stage": "started", "port": port}
    health = wait_healthy(slug, spec, port=port)
    if not health["ok"]:
        _systemctl("stop", org_apps.service_unit_name(slug))
        return {"ok": False, "stage": "health", "error": health["error"],
                "url": health["url"], "journal": journal(slug)}
    return {"ok": True, "stage": "healthy", "port": port, "url": health["url"],
            "ms": health["ms"]}


def _relay_unit(slug: str) -> str:
    from neo.domain import app_private_net as pnet                 # noqa: WPS433
    return pnet.relay_unit_name(slug)


def _sidecars(slug: str, spec: dict | None) -> list[str]:
    """Units the app Requires=, in start order."""
    out = [egress_unit_name(slug)]
    if (spec or {}).get("private_network"):
        out.append(_relay_unit(slug))
    return out


class ServiceStillRunning(RuntimeError):
    """An app's service could not be stopped, so its app must stay. The text is
    for a person: what happened, and what the administrator can run."""


def _units(slug: str) -> list[str]:
    """Every unit an app can have, the app itself first. Not read from the
    record: it may have dropped private_network while the relay still runs."""
    return [org_apps.service_unit_name(slug), egress_unit_name(slug), _relay_unit(slug)]


def _unit_facts(unit: str) -> dict[str, str] | None:
    """What systemd says about a unit (no sudo needed). None: it did not say,
    which is never the same as "not running"."""
    try:
        r = subprocess.run(["systemctl", "show", "-p", "ActiveState,UnitFileState,UID", unit],
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    got = dict(ln.split("=", 1) for ln in (r.stdout or "").splitlines() if "=" in ln)
    return got if r.returncode == 0 and got.get("ActiveState") else None


def _facts(slug: str) -> dict[str, dict | None]:
    return {u: _unit_facts(u) for u in _units(slug)}


def _running(facts: dict | None) -> bool:
    return bool(facts) and facts.get("ActiveState") not in ("inactive", "failed")


def _at_boot(facts: dict | None) -> bool:
    return bool(facts) and facts.get("UnitFileState") in ("enabled", "enabled-runtime")


def _up(facts: dict | None) -> bool:
    return _running(facts) or _at_boot(facts)


def _has_unit_files(slug: str) -> bool:
    return any(os.path.lexists(UNIT_DIR / u) for u in _units(slug))


def has_service(slug: str, spec: dict | None) -> bool:
    """Could this app have a service on this server? By its traces, not only by
    its record: a record can lose its port while the service runs on."""
    spec = spec or {}
    try:
        return bool(spec.get("kind") == "service" or spec.get("port")
                    or os.path.lexists(state_dir(slug)) or _has_unit_files(slug))
    except ValueError:
        return False            # a name no unit can have


def _admin_command(facts: dict[str, dict | None]) -> str:
    """What stops exactly these units. ``disable --now`` stops nothing when one
    of the unit files is gone, so it is only named when all of them are there."""
    running = [u for u, f in facts.items() if _running(f)]
    boot = [u for u, f in facts.items() if _at_boot(f)]
    if set(running) <= set(boot):
        return "sudo systemctl disable --now " + " ".join(boot)
    out = "sudo systemctl stop " + " ".join(running)
    return out + (" && sudo systemctl disable " + " ".join(boot) if boot else "")


def take_down(slug: str, spec: dict | None) -> None:
    """Stop every unit of this app and take it out of the boot path, or raise
    ``ServiceStillRunning`` with the units as they were found.

    systemd is asked, not the exit codes: on a server where Neo has no right to
    control units, ``stop`` and ``disable`` fail and nothing else says so.
    """
    def ask(verb: str, unit: str) -> None:
        try:
            r = _systemctl(verb, unit)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("app_service: %s %s: %s", verb, unit, e)
            return
        if r.returncode != 0:
            log.info("app_service: %s %s: %s", verb, unit, (r.stderr or "").strip())

    unsure = ServiceStillRunning(
        f"Neo could not check whether the service of '{slug}' is still running. Nothing "
        "was changed. Try again in a minute. If it happens again, ask the server's "
        "administrator to run: sudo systemctl status " + " ".join(_units(slug)))
    before = _facts(slug)
    if None in before.values():
        if not _has_unit_files(slug) and not (
                (spec or {}).get("port") and os.path.isdir("/run/systemd/system")):
            return              # no systemd here, or nothing was ever installed
        raise unsure
    known = [org_apps.service_unit_name(slug), *_sidecars(slug, spec)]
    known += [u for u, f in before.items() if u not in known and _up(f)]
    for unit in known:
        ask("stop", unit)
        now = _unit_facts(unit)
        if now is None or _running(now):
            break               # its helpers and its place at boot stay as they are
    else:
        for unit in known:
            ask("disable", unit)
        try:
            _systemctl("daemon-reload")
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("app_service: daemon-reload: %s", e)
    after = _facts(slug)
    if None not in after.values() and not any(_up(f) for f in after.values()):
        return
    if any((f or {}).get("ActiveState") == "deactivating" for f in after.values()):
        raise ServiceStillRunning(
            f"The service of '{slug}' was told to stop and is still shutting down. "
            "Try again in two minutes.")
    # Some units may have obeyed. Refused means refused: put those back, unless
    # this version starts no such app.
    try:
        _refuse_private_network(slug, spec, on_disk=True)
        _refuse_borrowed_key(slug)
    except ValueError:
        known = []
    for unit in reversed(known):
        if _at_boot(before[unit]) and not _at_boot(after[unit]):
            ask("enable", unit)
        if _running(before[unit]) and not _running(after[unit]):
            ask("start", unit)
    log.warning("app_service: the service of %s would not stop: %s", slug, after)
    if None in after.values():
        raise unsure
    raise ServiceStillRunning(
        f"Neo could not stop the service of '{slug}'. Nothing was changed. Ask the "
        "server's administrator to run this, then try again: " + _admin_command(
            {u: before[u] if _up(before[u]) else after[u] for u in after}))


def drop_files(slug: str, *, everything: bool = False) -> None:
    """The release trees, and with ``everything`` (the app is deleted) also its
    images and artifacts, or the name's next owner gets them. Only once the
    service that reads them has stopped. Raises when something is left."""
    left = [app_root(slug)] if everything else [releases_root(slug), current_dir(slug)]
    with _as_folder_owner(slug):
        for path in left:
            if path.is_symlink():
                path.unlink()
            else:
                shutil.rmtree(path, ignore_errors=True)
    left = [str(p) for p in left if os.path.lexists(p)]
    if left:
        raise RuntimeError("could not delete " + ", ".join(left))


def stop(slug: str, org: str = "default") -> bool:
    ok = _systemctl("stop", org_apps.service_unit_name(slug)).returncode == 0
    _systemctl("stop", egress_unit_name(slug))
    if (org_apps.get_spec(slug, org) or {}).get("private_network"):
        _systemctl("stop", _relay_unit(slug))
    return ok


def restart(slug: str, org: str = "default", *, wait: bool = True) -> dict:
    """Pick up a new release or a changed record. Re-exports first, because
    restarting onto the tree you already had is the no-op people mistake for
    a deploy.

    The SIDECAR is restarted first, and that is not tidiness. ``Requires=``
    starts an inactive dependency; it never restarts a running one. So an
    app whose ``egress_domains`` changed would get a rewritten unit file, a
    daemon-reload, and a proxy still serving the OLD allow-list — the new
    host 403s while the file on disk says it should not. Same silent-stale
    shape as a rotated secret nobody restarted for.
    """
    _refuse_archived(slug)
    spec = spec_for(slug, org)
    _refuse_private_network(slug, spec)
    _refuse_borrowed_key(slug)
    port = org_apps.service_port(slug, org)
    if not port:
        return install(slug, org) | start(slug, org, wait=wait)
    from neo.domain import app_leftovers  # noqa: WPS433 — it imports this module
    registration = app_leftovers.own_data(slug)
    rel = export_files(slug)
    image = ensure_image(slug, spec)
    # Re-resolved on every restart too: a moved host IP lands here.
    net = net_context(slug, spec)
    # Re-resolved on every restart, which is also how a ROTATED secret lands:
    # systemd copies the file at START, so nothing short of a restart picks up
    # a new value. Same silent-stale shape as the sidecar's allow-list.
    credential = credential_path(slug, org)
    if credential:
        _require_approved_release(slug, org, spec, rel)
    from neo.domain import app_service_keys                       # noqa: WPS433
    credential = app_service_keys.publish(slug, credential)
    cred_unit = _cred_unit_text(slug, credential)
    app_unit = unit_text(slug, spec, port=port, credential=credential,
                         image=image, net=net)
    app_leftovers.own_data(slug, registration)
    _write_unit(egress_unit_name(slug), egress_unit_text(slug, spec, port=port))
    if net is not None:
        _write_unit(_relay_unit(slug),
                    private_net_relay_unit_text(slug, spec, port=port, net=net))
    if cred_unit:
        _write_unit(app_cred_unit.unit_name(org_apps.service_unit_name(slug)), cred_unit)
    _write_unit(org_apps.service_unit_name(slug), app_unit)
    _systemctl("daemon-reload")
    # Stopped first: systemd restarts a running app along with each sidecar it
    # requires, and it would then be started again below.
    _systemctl("stop", org_apps.service_unit_name(slug))
    for side in _sidecars(slug, spec):
        e = _systemctl("restart", side)
        if e.returncode != 0:
            return {"ok": False, "stage": "egress" if side == egress_unit_name(slug)
                    else "netrelay", "error": e.stderr.strip(),
                    "journal": journal(slug, unit=side)}
    r = _systemctl("restart", org_apps.service_unit_name(slug))
    if r.returncode != 0:
        return {"ok": False, "stage": "restart", "error": r.stderr.strip(),
                "journal": journal(slug)}
    _note_started(slug, spec, rel)
    if not wait:
        return {"ok": True, "stage": "restarted", "port": port}
    health = wait_healthy(slug, spec, port=port)
    return ({"ok": True, "stage": "healthy", "port": port, "ms": health["ms"]}
            if health["ok"] else
            {"ok": False, "stage": "health", "error": health["error"],
             "journal": journal(slug)})


def remove(slug: str, org: str = "default") -> dict:
    """Stop it and take it out of the boot path, then drop the release trees.

    The unit FILE stays. This code asks sudo for ``tee`` and ``systemctl`` and
    never for ``rm``, by design, so a stopped+disabled unit is as far as this can
    honestly go; the file is inert and a root hand can delete it. State is
    kept too — deleting an app's database on `remove` is not a thing to do
    silently.

    Raises ``ServiceStillRunning`` before any of that when it will not stop:
    its port would go to another app while it still answers there.
    """
    spec = org_apps.get_spec(slug, org) or {}
    take_down(slug, spec)
    try:
        drop_files(slug)
    except (OSError, RuntimeError, ValueError) as e:     # its port must go back all the same
        log.warning("app_service: %s: %s", slug, e)
    # Hand the number back, or the range (100 of them) only ever shrinks.
    freed = org_apps.release_service_port(slug, org)
    return {"slug": slug, "unit_file_left": str(UNIT_DIR / org_apps.service_unit_name(slug)),
            "state_kept": str(state_dir(slug)), "port_released": freed}


# ------------------------------------------------------------------ health --

def health_url(slug: str, spec: dict, *, port: int) -> str:
    path = str((spec or {}).get("health_path") or "/healthz")
    if not path.startswith("/"):
        path = "/" + path
    return f"http://{upstream_host(slug, spec, port)}:{int(port)}{path}"


def _http_get(host: str, port: int, path: str, *, timeout: float,
              source: str | None) -> tuple[int, bytes]:
    """GET from a chosen source address. A plain service's unit only accepts
    packets FROM its own address, so the probe binds it."""
    import http.client
    conn = http.client.HTTPConnection(
        host, int(port), timeout=timeout,
        source_address=(source, 0) if source else None)
    try:
        conn.request("GET", path)
        r = conn.getresponse()
        return r.status, r.read(2048)
    finally:
        conn.close()


def _not_ours(slug: str, spec: dict, *, host: str, port: int) -> str | None:
    """Why an answer on ``host:port`` does not count as this app's, or None.

    The port is only a number in a record. A service left behind by a deleted
    app can sit on it and answer with its own data, while this app fails to
    start. Not being able to tell is a reason too.
    """
    unit = (_relay_unit(slug) if (spec or {}).get("private_network")
            else org_apps.service_unit_name(slug))
    who = app_ports.owners(host, port)
    if not who:
        return f"could not check which program answers on port {port}"
    facts = _unit_facts(unit)
    if facts is None:
        return f"could not ask systemd whether {unit} is running"
    if not _running(facts):
        return f"{unit} is not running; another program answers on port {port}"
    if who != {int(facts["UID"]) if facts.get("UID", "").isdigit() else None}:
        return f"another program answers on port {port}, not {unit}"
    return None


def probe(slug: str, spec: dict, *, port: int, timeout: float = 5.0) -> dict:
    """One health request. Never raises: a probe that throws is a probe the
    caller writes a try/except around and then gets wrong."""
    url = health_url(slug, spec, port=port)
    host = upstream_host(slug, spec, port)
    path = url.split(f":{int(port)}", 1)[1]
    started = time.monotonic()
    try:
        code, body = _http_get(host, port, path, timeout=timeout,
                               source=None if host == _HOST_LOOPBACK else host)
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "url": url, "error": str(e),
                "ms": int((time.monotonic() - started) * 1000)}
    ms = int((time.monotonic() - started) * 1000)
    ok = 200 <= code < 400
    wrong = _not_ours(slug, spec, host=host, port=port) if ok else None
    if wrong:                       # and its body is not this app's to show
        return {"ok": False, "url": url, "status": code, "ms": ms, "error": wrong}
    return {"ok": ok, "url": url, "status": code, "ms": ms,
            "error": None if ok else f"health returned HTTP {code}",
            "body": body[:200].decode("utf-8", "replace")}


def wait_healthy(slug: str, spec: dict, *, port: int,
                 timeout_s: int | None = None) -> dict:
    """Poll until it answers or the deadline passes.

    A service is not up when systemd says `active`; it is up when it answers.
    ``Restart=always`` only fires on process EXIT, and prod's failures here
    have historically been hangs, so "started" is never the thing we report.
    """
    deadline = time.monotonic() + (timeout_s if timeout_s is not None else HEALTH_TIMEOUT_S)
    last = {"ok": False, "url": health_url(slug, spec, port=port),
            "error": "never probed", "ms": 0}
    while time.monotonic() < deadline:
        last = probe(slug, spec, port=port)
        if last["ok"]:
            return last
        time.sleep(0.5)
    last["error"] = f"{last.get('error')} (gave up after {timeout_s or HEALTH_TIMEOUT_S}s)"
    return last


def journal(slug: str, lines: int = 40, *, unit: str | None = None) -> str:
    """The tail, so a failure reports WHY and not just that it failed.

    ``unit`` reads the sidecar instead: when the proxy is what refused to
    start, the app's own journal says only "dependency failed".

    From this record's registration on: an earlier app of the same name wrote
    to the same journal, and its lines are its owner's.
    """
    stamp = org_apps.record_stamp(slug)
    try:
        r = subprocess.run(["journalctl", "-u", unit or org_apps.service_unit_name(slug),
                            *(["--since", f"@{stamp[1]}"] if stamp else []),
                            "-n", str(int(lines)), "--no-pager", "-o", "cat"],
                           capture_output=True, text=True, timeout=20)
        return (r.stdout or r.stderr or "").strip()
    except Exception as e:                                        # noqa: BLE001
        return f"(journal unavailable: {e})"


def status(slug: str, org: str = "default") -> dict:
    spec = org_apps.get_spec(slug, org) or {}
    port = org_apps.service_port(slug, org)
    unit = org_apps.service_unit_name(slug)
    def _is(name: str) -> str:
        r = subprocess.run(["systemctl", "is-active", name],
                           capture_output=True, text=True, timeout=20)
        return (r.stdout or "").strip() or "unknown"
    out = {"slug": slug, "port": port, "unit": unit, "active": _is(unit),
           "egress_unit": egress_unit_name(slug), "egress_active": _is(egress_unit_name(slug)),
           "release": None, "health": None}
    link = current_dir(slug)
    if link.is_symlink():
        out["release"] = os.readlink(link)
    if port:
        out["health"] = probe(slug, spec, port=port)
    return out


# --- 2d: the health sweep --------------------------------------------------
#
# `Restart=always` fires on process EXIT. This codebase's production failures
# are HANGS -- a wedged-but-alive process is `active` to systemd and dead to
# every caller (CLAUDE.md: down 3.5h with NRestarts=0). Nothing systemd offers
# catches that, so something outside has to ASK, on a timer.
#
# It rides `neo-monitor.timer` (every 15 min) rather than adding a unit: one
# more timer is one more thing that can be disabled without anyone noticing,
# and the monitor already carries best-effort box checks (box_hygiene) whose
# findings become alerts.
#
# A service that is INSTALLED BUT DISABLED is not a failure -- `remove()`
# stops and disables on purpose and leaves the unit file behind. Alerting on
# those would mean every removed app paging forever, which is how a monitor
# teaches people to ignore it.

def _is_enabled(unit: str) -> bool:
    """`systemctl is-enabled` as a bool. Unknown/failed reads as NOT enabled:
    the sweep then skips rather than restarting a unit it cannot reason about."""
    try:
        r = subprocess.run(["systemctl", "is-enabled", unit],
                           capture_output=True, text=True, timeout=20)
    except Exception:                                             # noqa: BLE001
        return False
    return (r.stdout or "").strip() in ("enabled", "enabled-runtime", "static")


def _bounce(slug: str, spec: dict, *, port: int) -> dict:
    """Restart the unit IN PLACE and wait for an answer.

    Deliberately NOT `restart()`: that one re-exports the release first, so a
    sweep firing mid-deploy could bind a half-written tree. A hang is cured by
    a new process, not by new bytes.

    A private_network app is NOT bounced when its approval no longer holds
    (the approver was demoted, the value changed, the row is gone):
    restarting the unit already on disk would re-run the privileged unit
    without the render-time check install/restart do.
    """
    try:
        _refuse_archived(slug)
        _refuse_private_network(slug, spec, on_disk=True)
        _refuse_borrowed_key(slug)
    except ValueError as e:
        return {"ok": False, "error": f"refused to restart: {e}"}
    if (spec or {}).get("private_network"):
        blockers = org_apps.private_network_blockers(slug, spec)
        if blockers:
            return {"ok": False, "error": "refused to restart: " + "; ".join(blockers)}
    if org_apps.service_port(slug) != int(port):
        # The sweep read its list before this app was deleted or taken down.
        return {"ok": False, "error": "refused to restart: the app was removed"}
    from neo.domain import app_leftovers  # noqa: WPS433 — it imports this module
    try:
        app_leftovers.own_data(slug)
    except ValueError as e:
        return {"ok": False, "error": f"refused to restart: {e}"}
    r = _systemctl("restart", org_apps.service_unit_name(slug))
    if r.returncode != 0:
        return {"ok": False, "error": (r.stderr or "").strip() or "restart failed"}
    return wait_healthy(slug, spec, port=port)


def sweep(org: str = "default", *, entries=None, probe_fn=None, bounce_fn=None,
          enabled_fn=None, journal_fn=None, take_down_fn=None) -> list[dict]:
    """Probe every installed service app once; bounce the deaf ones.

    Returns one row per app, ``state`` in healthy / recovered / down / skipped.
    The caller decides what is worth saying -- a sweep that posted its own
    alerts could not be unit-tested without a Slack token.

    Every dependency is injectable for the same reason the rest of this module
    does it: the interesting cases (deaf process, restart that does not take)
    are impossible to stage against real systemd in a test.
    """
    probe_fn = probe_fn or (lambda slug, spec, port: probe(slug, spec, port=port))
    bounce_fn = bounce_fn or (lambda slug, spec, port: _bounce(slug, spec, port=port))
    enabled_fn = enabled_fn or _is_enabled
    take_down_fn = take_down_fn or take_down
    journal_fn = journal_fn or (lambda slug: journal(slug, 20))
    rows: list[dict] = []
    from neo.domain import app_service_keys                       # noqa: WPS433
    for slug, spec, port in (entries if entries is not None else service_entries(org)):
        unit = org_apps.service_unit_name(slug)
        if not enabled_fn(unit):
            rows.append({"slug": slug, "port": port, "state": "skipped",
                         "detail": "unit is not enabled (removed or never installed)"})
            continue
        app_service_keys.heal(slug)
        try:
            why = org_apps.borrowed_key_refusal(slug)
        except Exception:                                         # noqa: BLE001
            log.warning("app_service: %s: key check failed", slug, exc_info=True)
            why = None          # not a reason to stop what runs; a restart asks again
        if why:
            # Started before the key needed a yes, and it still holds a copy.
            try:
                take_down_fn(slug, spec)
                done = "Its service was stopped; start it again after the approval"
            except Exception as e:                                # noqa: BLE001
                done = f"Its service could NOT be stopped and still has the key: {e}"
            rows.append({"slug": slug, "port": port, "state": "down",
                         "detail": f"{why}. {done}"})
            continue
        first = probe_fn(slug, spec, port)
        if first.get("ok"):
            rows.append({"slug": slug, "port": port, "state": "healthy",
                         "ms": first.get("ms")})
            continue
        after = bounce_fn(slug, spec, port)
        if after.get("ok"):
            rows.append({"slug": slug, "port": port, "state": "recovered",
                         "detail": f"was {first.get('error')}; healthy after a restart",
                         "ms": after.get("ms")})
            continue
        rows.append({"slug": slug, "port": port, "state": "down",
                     "detail": f"{first.get('error')}; restart did not fix it "
                               f"({after.get('error')})",
                     "journal": journal_fn(slug)})
    return rows


def sweep_findings(rows: list[dict]) -> list[tuple[str, str]]:
    """(kind, one-line summary) for the rows a human should hear about.

    `recovered` is reported too, on purpose: a service that needs a restart
    every 15 minutes is healthy at every single probe and broken all day.
    """
    out: list[tuple[str, str]] = []
    for row in rows:
        if row.get("state") == "down":
            tail = (row.get("journal") or "").strip().splitlines()[-1:]
            out.append(("service_down",
                        f"app service '{row['slug']}' is DOWN on port {row['port']}: "
                        f"{row.get('detail')}" + (f" | {tail[0][:160]}" if tail else "")))
        elif row.get("state") == "recovered":
            out.append(("service_restarted",
                        f"app service '{row['slug']}' was deaf and was restarted: "
                        f"{row.get('detail')}"))
    return out


# --- 2f: the nginx half ----------------------------------------------------
#
# Neo asks sudo to write exactly ONE nginx file (`/usr/bin/tee
# /etc/nginx/conf.d/echo-managed.conf`; no install ships a rule that allows
# it, that is the administrator's to add) and `tee` cannot delete.
# So "one conf per service app" is not available: this regenerates a
# MARKER-DELIMITED REGION inside that file and preserves every byte outside
# it, because the rest is hand-written rationale plus the wildcard app-host
# block every non-service app depends on.
#
# A broken conf here takes down ALL of nginx, the main host included, so
# the writer is fail-and-restore: keep the old bytes, write, `nginx -t`, and
# on a red test put the old bytes back, re-test, and never reload.

NGINX_CONF = "/etc/nginx/conf.d/echo-managed.conf"
REGION_BEGIN = "# >>> ECHO SERVICE APPS - generated by app_service.py, do not hand-edit"
REGION_END = "# <<< ECHO SERVICE APPS"
# The web app as nginx reaches it: the `neo_web` upstream (primary + cutover
# standby) once tools/install_web_standby.sh installed it, else the
# primary's port directly — never a name nginx -t would not know.
VULCAN_UPSTREAM = setting("VULCAN_UPSTREAM") or ("http://" + _neo_units.web_proxy_target())
ECHO_ORIGIN = setting("PUBLIC_ORIGIN") or _neo_oc().public_base_url()

_PROXY_COMMON = """        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;"""


def service_host(slug: str) -> str | None:
    """The app host for a slug, derived the way the web app derives it.

    ``neo.web.routes.app_ui.app_host()`` is the authority, but app_service
    is in the domain layer and the web app imports it, not the reverse,
    so this re-derives rather than importing upward.
    ``test_app_service_unit.py`` pins the two answers equal, so a change to
    either side fails loudly instead of drifting into a conf that points at a
    hostname nothing resolves.
    """
    from neo.core import public_urls
    tpl = public_urls.apps_host_template().strip().lower()
    if not tpl or "{slug}" not in tpl:
        return None
    if not re.fullmatch(r"([a-z0-9-]+\.)+[a-z]{2,}", tpl.replace("{slug}", "a")):
        return None
    return tpl.replace("{slug}", slug.replace("_", "-"))


def nginx_server_block(slug: str, spec: dict, *, port: int, host: str) -> str:
    """One `server {}` for one service app.

    An EXACT server_name outranks the wildcard regex block (nginx precedence:
    exact > wildcard > regex), so adding one of these leaves every other app
    still falling through to the web app untouched.

    `api_prefix` on the record decides the shape. Set (the Product13 shape), only
    that prefix reaches the service and the BUNDLE keeps being served by
    app_ui -- which is what keeps its versioning and restore_version working.
    Unset, the service owns the whole host.
    """
    # org_apps validates both of these on the way in. Re-checking here is not
    # redundant: this function writes a file that can take down every site on
    # the box, so it refuses rather than trusting a caller or an old row.
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,40}", slug):
        raise ValueError(f"refusing to generate nginx for slug {slug!r}")
    if not re.fullmatch(r"([a-z0-9-]+\.)+[a-z]{2,}", host or ""):
        raise ValueError(f"refusing to generate nginx for host {host!r}")
    if not (org_apps.SERVICE_PORT_RANGE[0] <= int(port) <= org_apps.SERVICE_PORT_RANGE[1]):
        raise ValueError(f"port {port} is outside the service range")
    prefix = str(spec.get("api_prefix") or "").strip("/")
    if prefix and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", prefix):
        raise ValueError(f"refusing to generate nginx for api_prefix {prefix!r}")

    login = f"{ECHO_ORIGIN}/login?next=%2Fapp%2Fapps%2F{slug}"
    out = ["server {",
           f"    server_name {host};",
           "",
           '    add_header Strict-Transport-Security "max-age=63072000; includeSubDomains" always;',
           '    add_header X-Content-Type-Options "nosniff" always;',
           '    add_header Referrer-Policy "no-referrer" always;',
           "    client_max_body_size 5m;",
           "",
           "    # Neo's reserved namespace belongs to the web app; the service never sees it.",
           "    location ~ ^/t/(?<echo_token2>[A-Za-z0-9_.-]+)/_echo/ {",
           f"        proxy_pass {VULCAN_UPSTREAM};",
           _PROXY_COMMON,
           "    }",
           ""]

    svc_loc = (f"    location ~ ^/t/(?<echo_token>[A-Za-z0-9_.-]+)/{prefix}/ {{" if prefix
               else "    location ~ ^/t/(?<echo_token>[A-Za-z0-9_.-]+)(/|$) {")
    out += [
        "    # The service's own traffic. Identity is decided by the subrequest,",
        "    # never by what the client sent.",
        svc_loc,
        "        auth_request /_echo_authz;",
        "        auth_request_set $echo_viewer $upstream_http_x_echo_viewer;",
        "        auth_request_set $echo_manage $upstream_http_x_echo_can_manage;",
        "        auth_request_set $echo_slug   $upstream_http_x_echo_slug;",
        "",
        "        # Unconditional: a forged X-Echo-* from the browser dies here.",
        "        proxy_set_header X-Echo-Viewer     $echo_viewer;",
        "        proxy_set_header X-Echo-Can-Manage $echo_manage;",
        "        proxy_set_header X-Echo-Slug       $echo_slug;",
        "",
        "        error_page 401 = @echo_login;",
        "",
        "        # proxy_pass with no URI part forwards the URI VERBATIM, so without",
        "        # this the service receives /t/<token>/... and 404s every route",
        "        # (measured on loopback).",
        "        rewrite ^/t/[^/]+/?(.*)$ /$1 break;",
        f"        proxy_pass http://{upstream_host(slug, spec, port)}:{int(port)};",
        *([f"        proxy_bind {upstream_host(slug, spec, port)};"]
          if upstream_host(slug, spec, port) != _HOST_LOOPBACK else []),
        _PROXY_COMMON,
        "    }",
        "",
    ]
    if prefix:
        out += ["    # Everything else is the app's BUNDLE, still served by app_ui.",
                "    location / {",
                f"        proxy_pass {VULCAN_UPSTREAM};",
                _PROXY_COMMON,
                "    }",
                ""]
    out += [
        "    location = /_echo_authz {",
        "        internal;",
        f"        proxy_pass {VULCAN_UPSTREAM}/t/$echo_token/_echo/authz;",
        "        proxy_pass_request_body off;",
        '        proxy_set_header Content-Length "";',
        "        proxy_set_header Host $host;",
        "    }",
        "",
        "    location @echo_login {",
        f'        return 302 "{login}";',
        "    }",
        "",
        "    listen 443 ssl http2;",
        f"    ssl_certificate /etc/letsencrypt/live/{_cert_name(host)}/fullchain.pem;",
        f"    ssl_certificate_key /etc/letsencrypt/live/{_cert_name(host)}/privkey.pem;",
        "    include /etc/letsencrypt/options-ssl-nginx.conf;",
        "    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;",
        "}",
    ]
    return "\n".join(out)


def _cert_name(host: str) -> str:
    """The certbot lineage that covers this host: the wildcard's parent.

    ``<slug>.<apps_base_domain>`` is covered by the existing
    ``<apps_base_domain>`` wildcard lineage, so a service app needs no new
    certificate and no new DNS -- that is the whole reason the host template
    is a wildcard.
    """
    return host.split(".", 1)[1] if host.count(".") >= 2 else host


def render_managed_conf(current: str, region_body: str) -> str:
    """Replace ONLY the generated region; every other byte survives verbatim.

    The file is hand-maintained outside the markers and holds the wildcard
    app-host block, so losing any of it to a regeneration would be a far worse
    outage than the feature is worth. This is a surgical splice and the test
    for it compares the outside byte-for-byte.
    """
    block = (f"{REGION_BEGIN}\n{region_body.rstrip()}\n{REGION_END}\n"
             if region_body.strip() else f"{REGION_BEGIN}\n{REGION_END}\n")
    i = current.find(REGION_BEGIN)
    if i == -1:
        sep = "" if current.endswith("\n\n") else ("\n" if current.endswith("\n") else "\n\n")
        return current + sep + block
    j = current.find(REGION_END, i)
    if j == -1:                      # truncated region: refuse rather than guess
        raise ValueError(f"{NGINX_CONF}: {REGION_BEGIN!r} with no matching end marker")
    return current[:i] + block + current[j + len(REGION_END):].lstrip("\n")


def service_entries(org: str = "default") -> list[tuple[str, dict, int]]:
    """Every installed service app that has a port, in a stable order."""
    out = []
    for spec in org_apps.list_specs(org):
        if (spec.get("kind") or "") != "service" or not spec.get("port") or spec.get("_archived"):
            continue
        lo, hi = org_apps.SERVICE_PORT_RANGE
        try:
            port = int(spec["port"])
        except (TypeError, ValueError, OverflowError):
            port = 0
        if lo <= port <= hi:
            out.append((spec["slug"], spec, port))
        else:
            log.warning("app_service: %s has no usable port, left out", spec["slug"])
    return sorted(out, key=lambda e: e[0])


def _read_nginx_conf() -> str:
    try:
        return Path(NGINX_CONF).read_text()
    except (FileNotFoundError, PermissionError):
        return ""


def _write_nginx(body: str) -> None:
    r = _sudo(["/usr/bin/tee", NGINX_CONF], stdin=body)
    if r.returncode != 0:
        raise RuntimeError(f"could not write {NGINX_CONF}: {(r.stderr or '').strip()[:200]}")


def apply_nginx(org: str = "default", *, reload: bool = True) -> dict:
    """Regenerate the region, validate, and reload -- or put it all back.

    `nginx -t` validates the WHOLE config, so this fails closed on a
    pre-existing error elsewhere too. That is the right trade: refusing to
    reload when we cannot prove the config is good is never worse than
    reloading a broken one.
    """
    before = _read_nginx_conf()
    if not before:
        return {"ok": False, "reason": f"{NGINX_CONF} is missing or unreadable"}
    entries = []
    for slug, spec, port in service_entries(org):
        host = service_host(slug)
        if not host:
            log.warning("app_service: %s has no app host (NEO_APPS_HOST_TEMPLATE "
                        "unset?) — leaving it out of nginx", slug)
            continue
        entries.append((slug, spec, port, host))
    blocks = [nginx_server_block(slug, spec, port=port, host=host)
              for slug, spec, port, host in entries]
    after = render_managed_conf(before, "\n\n".join(blocks))
    names = [e[0] for e in entries]
    if after == before:
        return {"ok": True, "changed": False, "apps": names}

    _write_nginx(after)
    test = _sudo(["/usr/sbin/nginx", "-t"])
    if test.returncode != 0:
        _write_nginx(before)                       # the old bytes, exactly
        recheck = _sudo(["/usr/sbin/nginx", "-t"])
        log.error("app_service: nginx -t refused the generated conf; restored "
                  "(restore %s). stderr=%s",
                  "ok" if recheck.returncode == 0 else "ALSO FAILED",
                  (test.stderr or "").strip()[:500])
        return {"ok": False, "changed": False, "restored": True,
                "restore_ok": recheck.returncode == 0,
                "reason": (test.stderr or "nginx -t failed").strip()[:500]}
    if reload:
        r = _sudo(["/usr/bin/systemctl", "reload", "nginx"])
        if r.returncode != 0:
            return {"ok": False, "changed": True, "reloaded": False,
                    "reason": (r.stderr or "reload failed").strip()[:300]}
    return {"ok": True, "changed": True, "reloaded": reload, "apps": names}


if __name__ == "__main__":                    # pragma: no cover — an operator
    import argparse
    ap = argparse.ArgumentParser(description="lifecycle for a kind='service' app")
    ap.add_argument("slug")
    ap.add_argument("verb", choices=["install", "start", "stop", "restart",
                                     "remove", "status", "unit", "export", "image"])
    a = ap.parse_args()
    if a.verb == "unit":
        s = spec_for(a.slug)
        p = org_apps.service_port(a.slug) or org_apps.SERVICE_PORT_RANGE[0]
        print(egress_unit_text(a.slug, s, port=p))
        print(unit_text(a.slug, s, port=p, image=ensure_image(a.slug, s)))
    elif a.verb == "image":                    # re-resolve: picks up security updates
        img = ensure_image(a.slug, spec_for(a.slug), refresh=True)
        print(json.dumps({k: v for k, v in (img or {}).items() if k != "manifest"}, indent=2))
    elif a.verb == "export":
        print(export_files(a.slug))
    else:
        try:
            result = globals()[a.verb](a.slug)
        except (ServiceStillRunning, ValueError) as e:
            raise SystemExit(str(e)) from None
        print(json.dumps(result, indent=2, default=str))
        if result is False or (isinstance(result, dict) and result.get("ok") is False):
            raise SystemExit(1)
