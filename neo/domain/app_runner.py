"""Run an app's script in a sandbox, as the requester, with egress limited to
the app's own domains. The other half of app_automations.

THE BOUNDARY (why systemd, why these properties). This box has no bwrap or
docker; it has systemd, so a transient unit is the sandbox. Starting one needs
root: a web app that runs as root starts it itself (unit_argv below); one that
runs as the service user asks the root-owned launcher (neo.domain.app_launch),
which derives the same properties on its own. Change a property here and
tools/app_launcher_root.py must change with it; a test compares the two.

  * identity      --uid=<the dedicated apps user>, plus a TemporaryFileSystem
                  over the OS home dirs and InaccessiblePaths over Neo's env
                  file, credentials and databases: the script sees NONE of the
                  service user's files — not state.db, not the
                  cookie vaults, not the repo, not .env. Only the venv, the
                  harness and the browser bundle are bind-mounted back, read-only.
  * filesystem    ProtectSystem=strict, PrivateTmp, PrivateDevices; the run
                  dir is the one writable path.
  * network       IPAddressDeny=any except loopback; the ONLY way out is the
                  run's egress proxy (app_egress_proxy), which allows the
                  registrable domains from the app record — and the tunnel
                  host when the run drives the requester's paired device.
  * capabilities  none; NoNewPrivileges; a system-call filter.
  * limits        RuntimeMaxSec, MemoryMax, CPUQuota, TasksMax.
  * credentials   the requester's own grant for THIS app, copied into the run
                  dir (0600) and deleted by the harness once read. Never the
                  device owner's session, never Neo's env.
  * effects       none directly: the script returns cards; humans tap.

Every run is a row in app_runs (who, which version, which device, outcome).
"""
from __future__ import annotations

import json
import logging
import os
from neo.core import safe_files
from neo.core.config import setting
import ipaddress
import pwd
import re
import secrets
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("neo.app_runner")

from neo.core import paths as _paths
from neo.domain import app_run_cleanup
from neo.core.paths import deployed_repo as _deployed_repo, service_user as _service_user
REPO = _deployed_repo()
RUNS_ROOT = Path(setting("APP_RUNS", "") or _paths.runtime_dir("app-runs"))
# Where the sandbox sees Neo's own files (the harness, bootstraps, secrets).
# It exists only inside the unit's mount namespace.
IN_APP = "/opt/neo-app"  # install-path-ok: mount point inside the app sandbox's namespace, not on the host
# The OS home directories every sandbox masks with an empty tmpfs.
_OS_HOMES = ("/root", "/home")  # install-path-ok: fixed OS home dirs the sandbox masks, not an install path
# A DEDICATED user: even if a bind mount is ever wrong, the
# script owns nothing of the service user's. neo/install/install.sh creates it.
# When it is MISSING, a run is REFUSED: the old
# fallback ran app scripts as the service user, which can read the session
# secret in Neo's env file (or /proc/<pid>/environ) and mint a super-admin
# cookie. A script must never run as the user that serves Neo.
RUN_USER = _paths.apps_user()
FALLBACK_USER = _service_user()

NO_RUN_USER_ERROR = (
    "app scripts run only as the dedicated sandbox user {user!r}, and it does "
    "not exist on this box. Create it once as root by re-running "
    "neo/install/install.sh")


def run_user() -> tuple[str, bool]:
    """(user to run as, is_dedicated). Callers MUST refuse when not dedicated:
    the first element is then the service user, returned only so a message
    can name it."""
    try:
        pwd.getpwnam(RUN_USER)
    except KeyError:
        return FALLBACK_USER, False
    if RUN_USER in (FALLBACK_USER, "root"):
        return RUN_USER, False  # configured to the service user: not a sandbox
    return RUN_USER, True


def secret_hiding_props(repo: Path | None = None) -> list[str]:
    """Paths a sandboxed run must never read, plus /proc isolation.

    The sandbox masks the OS home dirs, but a deployment whose code, env file
    or data root lives elsewhere kept them readable. So name Neo's env file,
    credentials dir, databases and runtime data dirs explicitly. "-" = ignore
    a path that does not exist on this box. A path under an OS home is already
    gone and is never named; a path that CONTAINS something the run needs
    (its run dir, the venv, the browsers) is skipped rather than hiding it.
    ProtectProc/ProcSubset live HERE, not in the shared HARDENING: the service
    tier's private-network units refuse any /proc overmount
    (app_service._PROC_OVERMOUNT_KEYS)."""
    repo = Path(repo or REPO)
    cands = [_paths.env_file(), repo / ".env", _paths.creds_dir_at_import(),
             Path(_paths.state_db_path()), Path(_paths.storage_db_path()),
             _paths.workspace_base(), _paths.web_data_dir(), _paths.voice_dir(),
             _paths.jobs_dir()]
    keep = [Path(RUNS_ROOT), Path(PY_BIN).parent.parent, Path(BROWSERS), Path(HARNESS)]

    def _under(p: Path, root: Path) -> bool:
        return p == root or root in p.parents

    out: list[str] = []
    for c in cands:
        c = Path(c)
        if any(_under(c, Path(h)) for h in _OS_HOMES):
            continue
        if any(_under(k, c) for k in keep):
            continue
        if str(c) not in out:
            out.append(str(c))
    return [f"InaccessiblePaths=-{p}" for p in out] + [
        "ProtectProc=invisible", "ProcSubset=pid"]
PY_BIN = Path(_paths.venv_python())
HARNESS = REPO / "neo" / "domain" / "app_harness.py"
BROWSERS = Path(_paths.playwright_browsers_dir())
DEFAULT_TIMEOUT_S = int(setting("APP_RUN_TIMEOUT", "600"))

HARDENING = [
    "NoNewPrivileges=yes", "PrivateTmp=yes", "PrivateDevices=yes",
    # NOT ProtectHome=yes: it masks the OS home dirs with inaccessible mounts
    # that competed with the tmpfs+bind below — the venv path vanished and
    # every run died 203/EXEC. TemporaryFileSystem over each of
    # _OS_HOMES does the hiding; the binds re-expose only what we list.
    "ProtectSystem=strict",
    "ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectControlGroups=yes",
    "ProtectClock=yes", "ProtectHostname=yes", "ProtectKernelLogs=yes",
    "RestrictSUIDSGID=yes", "RestrictRealtime=yes", "LockPersonality=yes",
    "CapabilityBoundingSet=", "AmbientCapabilities=",
    "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
    "IPAddressDeny=any", "IPAddressAllow=127.0.0.0/8 ::1",
    "SystemCallFilter=@system-service", "SystemCallErrorNumber=EPERM",
    "MemoryMax=2G", "CPUQuota=200%", "TasksMax=512",
]


# Sockets IPAddressDeny does not cover. The first two would look up names on the
# internet for a script, past its proxy: a way to send data out. App runs only,
# not HARDENING, which engines and service apps share. Same list as
# tools/app_launcher_root.SOCKET_HIDES.
SOCKET_HIDES = (
    "/run/systemd/resolve", "/run/nscd", "/run/avahi-daemon", "/run/dbus",
    "/run/snapd.socket", "/run/snapd-snap.socket", "/run/systemd/journal",
    "/run/systemd/userdb", "/run/systemd/io.systemd.ManagedOOM", "/run/uuidd", "/run/user",
    "/run/docker.sock", "/run/containerd", "/run/podman", "/run/libvirt", "/run/cups",
    "/run/lxd-installer.socket",
)


# ONE LOOPBACK ADDRESS PER RUN. HARDENING says
# IPAddressAllow=127.0.0.0/8, which the cgroup filter reads as "every service
# on this box that listens on loopback": the web app on :8443, the turn and
# draft brokers, every service app's sidecar, the private-net relays. A script
# is meant to reach exactly one thing: its own egress proxy (and, on a
# device_browser run, its own CDP relay). So each one-shot run binds both on a
# fresh address in 127.88.0.0/16 (Linux answers on all of 127/8 with no
# configuration) and the unit may reach only that /32. Every Neo service binds
# 127.0.0.1 specifically, so 127.88.x.y:8443 is a refused connection, not the
# app. The SERVICE tier (app_service.py) keeps its own swap of this line.
SANDBOX_LOOPBACK_NET = ipaddress.ip_network("127.88.0.0/16")
_HOST_LOOPBACK = ipaddress.ip_address("127.0.0.1")


def sandbox_addr() -> str:
    """A fresh per-run loopback address inside SANDBOX_LOOPBACK_NET."""
    return f"127.88.{secrets.randbelow(256)}.{1 + secrets.randbelow(254)}"


def sandbox_net_props(proxy_url: str) -> list[str]:
    """HARDENING with the loopback allowance narrowed to the proxy's own /32.

    Fails CLOSED: a proxy that is not on a per-run sandbox address (e.g. a
    caller that forgot to pass host= and bound 127.0.0.1, where every service
    lives) raises instead of quietly re-opening loopback."""
    from urllib.parse import urlsplit
    host = urlsplit(proxy_url or "").hostname or ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError(f"sandbox proxy must be an IP literal, got {host!r}") from None
    if ip not in SANDBOX_LOOPBACK_NET or ip == _HOST_LOOPBACK:
        raise ValueError(
            f"sandbox proxy {ip} is not on a per-run sandbox address "
            f"({SANDBOX_LOOPBACK_NET}); bind EgressProxy(host=sandbox_addr())")
    return ([p for p in HARDENING if not p.startswith("IPAddressAllow=")]
            + [f"IPAddressAllow={ip}/32"])


@dataclass
class RunResult:
    ok: bool
    run_id: int | None
    run_dir: str
    status: str                       # ok | script_error | timeout | refused | infra
    result: Any = None
    cards: list = field(default_factory=list)
    log: list = field(default_factory=list)
    error: str | None = None
    denied_hosts: list = field(default_factory=list)
    screenshot: str | None = None


def _vm_session_health(vm, slug: str, profile: str | None, relay, status: str) -> list:
    """Per-connection session health on the VM. A run whose
    script reported ``needs_signin`` hands back the CONNECT_CARD payload as a
    card (``{"type": "connect", ...}``) so the turn surfaces a one-tap sign-in
    instead of waiting silently; a clean run that did not report stamps
    ``last_good`` for this connection + profile."""
    from neo.domain import vm_lease
    try:
        if relay.needs_signin:
            return [dict(relay.needs_signin, type="connect")]
        if status == "ok":
            vm_lease.note_session(vm.device_id, vm.requester, slug, profile, True)
    except Exception:  # noqa: BLE001 - health is advisory, never fails a run
        log.warning("app_runner: vm session health failed", exc_info=True)
    return []


def _vm_start_url(spec: dict, domains: set[str]) -> str | None:
    """Where a home-VM run opens its profile's first window when the script
    starts with something other than ``open``: the record's warm/login URL,
    else the root of its first declared domain."""
    for k in ("warm_url", "login_url"):
        u = str(spec.get(k) or "")
        if u.startswith(("https://", "http://")):
            return u
    named = sorted(d for d in domains if "." in d)
    return f"https://{named[0]}/" if named else None


_SERVER_PATH = re.compile(
    r"(?<![\w:/.-])/(?:var|opt|home|tmp|usr|etc|root|run|srv|mnt|proc|sys|dev)/[^\s'\"`<>,;:)\]}]*")


def without_paths(value, run_dir: str = "", *, texts: bool = True):
    """``value`` for somebody's browser: no path on this server in it.
    ``texts`` False: only the run's own directory goes, for data the script
    returned and that is not ours to rewrite."""
    if isinstance(value, dict):
        return {k: without_paths(v, run_dir, texts=texts) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [without_paths(v, run_dir, texts=texts) for v in value]
    if not isinstance(value, str):
        return value
    if run_dir and len(run_dir) > 1:
        value = value.replace(str(run_dir), "(run folder)")
    return _SERVER_PATH.sub("(a file on the server)", value) if texts else value


def public_result(res: "RunResult") -> dict:
    """What a run answers to a browser or an agent."""
    d = str(res.run_dir or "")
    return {"ok": res.ok, "status": res.status, "run_id": res.run_id,
            "result": without_paths(res.result, d, texts=False),
            "cards": without_paths(res.cards, d, texts=False),
            "log": without_paths(res.log[-200:], d), "error": without_paths(res.error, d),
            "egress_denied": res.denied_hosts, "screenshot": bool(res.screenshot)}


def egress_domains(spec: dict, extra: list[str] | None = None) -> set[str]:
    from neo.domain import app_egress_proxy as pxy
    out: set[str] = set()
    for k in ("login_url", "warm_url", "api_base_url", "validate_endpoint", "api_docs"):
        v = spec.get(k)
        if v:
            from urllib.parse import urlparse
            h = (urlparse(str(v)).hostname or "").lower()
            if h:
                out.add(pxy.registrable(h))
    for d in (spec.get("egress_domains") or []):
        out.add(pxy.registrable(str(d)))
    for d in (extra or []):
        out.add(pxy.registrable(str(d)))
    return {d for d in out if d}


def unit_argv(*, run_dir: Path, unit: str, proxy_url: str, kind: str,
              timeout_s: int = DEFAULT_TIMEOUT_S, user: str = RUN_USER,
              py: Path = PY_BIN, harness: Path = HARNESS, browsers: Path = BROWSERS,
              venv: Path | None = None) -> list[str]:
    """The systemd-run command line. Pure, so tests can pin every property."""
    venv = venv or py.parent.parent
    props = sandbox_net_props(proxy_url) + secret_hiding_props() + [
        *[f"InaccessiblePaths=-{p}" for p in SOCKET_HIDES],
        f"RuntimeMaxSec={int(timeout_s)}",
        # Hide everything under the OS home dirs, then bind back only what the
        # harness needs. TemporaryFileSystem + Bind*Paths is the documented
        # combination for exactly this ("hide, then re-expose"). NOT ":ro":
        # systemd has to create the bind mount points inside the tmpfs, and a
        # read-only tmpfs made every bind fail → 203/EXEC on the first real
        # run. An empty private tmpfs the script can scribble in
        # is fine; it still sees nothing of ours.
        *[f"TemporaryFileSystem={h}" for h in _OS_HOMES],
        f"BindReadOnlyPaths={venv}",
        f"BindReadOnlyPaths={harness}:{IN_APP}/harness.py",
        f"BindReadOnlyPaths={browsers}",
        f"BindPaths={run_dir}",
        f"WorkingDirectory={run_dir}",
        f"Environment=ECHO_APP_RUN_DIR={run_dir}",
        f"Environment=HOME={run_dir}",
        f"Environment=PLAYWRIGHT_BROWSERS_PATH={browsers}",
        f"Environment=HTTP_PROXY={proxy_url}", f"Environment=HTTPS_PROXY={proxy_url}",
        f"Environment=http_proxy={proxy_url}", f"Environment=https_proxy={proxy_url}",
        "Environment=NO_PROXY=127.0.0.1,localhost",
        f"Environment=ECHO_APP_KIND={kind}",
    ]
    argv = ["systemd-run", "--unit", unit, "--description", f"Neo app run {unit}",
            "--wait", "--collect", "--quiet", "--pipe", f"--uid={user}", f"--gid={user}"]
    for p in props:
        argv += ["-p", p]
    argv += [str(py), f"{IN_APP}/harness.py"]
    return argv


def _identity_for(requester: str | None, slug: str, spec: dict, task_number: int | None,
                  *, require_own: bool = False) -> dict:
    """The requester's OWN grant for this app, via the one credential choke
    point. Nothing else is ever handed to a script.

    ``require_own`` (app ACTIONS): only the requester's own personal grant
    counts — an org-shared token would make the change in someone else's name."""
    out: dict = {"requester": requester}
    try:
        from neo.core import connections
        from neo.domain import org_apps
        why = None if require_own else org_apps.borrowed_key_refusal(slug)
        if why:
            out["deny_reason"] = why
            return out
        g = connections.credentials_for(requester, slug, action="app_run", task_number=task_number)
    except Exception as e:  # noqa: BLE001
        log.info("app_runner: no credential grant for %s/%s: %s", requester, slug, e)
        return out
    if not getattr(g, "available", False) or not g.token_path:
        out["deny_reason"] = getattr(g, "deny_reason", None)
        return out
    if require_own and getattr(g, "source", None) != "own":
        out["deny_reason"] = "not your own connection"
        return out
    try:
        raw = Path(g.token_path).read_text()
    except OSError:
        return out
    try:
        data = json.loads(raw)
    except ValueError:
        out["secret"] = raw.strip()
        return out
    if isinstance(data, dict):
        # kind="oauth" records that opted in get a refreshed token, never a
        # stale one (None = the provider refused the refresh: reconnect).
        from neo.domain import app_auth  # noqa: WPS433
        data = app_auth.fresh_blob(slug, g.token_path, data=data,
                                   spec=spec if isinstance(spec, dict) and spec else None)
        if data is None:
            out["deny_reason"] = "reconnect needed"
            return out
    if isinstance(data, list):
        out["cookies"] = data
    elif isinstance(data, dict):
        if isinstance(data.get("cookies"), list):
            out["cookies"] = data["cookies"]
        for k in ("api_key", "token", "access_token", "key", "secret"):
            if isinstance(data.get(k), str):
                out["secret"] = data[k]
                break
    return out


def device_browser(requester: str | None, slug: str, spec: dict,
                   device_id: str | None = None,
                   pinned_wait_secs: float | None = None,
                   waited: dict | None = None) -> dict | None:
    """The CDP endpoint of the Chrome on the requester's OWN machine, for an
    app holding the ``device_browser`` entitlement — or None.

    Some sites cannot be read from this server at all: some answer
    it with a Cloudflare 403 for Playwright and for curl alike, an
    IP-level block no credential fixes (verified, again
    on a later try). A sandbox that launches Chromium HERE can store such an
    app's walker and never run it. So the sandbox connects to the browser on
    the requester's device instead — same routing as
    ``social_browser.open_bridge``: their own device gives their real Chrome
    profile, a device merely SHARED with them gives an isolated context
    seeded with their own saved session and nothing of the owner's.

    WHICH machine is the app's own setting, not a dispatch-time guess:
    ``device_id`` (a per-run override) falls back to the record's ``device``
    field. A browser_session app's signed-in session lives in exactly one
    Chrome profile, so with two paired Macs "whichever heartbeated last" is a
    coin flip — one run is signed in and the next comes back "not signed in". Pinned and unavailable REFUSES; it never falls through to
    another box.

    A PINNED device that is merely QUIET (macOS napped its heartbeat timer)
    is waited for, up to ``devices.PINNED_WAIT_SECS`` (``pinned_wait_secs``
    overrides; 0 turns it off), exactly as ``social_browser.open_bridge``
    does — a pinned run has nowhere else to go, so a short wait beats a
    refusal. An unpinned run never waits. This BLOCKS: every caller of
    ``run()`` is off the web app's event loop (apps_run: asyncio.to_thread;
    app_ui actions: run_in_threadpool; voice hooks: a worker thread;
    automations: the cron CLI). ``waited`` (out-param) gets ``{"secs": N}``
    so the refusal can say how long it waited.

    Resolving the WS endpoint means asking the tunnel, so this doubles as the
    liveness probe: a device that has stopped publishing a bridge returns
    None and the run is refused with the reason, rather than silently
    scraping from the wrong IP.
    """
    if setting("APP_NO_DEVICE"):
        return None
    try:
        from neo.core import devices as _dv
        from neo.domain import social_browser as _sb
        ref = pinned_device(spec, device_id)
        if ref is None:
            rt = _dv.runtime_for(requester, device_id=None)
        else:
            wait = (_dv.PINNED_WAIT_SECS if pinned_wait_secs is None
                    else max(0.0, float(pinned_wait_secs)))
            t0 = time.monotonic()
            try:
                rt = _dv.runtime_for(requester, device_id=ref, wait_secs=wait)
            finally:
                if waited is not None:
                    waited["secs"] = time.monotonic() - t0
        if not rt or not rt.get("cdp_url"):
            return None
        # The device gate's bearer (0.8.0+ app; {} for an older one). It stays
        # in this process: BridgeRelay adds it upstream, run.json never sees it.
        hdrs = _dv.cdp_headers(rt["cdp_url"], rt.get("device_id"))
        ws = (_sb._bridge_ws_endpoint(rt["cdp_url"], hdrs) if hdrs
              else _sb._bridge_ws_endpoint(rt["cdp_url"]))
        if not ws:
            return None
    except Exception:  # noqa: BLE001 — no registry / no bridge = no device
        log.warning("app_runner: device lookup failed for %s", requester, exc_info=True)
        return None
    from urllib.parse import urlparse
    return {"ws": ws, "host": (urlparse(rt["cdp_url"]).hostname or "").lower(),
            "is_owner": bool(rt.get("is_owner")), "label": rt.get("label"),
            "device_id": rt.get("device_id"), "pinned": bool(rt.get("pinned")),
            "headers": hdrs}


def pinned_device(spec: dict, device_id: str | None = None) -> str | None:
    """The device this app is tied to: an explicit per-run choice, else the
    record's own ``device``. None = no pin, pick the freshest live box."""
    ref = (device_id or "").strip() or str((spec or {}).get("device") or "").strip()
    return ref or None


def _no_device_error(slug: str, requester: str | None, ref: str | None,
                     waited_secs: float = 0.0) -> str:
    """Why a device_browser run could not start, in the words of the fix.

    A pinned app that refuses must say WHICH machine it wanted and what is
    wrong with it, because "no paired device is publishing a browser" sent
    someone to start a bridge that was already running on the other Mac.
    """
    if not ref:
        return (f"'{slug}' runs in the browser on your own machine (its site "
                "blocks this server), and no paired device is publishing one "
                "right now — open the Neo desktop app and start the bridge, "
                "then run it again")
    try:
        from neo.core import devices as _dv
        d = _dv.find_device(requester, ref)
    except Exception:  # noqa: BLE001
        d = None
    if d is None:
        return (f"'{slug}' is pinned to device {ref!r}, which is not one of "
                "yours — check the name, or clear the pin with "
                f"org_apps.update_app({slug!r}, {{'device': None}}, actor=<owner>)")
    label = d.get("label") or ref
    why = d.get("bridge_error") or ("the app is not running" if not d.get("online")
                                    else "its bridge is not publishing a browser")
    w = int(round(waited_secs or 0))
    waited_txt = (f" (waited {w}s for it to check in)" if w > 0
                  else " (did not wait)")
    return (f"'{slug}' runs on {label} and {why} right now{waited_txt}. It is pinned to "
            "that machine because its signed-in session lives there, so it "
            "will not run anywhere else — start the Neo desktop app on "
            f"{label} and run it again.")


def write_private(path: Path, data: str | bytes) -> None:
    """Create ``path`` readable by its owner only, from the first byte."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        os.fchmod(fd, 0o600)
        f.write(data.encode() if isinstance(data, str) else data)


_tightened: set[str] = set()


def make_run_dir(run_dir: Path) -> None:
    """``run_dir`` and its scratch/, for their owner only: a run holds the
    requester's data and the address of their live browser. Once per process,
    directories left by earlier versions are closed to other users too."""
    root = run_dir.parent
    root.mkdir(parents=True, exist_ok=True)
    if str(root) not in _tightened:
        _tightened.add(str(root))
        app_run_cleanup.close_all(root)
    for d in (run_dir, run_dir / "scratch"):
        d.mkdir(mode=0o700, exist_ok=True)


def stage_files(run_dir: Path, files: list[str] | None, user: str) -> list[str]:
    """Copy the approved files into the run's own ``files/`` directory and
    return their names.

    This is the whole of the "give a script a file" capability, and it is
    deliberately generic: the harness hands the script a PATH, the script
    feeds that path to whatever file input the site has. Nothing here knows
    about receipts or any one site — the same primitive covers an
    Apple Developer upload and the next portal after it.

    A run sees only the files staged for THAT run: the sandbox has no repo,
    no home and no attachments directory, so a name is not a path the script
    can wander off from.
    """
    names: list[str] = []
    if not files:
        return names
    fdir = run_dir / "files"
    fdir.mkdir(mode=0o700, exist_ok=True)
    for src in files:
        sp = Path(src)
        try:
            fh = safe_files.open_read(sp)  # a turn may have made it a link since
        except OSError:
            raise FileNotFoundError(f"no such file to hand the app: {src}") from None
        dest = fdir / sp.name
        write_private(dest, b"")
        with fh, open(dest, "wb") as out:
            shutil.copyfileobj(fh, out)
        names.append(sp.name)
    try:
        pw_ent = pwd.getpwnam(user)
        os.chown(fdir, pw_ent.pw_uid, pw_ent.pw_gid)
        for n in names:
            os.chown(fdir / n, pw_ent.pw_uid, pw_ent.pw_gid)
    except (KeyError, PermissionError, OSError):
        pass
    return names


def _live_start(requester: str | None, slug: str, task_number: int | None,
                bridge: dict | None, vm: Any, browser: bool = True) -> str | None:
    """List this run in the pane's surfaces index while it runs.
    A device run snapshots the Chrome's page targets first, so every tab and
    popup it opens can be told apart from the person's own. Never fails a
    run: the index is a view."""
    try:
        from neo.domain import app_live_runs as live
        if bridge:
            base = live.page_targets(bridge.get("ws"), bridge.get("headers"))
            return live.start(requester=requester, slug=slug, task=task_number,
                              kind="device", device_id=bridge.get("device_id"),
                              label=bridge.get("label"), ws=bridge.get("ws"),
                              headers=bridge.get("headers"),
                              baseline=(None if base is None
                                        else [str(t.get("targetId")) for t in base]))
        if vm is not None:
            return live.start(requester=requester, slug=slug, task=task_number, kind="vm",
                              device_id=getattr(vm, "device_id", None),
                              label=getattr(vm, "label", None))
        if browser:
            return live.start(requester=requester, slug=slug, task=task_number,
                              kind="server", label="Neo cloud (sandbox)")
    except Exception:  # noqa: BLE001
        log.warning("app_runner: live-run registration failed", exc_info=True)
    return None


def _live_end(run_id: str | None) -> None:
    try:
        from neo.domain import app_live_runs as live
        live.end(run_id)
    except Exception:  # noqa: BLE001
        log.warning("app_runner: live-run end failed", exc_info=True)


def run(slug: str, *, requester: str | None, task_number: int | None = None,
        params: dict | None = None, device_host: str | None = None,
        device_id: str | None = None, files: list[str] | None = None,
        timeout_s: int = DEFAULT_TIMEOUT_S, launcher=None,
        entry: str | None = None, credential_slug: str | None = None,
        approved_code: str | None = None) -> RunResult:
    """Execute the app's stored script once. `launcher` is injectable for tests
    (defaults to subprocess.run of the systemd-run argv).

    ``entry`` calls that function of the script instead of ``run`` (an app
    ACTION, neo.domain.app_actions). ``credential_slug`` hands the script the
    requester's OWN credential for that connection instead of the app's own,
    and lets the run reach that connection's domains.

    ``approved_code`` is app_automations.code_digest of what a person said yes
    to: exactly that runs, or nothing. Without it, an app that a turn changed
    does not run until the change is approved.

    A person with a pinned release (neo.domain.app_pins) gets that release's
    record and script, or a refusal; what a turn changed since is not in it."""
    from neo.domain import app_automations as store
    from neo.domain import app_egress_proxy as pxy
    from neo.domain import app_pins, browser_stealth
    from neo.domain import org_apps

    canon = (requester or "").strip().lower() or None
    stamp = org_apps.record_stamp(slug)
    try:
        spec, auto, pin = app_pins.effective(slug, canon)
    except app_pins.PinBroken as e:
        return RunResult(False, None, "", "refused", error=str(e))
    if spec is None:
        return RunResult(False, None, "", "refused", error=f"no app '{slug}'")
    if org_apps.is_archived(slug):
        return RunResult(False, None, "", "refused",
                         error=f"'{slug}' is archived, so it did not run. Its owner can restore it.")
    if not auto:
        return RunResult(False, None, "", "refused", error=f"'{slug}' has no script")
    waiting = org_apps.borrowed_key_refusal(slug)
    if waiting:
        return RunResult(False, None, "", "refused", error=waiting)
    # Asked after the read, so a change that lands in between is seen.
    if approved_code is not None:
        if store.code_digest(slug, spec, auto["source"], auto["kind"]) != approved_code:
            return RunResult(False, None, "", "refused",
                             error=f"'{slug}' was changed after the yes, so it did not run")
    elif pin is None and org_apps.unapproved(slug):
        return RunResult(False, None, "", "refused", error=str(org_apps.Unapproved(slug)))
    if canon and not org_apps.can_view(slug, canon):
        return RunResult(False, None, "", "refused",
                         error=(f"'{slug}' is not shared with {canon}. Ask its owner "
                                "with an access request (neo/core/cards/access_request.md) "
                                "instead of switching logins."))

    # --- entitlements -----------------------------------------------------
    # Declared on the record AND granted by a human, or the capability is
    # simply not there. Both refusals say which half is missing, because
    # "not allowed" with no next step is the failure mode that makes people
    # reach for an ad-hoc field instead.
    granted = org_apps.granted_permissions(slug)
    if pin is not None:                 # allowed today AND asked for by that version
        granted = granted & set(org_apps.declared_permissions(slug, spec))
    pending = org_apps.pending_permissions(slug, spec)
    bridge = None
    if "device_browser" in granted:
        waited: dict = {"secs": 0.0}
        bridge = device_browser(canon, slug, spec, device_id=device_id,
                                waited=waited)
        if not bridge:
            return RunResult(False, None, "", "refused", error=_no_device_error(
                slug, canon, pinned_device(spec, device_id), waited["secs"]))
    elif "device_browser" in pending:
        return RunResult(False, None, "", "refused", error=(
            f"'{slug}' asks to run in the browser on your own machine and "
            "that permission has not been approved yet — approve it with "
            f"org_apps.grant_permission({slug!r}, 'device_browser', "
            "actor=<owner>)"))
    if files and "files" not in granted:
        return RunResult(False, None, "", "refused", error=(
            f"'{slug}' was handed {len(files)} file(s) but does not hold the "
            "'files' permission — add 'files' to its record's permissions and "
            "approve it, so what the app may be given is something you said "
            "yes to"))
    # The person's own signed-in browser can send as them, and a turn may have
    # written this script: it needs their yes for exactly this text.
    on_site = None
    if bridge or "home_vm" in granted:
        from neo.core.paths import state_db_path
        from neo.core.storage import Store
        from neo.domain import browser_rule as _rule

        def _may(exact: bool) -> str | None:
            asks = Store.system(Path(state_db_path()), reason="the owner's own yes to this app run")
            return _rule.app_may_run(asks, canon, task_number, slug, spec, auto,
                                     entry=entry, params=params, files=files, exact=exact)
        # In the home VM nobody sees which site is open, so what this run is
        # handed is always part of the question.
        no = _may("home_vm" in granted)
        if no:
            return RunResult(False, None, "", "refused", error=no)

        def on_site(_site: str) -> str | None:
            return _may(True)
    # --- the broker lease (ONE browser path) --------------------
    # Every browser this run drives is driven under a lease: no device or VM
    # run without a task (its tabs must belong to a thread the pane shows),
    # and no second SCRIPT on a site whose last script failed within the hour.
    # FAIL CLOSED BEFORE the lease: with no dedicated sandbox user the
    # run is refused anyway, so it must not take (or be refused) a browser
    # lease first. _run_leased repeats the check for its own callers.
    if not run_user()[1]:
        log.error("app_runner: refusing %s — sandbox user %r missing", slug, RUN_USER)
        return RunResult(False, None, "", "refused",
                         error=NO_RUN_USER_ERROR.format(user=RUN_USER))
    # Same reason, same place: no way to start the sandbox means no lease, no
    # credential, no run directory.
    from neo.domain import app_launch as _al
    cannot = None if launcher else _al.problem()
    if cannot:
        return RunResult(False, None, "", "refused", error=cannot)
    from neo.domain import browser_broker as _bb
    _surface = ("device" if bridge else "vm" if "home_vm" in granted
                else "server" if (auto.get("kind") or "playwright-python") == "playwright-python"
                else None)
    blease = None
    if _surface:
        # Neo's own address comes from its settings. Not knowing it means not
        # being able to keep the script off Neo, so nothing is started.
        from neo.core import org_config
        if not org_config.readable():
            return RunResult(False, None, "", "refused", error=(
                f"'{slug}': Neo's settings cannot be read right now, so the script was not "
                "started. Try again in a minute."))
        try:
            blease = _bb.acquire(task=task_number, requester=canon, surface=_surface,
                                 kind="script", slug=slug,
                                 device_id=(bridge or {}).get("device_id"),
                                 site=_site_for(spec, slug))
        except _bb.Refused as e:
            return RunResult(False, None, "", "refused", error=f"'{slug}': {e}")
    res: RunResult | None = None
    try:
        res = _run_leased(slug, spec=spec, auto=auto, canon=canon, granted=granted,
                          pending=pending, bridge=bridge, blease=blease,
                          task_number=task_number, params=params,
                          device_host=device_host, device_id=device_id, files=files,
                          timeout_s=timeout_s, launcher=launcher, entry=entry,
                          credential_slug=credential_slug, stamp=stamp,
                          on_site=on_site)
        return res
    finally:
        if blease:
            _finish_lease(blease, bridge, res.status if res is not None else "infra")


MAX_RESULT_DEPTH = 100


def _parse_result(raw: str) -> tuple[dict, str | None]:
    """(result.json as a dict, what is wrong with it). The script can write that
    file itself, so nothing about its shape is taken for granted. Text that is
    not JSON counts as no result: a run cut short can leave half a file."""
    try:
        payload = json.loads(raw)
    except RecursionError:
        return {}, "the script's result is nested too deeply"
    except ValueError:
        return {}, None
    if not isinstance(payload, dict):
        return {}, "the script's result file is not an object"
    for key in ("cards", "log"):
        if not isinstance(payload.get(key) or [], list):
            return {}, f"the script's result file has a bad {key!r}: not a list"
    if not all(isinstance(c, dict) for c in payload.get("cards") or []):
        return {}, "the script's result file has a bad 'cards': not all are objects"
    level: list = [payload]
    for _ in range(MAX_RESULT_DEPTH):
        level = [v for x in level for v in (x.values() if isinstance(x, dict) else x)
                 if isinstance(v, (dict, list))]
        if not level:
            return payload, None
    return {}, "the script's result is nested too deeply"


def _site_for(spec: dict, slug: str) -> str:
    """The site a script-failure block keys on: the record's login/warm URL
    host, else its first egress domain, else the slug."""
    from neo.domain import browser_broker as _bb
    for k in ("login_url", "warm_url", "api_base_url"):
        if spec.get(k):
            s = _bb.site_of(str(spec[k]))
            if s:
                return s
    for d in spec.get("egress_domains") or []:
        if d:
            return _bb.site_of(str(d))
    return slug


def _finish_lease(blease: dict, bridge: dict | None, status: str) -> None:
    """Record the script's outcome on its site, end the lease, and close every
    tab it left open (bar ones a human touched or kept for review)."""
    from neo.domain import browser_broker as _bb
    try:
        if status in ("ok", "script_error", "timeout"):
            _bb.record_script_result(blease["id"], status == "ok", status)
        leftover = _bb.release(blease["id"], status)
        ids = [t["id"] for t in leftover]
        shut: list[str] = []
        if ids and bridge and bridge.get("ws"):
            # One on Neo's own page whose close fails stays on record there
            # (browser_broker.neo_tabs_open) and blocks key cards until it is gone.
            shut = _bb.close_targets(bridge["ws"], bridge.get("headers"), ids)
        for tid in ids:
            _bb.tab_closed(tid, "lease_end", gone=tid in shut)
    except Exception:  # noqa: BLE001 — never mask the run's own result
        log.warning("app_runner: lease finish failed", exc_info=True)


def _run_leased(slug: str, *, spec: dict, auto: dict, canon: str | None, granted,
                pending, bridge, blease, task_number, params, device_host, device_id,
                files, timeout_s, launcher, entry, credential_slug,
                stamp, on_site=None) -> RunResult:
    from neo.domain import app_automations as store
    from neo.domain import app_egress_proxy as pxy
    from neo.domain import app_launch as _al
    from neo.domain import browser_broker as _bb
    from neo.domain import browser_stealth
    from neo.domain import org_apps
    vm = None
    vm_prof = None   # the record's Chromium profile on the VM (vm_profiles)
    turn = None      # the run's vm_lease.ConnectionTurn
    if "home_vm" in granted:
        from neo.domain import home_vm as _hvm
        vm, why = _hvm.for_run(canon, spec, device_id=device_id,
                               task_number=task_number)
        if vm is None:
            return RunResult(False, None, "", "refused",
                             error=f"'{slug}' cannot reach its home VM: {why}")
        from neo.domain import vm_profiles as _vmp
        try:
            vm_prof = _vmp.run_profile(spec)
        except ValueError as e:
            return RunResult(False, None, "", "refused",
                             error=f"'{slug}' has a bad vm_profile: {e}")
        # Take a turn on the VM. A live thread or the human's pane
        # goes first; this run waits in the same fair queue (bounded) instead
        # of being refused or colliding with them, and yields at step
        # boundaries for as long as it runs (VmRelay calls turn.step()).
        from neo.core.config import setting as _setting
        from neo.domain import vm_lease as _vml
        turn = _vml.ConnectionTurn(vm.device_id, vm.requester, slug, task=task_number,
                                   why=f"background run of {slug}",
                                   max_hold=float(timeout_s) + 120)
        try:
            turn.begin(float(_setting("VM_CONN_WAIT_SECS", "") or _vml.CONN_WAIT_SECS))
        except _vml.LeaseBusy as e:
            return RunResult(False, None, "", "refused", error=(
                f"'{slug}' waited for its turn on the home VM and it is still {e}. "
                "Its place in the queue holds for "
                f"{_vml.QUEUE_GRACE_SECS}s; run it again to keep waiting"))
    elif "home_vm" in pending:
        return RunResult(False, None, "", "refused", error=(
            f"'{slug}' asks to use the browser in the VM on your own Mac and "
            "that permission has not been approved yet — approve it with "
            f"org_apps.grant_permission({slug!r}, 'home_vm', actor=<owner>)"))
    user, dedicated = run_user()
    if not dedicated:
        # FAIL CLOSED: never run an app script as the service user.
        log.error("app_runner: refusing %s — sandbox user %r missing", slug, RUN_USER)
        if turn is not None:
            try:
                turn.end()
            except Exception:  # noqa: BLE001
                pass
        return RunResult(False, None, "", "refused",
                         error=NO_RUN_USER_ERROR.format(user=RUN_USER))
    idp = held = rec = None
    finished = False
    try:
        run_id = str(uuid.uuid4())[:8]
        run_dir = RUNS_ROOT / f"{slug}-{int(time.time())}-{run_id}"
        via_launcher = launcher is None and _al.needed()
        unit = f"neo-app-{slug}-{run_id}"
        make_run_dir(run_dir)
        held = app_run_cleanup.hold(run_dir)
        write_private(run_dir / "script.py", auto["source"])
        cred_slug = credential_slug or slug
        cred_spec = (org_apps.get_spec(cred_slug) or {}) if credential_slug else spec
        if credential_slug and org_apps.unapproved(cred_slug):
            return RunResult(False, None, "", "refused", error=str(org_apps.Unapproved(cred_slug)))
        identity = _identity_for(canon, cred_slug, cred_spec, task_number,
                                 require_own=bool(credential_slug))
        idp = run_dir / "identity.json"
        write_private(idp, json.dumps(identity))
        staged = stage_files(run_dir, files, user)
        # The device's own browser address is never the script's to reach: Neo
        # dials it (BridgeRelay), the script gets the relay. On the list, a quick
        # tunnel opened all of trycloudflare.com, and a desktop app before 0.8.0
        # (no token) its whole browser, past the policy. ``never`` holds that
        # even when the record or an approved device_host covers the same site.
        off_limits = {bridge["host"]} if bridge else set()
        domains = egress_domains(spec, [device_host] if device_host else None)
        if credential_slug:
            domains |= egress_domains(cred_spec)
        try:
            rec = store.record_run(slug, version=auto.get("version"), requester=canon,
                                   task_number=task_number,
                                   device=((bridge or {}).get("label")
                                           or (vm.label if vm else None) or device_host),
                                   status="running", run_dir=str(run_dir), stamp=stamp)
        except store.AppGone as e:
            return RunResult(False, None, str(run_dir), "refused", error=str(e))
        try:
            pw_uid = pwd.getpwnam(user)
            for p in (run_dir, run_dir / "scratch", run_dir / "script.py", idp):
                os.chown(p, pw_uid.pw_uid, pw_uid.pw_gid)
        except (KeyError, PermissionError, OSError):
            pass  # not root (tests/staging): the run dir is already ours

        status, error, denied = "ok", None, []
        net_addr = sandbox_addr()
        from neo.domain import app_reads as _reads
        from neo.domain import home_vm as _hvm
        with pxy.EgressProxy(domains, host=net_addr, never=off_limits) as proxy, \
                pxy.BridgeRelay(bridge["ws"] if bridge else None, host=net_addr,
                                headers=(bridge or {}).get("headers"),
                                policy_factory=((lambda: _bb.CdpPolicy(
                                    blease["id"], bridge.get("device_id"),
                                    on_send_site=on_site, files_dir=run_dir))
                                    if (bridge and blease) else None)) as relay, \
                _hvm.VmRelay(vm, host=net_addr, domains=domains,
                             requester=canon, app=slug,
                             profile=vm_prof,
                             start_url=_vm_start_url(spec, domains) if vm_prof else None,
                             turn=turn) as vm_relay, \
                _reads.ReadDoor(None if cred_slug != slug     # its sites were not in the yes
                                or not egress_domains(spec, [device_host] if device_host else None)
                                <= egress_domains(spec)
                                else _reads.reader_for(slug, spec, auto, canon),
                                host=net_addr) as read_door:
            if bridge and not relay.url:
                store.finish_run(rec, status="infra", summary="the broker relay did not start")
                finished = True
                return RunResult(False, rec, str(run_dir), "infra",
                                 error="the broker relay did not start; the device "
                                       "socket is never handed to the sandbox")
            write_private(run_dir / "run.json", json.dumps({
                "slug": slug, "spec": {k: v for k, v in spec.items() if k not in ("rules",)},
                "params": params or {}, "proxy": proxy.url, "kind": auto.get("kind"),
                "entry": entry or "run",
                "domains": sorted(domains), "requester": canon, "task_number": task_number,
                # The device's CDP url is a capability, not a secret of the app's:
                # it reaches a human's live browser, so it rides in run.json (0600,
                # in a 0700 directory) and never into the app record. What
                # the sandbox is handed is the RELAY's loopback address, because
                # Playwright's CDP websocket ignores HTTP_PROXY and the tunnel is
                # therefore unreachable from inside (see pxy.BridgeRelay).
                # ONLY the relay's url. The device's own socket
                # never reaches the sandbox, even when the relay failed.
                "bridge": ({"ws": relay.url,
                            "is_owner": bridge["is_owner"],
                            "label": bridge["label"]} if bridge else None),
                "files": staged,
                # The home VM (home_vm entitlement): a loopback door with fixed
                # verbs. No device id, no terminal, no model key cross over.
                "vm": ({"url": vm_relay.url, "label": vm.label} if vm else None),
                # Declared, granted reads of the person's other connections.
                "reads": ({"url": read_door.url} if read_door.url else None),
                # Desktop-Chrome values for the SERVER browser, when the record asks
                # for them. They travel as data because the sandbox cannot import
                # this repo (app_harness.py is the only file bind-mounted in), and
                # are omitted on a bridge run: that browser is a person's own
                # Chrome, which already reports its true values.
                "stealth": (browser_stealth.payload()
                            if (not bridge and browser_stealth.wanted(spec)) else None),
            }))
            try:
                os.chown(run_dir / "run.json", pwd.getpwnam(user).pw_uid, pwd.getpwnam(user).pw_gid)
            except (KeyError, PermissionError, OSError):
                pass
            argv = unit_argv(run_dir=run_dir, unit=unit, proxy_url=proxy.url,
                             kind=auto.get("kind") or "playwright-python", timeout_s=timeout_s,
                             user=user)
            if via_launcher:
                launch = lambda _a: _al.launch(  # noqa: E731
                    run_dir, timeout_s=timeout_s, proxy_url=proxy.url)
            else:
                launch = launcher or (lambda a: _al.run_capped(
                    a, timeout=timeout_s + 60))
            live_id = _live_start(canon, slug, task_number, bridge, vm,
                                  browser=(auto.get("kind") or "playwright-python")
                                  == "playwright-python")
            try:
                r = launch(argv)
                rc = getattr(r, "returncode", 1)
                stderr = (getattr(r, "stderr", "") or "")[-2000:]
            except subprocess.TimeoutExpired:
                rc, stderr = 124, "timed out"
            finally:
                _live_end(live_id)
            denied = proxy.denied
        payload: dict = {}
        bad = None
        try:
            raw = _al.read_result(run_dir / "result.json")
        except _al.ResultTooBig as e:
            raw, bad = None, str(e)
        if raw is not None:
            payload, bad = _parse_result(raw)
        refused = _al.refusal(rc, stderr) if via_launcher else None
        if refused:
            status, error = "refused", refused
        elif bad:
            status, error = "script_error", bad
        elif rc == 124 or "timeout" in stderr.lower():
            status, error = "timeout", f"the script exceeded {timeout_s}s"
        elif not payload:
            # The unit died before the harness could write anything: say what
            # systemd said (203/EXEC, 226/NAMESPACE, …) instead of "no result".
            # The launcher already put that in stderr.
            j = ""
            try:
                if not via_launcher:
                    j = subprocess.run(["journalctl", "-u", unit, "--no-pager", "-o", "cat",
                                        "-n", "12"], capture_output=True, text=True,
                                       timeout=20).stdout.strip()
            except Exception:  # noqa: BLE001
                pass
            status, error = "infra", f"no result.json (rc={rc}): {stderr} {j}"[:1500]
        elif not payload.get("ok"):
            status, error = "script_error", payload.get("error")
            if error is not None:  # text the database can store
                error = str(error).encode("utf-8", "replace").decode()
        cards = list(payload.get("cards") or [])
        if vm is not None:
            cards += _vm_session_health(vm, slug, vm_prof, vm_relay, status)
        shot = _al.plain_file(run_dir, "scratch", "final.png")
        summary = (error or json.dumps(payload.get("result"), default=str)[:300] or "")
        if denied:
            summary += f" | egress denied: {sorted(set(denied))[:5]}"
        store.finish_run(rec, status=status, summary=summary)
        finished = True
        log.info("app run %s as %s: %s", run_dir.name,
                 "a launcher user" if via_launcher else user, status)
        return RunResult(status == "ok", rec, str(run_dir), status, result=payload.get("result"),
                         cards=cards, log=list(payload.get("log") or []),
                         error=error, denied_hosts=sorted(set(denied)),
                         screenshot=str(shot) if shot else None)
    finally:
        try:
            _end_run(idp, held, None if finished else rec)
        finally:
            if turn is not None:
                turn.end()


def _end_run(idp: Path | None, held: int | None, unfinished: int | None) -> None:
    """However a run ended: its credential is deleted, its row does not stay
    "running", and its folder is no longer held. Never raises, so it cannot
    hide the error that ended the run."""
    if idp is not None:
        try:
            idp.unlink(missing_ok=True)
        except OSError:
            log.warning("app_runner: could not delete %s", idp, exc_info=True)
    if unfinished is not None:
        from neo.domain import app_automations as store
        try:
            store.finish_run(unfinished, status="infra",
                             summary="the run stopped on an error inside Neo")
        except Exception:  # noqa: BLE001
            log.warning("app_runner: run %s not marked finished", unfinished, exc_info=True)
    if held is not None:
        os.close(held)
