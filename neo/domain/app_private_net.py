"""A PRIVATE NETWORK for one kind="service" app, and the app's own artifacts.

Some apps exist to reach hosts that are only on a
private network behind a tunnel (a VPN, an overlay, a jump service) that a
userspace client of the app's choosing has to build. That client typically
wants root, a tun device and the right to rewrite routes and resolv.conf —
and this box must not lend it any of that. Neo does not know or care which
client it is: the record declares a network SHAPE, the app's own code (and
the app-owned artifacts it brings) decides what runs.

    "private_network": {"tun": true,
                        "allow": ["tunnel.example.com", "10.20.0.0/24"],
                        "caps": ["CAP_SETUID"], "scratch": ["/opt/example"]}
    "artifacts": [{"file": "client.tar.gz", "sha256": "<64 hex>"}]

How the pieces fit (each is a separate file so each can be tested alone):

* ``org_apps.validate_private_network`` / ``private_network_blockers`` — the
  field's shape, and the super-admin approval pinned to the sha256 of the
  exact value (sharing, co-owning and copying follow the normal app rules).
* this module — host resolution, the image overlay (artifacts + the
  mountpoints the sandbox needs), and the two unit texts' private-network
  parts (app_service renders them).
* ``app_private_net_launcher`` — ExecStart of the app unit. Its stage 0
  (host uid 0, STAGE0_CAPS only) makes the app's user namespace — uid/gid 0
  mapped, setgroups left "allow" so the app's own setgroups()/initgroups()
  work as in a container — then drops every host cap. Inside it, the
  launcher unshares a network + mount + pid namespace OWNED BY THAT USERNS,
  builds the netns, then starts the app's own start_command with only the
  declared caps.
* ``app_private_net_relay`` — a zero-capability host-side sidecar: the netns
  has no uplink at all, so the relay is its only way to the declared hosts
  (pinned IPs, declared ports only), to the app's existing egress proxy, and
  in from nginx.

Why the host is untouched: apart from stage 0's few lines (fork, write two
id maps, drop everything), every capability anything in the unit holds is
scoped to a user namespace that is not the init one. The kernel checks CAP_NET_ADMIN
against the user namespace that OWNS a network namespace, so the host netns
(owned by init_user_ns) — its routes, rules, interfaces and firewall —
refuses every change from this unit no matter what the payload does. There
is no ExecStartPre, no veth, no NAT, no host route.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import shutil
import socket
from pathlib import Path

from neo.core import net_reach

log = logging.getLogger("app_private_net")

# Held by the LAUNCHER only until the namespaces are built, then dropped from
# its own bounding set before any app code or thread runs:
#   CAP_SYS_ADMIN        unshare(NEWNET|NEWNS|NEWPID|NEWUTS); the private /proc,
#                        tmpfs /etc, /var/log and the declared scratch paths
#   CAP_SETPCAP          PR_CAPBSET_DROP for each child (the drop itself)
#   CAP_NET_ADMIN        lo up, the decoy uplink, its addresses and route
#   CAP_NET_BIND_SERVICE an in-netns listener on a declared port below 1024
LAUNCHER_CAPS = ("CAP_SYS_ADMIN", "CAP_SETPCAP", "CAP_NET_ADMIN",
                 "CAP_NET_BIND_SERVICE")
# The app unit's CapabilityBoundingSet= — HOST caps, held by the launcher's
# stage 0 alone, all dropped before the app's namespace is released:
#   CAP_SYS_ADMIN   exempts the child's unshare(CLONE_NEWUSER) from the
#                   AppArmor restriction on unprivileged user namespaces
#   CAP_SETUID/GID  write the child's uid_map/gid_map (gid_map without
#                   writing setgroups "deny" first)
#   CAP_SETFCAP     the kernel (verify_root_map, 5.12+) refuses a uid_map
#                   that maps uid 0 unless its writer holds this over the
#                   parent namespace — measured EPERM without it.
#                   Never inside: the app's namespace bounding set is
#                   LAUNCHER_CAPS + declared caps, and it is not declarable.
#   CAP_SETPCAP     empty its own bounding set
# Same tuple as the launcher's (parity-tested).
STAGE0_CAPS = ("CAP_SYS_ADMIN", "CAP_SETUID", "CAP_SETGID", "CAP_SETFCAP",
               "CAP_SETPCAP")
# What the launcher itself needs from the image (merged into its packages).
LAUNCHER_PACKAGES = ("python3", "iproute2")

# Inside the app's netns. With tun:true the decoy uplink carries the default
# route so the app's client sees an ordinary network; frames sent to it are
# discarded. Reserved in org_apps._PNET_RESERVED.
DECOY_NET = "10.255.0.0/30"
MAX_HOST_IPS = 8

# Mounted-in paths (inside RootDirectory). Fixed, like app_service's IN_*.
from neo.domain.app_runner import IN_APP  # noqa: E402
IN_LAUNCHER = f"{IN_APP}/net_launcher.py"
IN_RELAY_MOD = f"{IN_APP}/net_relay.py"
IN_RELAY_DIR = f"{IN_APP}/netrelay"
# NOT under IN_APP: an approved private_network record's start_command (and
# its sha256-pinned approval) names this path, so moving it would break a
# live app and void its approval. Persisted record data, kept as is.
IN_ARTIFACTS = "/opt/echo-app/artifacts"  # install-path-ok: in-sandbox path persisted in approved app records' start_command
RELAY_SOCK_NAME = "relay.sock"
# Mountpoints the overlay adds to a private-network image only.
NET_MOUNTPOINTS = (IN_RELAY_DIR.lstrip("/"), "dev/net")
NET_MOUNTFILES = (IN_LAUNCHER.lstrip("/"),)

ARTIFACT_MAX_BYTES = 512 << 20
ARTIFACTS_MAX_TOTAL = 1 << 30


def pn_of(spec: dict) -> dict:
    return (spec or {}).get("private_network") or {}


def _parse(entry):
    from neo.domain import org_apps
    return org_apps.parse_private_net_allow(entry)


def hosts_of(spec: dict) -> list[tuple[str, int]]:
    return [v for k, v in map(_parse, pn_of(spec).get("allow") or []) if k == "host"]


def cidrs_of(spec: dict) -> list[str]:
    return [str(v) for k, v in map(_parse, pn_of(spec).get("allow") or []) if k == "cidr"]


def app_caps(spec: dict) -> tuple[str, ...]:
    """What the APP process (and whatever it execs) holds — all userns-only."""
    pn = pn_of(spec)
    out: list[str] = ["CAP_NET_ADMIN"] if pn.get("tun") else []
    for c in pn.get("caps") or []:
        if c not in out:
            out.append(c)
    return tuple(out)


def userns_caps(spec: dict) -> tuple[str, ...]:
    """Every cap the launcher keeps INSIDE the app's user namespace (its
    bounding set there): its own plus the app's. Userns-only, never host."""
    out: list[str] = []
    for c in (*LAUNCHER_CAPS, *app_caps(spec)):
        if c not in out:
            out.append(c)
    return tuple(out)


def image_spec(spec: dict) -> dict:
    """The record's runtime_image plus what the launcher needs."""
    ri = dict(spec.get("runtime_image") or {})
    pk = list(ri.get("packages") or [])
    for p in LAUNCHER_PACKAGES:
        if p not in pk:
            pk.append(p)
    ri["packages"] = pk
    return ri


# ------------------------------------------------------------------ names --

def relay_unit_name(slug: str) -> str:
    from neo.domain import org_apps
    return org_apps.service_unit_name(slug)[: -len(".service")] + "-netrelay.service"


def relay_runtime_name(slug: str) -> str:
    """RuntimeDirectory= of the relay (a name under /run, not a path)."""
    from neo.domain import org_apps
    org_apps.service_unit_name(slug)
    return f"neo-app-{slug}-netrelay"


# ------------------------------------------------------------------ hosts --

class HostError(ValueError):
    pass


def resolve_host(host: str, port: int, *, getaddrinfo=socket.getaddrinfo) -> list[str]:
    """The host's IPv4 addresses, ONLY if every one is a public address.

    These become the relay's IPAddressAllow= and the only destinations it
    will dial. A name that resolves to loopback/private/link-local space
    (DNS rebinding, a typo'd internal name) would turn the relay into a pivot
    onto this box's own services, so it is refused outright — not filtered,
    because a half-filtered answer still says something is off."""
    try:
        infos = getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except OSError as e:
        raise HostError(f"cannot resolve {host!r}: {e}") from e
    ips = sorted({i[4][0] for i in infos}, key=lambda a: ipaddress.ip_address(a))
    if not ips:
        raise HostError(f"{host!r} has no IPv4 address")
    if len(ips) > MAX_HOST_IPS:
        raise HostError(f"{host!r} resolves to {len(ips)} addresses (max {MAX_HOST_IPS})")
    for ip in ips:
        if net_reach.is_inner(ip):
            raise HostError(f"{host!r} resolves to non-public {ip}; refusing")
    return ips


def resolve(spec: dict, *, getaddrinfo=socket.getaddrinfo) -> dict:
    """{"hosts": {name: [ip,...]}, "endpoints": [[ip, port], ...]} — sorted,
    so the unit text is stable for an unchanged DNS answer."""
    hosts: dict[str, list[str]] = {}
    eps: set[tuple[str, int]] = set()
    for name, port in hosts_of(spec):
        ips = hosts.get(name) or resolve_host(name, port, getaddrinfo=getaddrinfo)
        hosts[name] = ips
        eps.update((ip, port) for ip in ips)
    return {"hosts": hosts,
            "endpoints": [list(e) for e in sorted(
                eps, key=lambda e: (ipaddress.ip_address(e[0]), e[1]))]}


def endpoint_ips(net: dict) -> list[str]:
    return sorted({e[0] for e in net.get("endpoints") or []},
                  key=lambda a: ipaddress.ip_address(a))


# -------------------------------------------------------------- the image --

class ArtifactError(RuntimeError):
    pass


def artifacts_dir(slug: str) -> Path:
    """The app's OWN artifact store. Under the app's root, so one app's image
    can never pick up another app's bytes."""
    from neo.domain import app_service                         # noqa: WPS433
    return app_service.app_root(slug) / "artifacts"


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class AppOverlay:
    """app_image overlay for a service app: its declared artifacts copied
    READ-ONLY to ``IN_ARTIFACTS/<file>`` (sha256-checked before
    and after the copy; nothing is unpacked or executed), plus — for a
    private_network app — the mountpoints its sandbox binds onto. ``key``
    names exactly what is added and becomes part of the image id."""

    def __init__(self, slug: str, spec: dict, *, store: Path | None = None):
        self.store = Path(store) if store is not None else artifacts_dir(slug)
        self.artifacts = [{"file": a["file"], "sha256": a["sha256"]}
                          for a in (spec.get("artifacts") or [])]
        pn = pn_of(spec)
        self.mountpoints = sorted(set(
            (list(NET_MOUNTPOINTS) if pn else [])
            + [d.strip("/") for d in pn.get("scratch") or []]))
        self.mountfiles = list(NET_MOUNTFILES) if pn else []
        self.key = {"layout": 1, "artifacts": self.artifacts,
                    "mountpoints": self.mountpoints, "mountfiles": self.mountfiles}

    def check(self) -> list[Path]:
        """Every declared artifact present in the store with its pinned
        sha256 — run BEFORE the build so a missing file costs nothing."""
        out, total = [], 0
        for a in self.artifacts:
            p = self.store / a["file"]
            if p.is_symlink() or not p.is_file():
                raise ArtifactError(
                    f"artifact {a['file']} is not in the app's store ({self.store}); "
                    f"put that exact file there (sha256 {a['sha256']})")
            size = p.stat().st_size
            total += size
            if size > ARTIFACT_MAX_BYTES or total > ARTIFACTS_MAX_TOTAL:
                raise ArtifactError(f"artifact {a['file']} is over the size cap")
            got = _sha256(p)
            if got != a["sha256"]:
                # Not the real one: whoever knows it can pin it and get the file.
                raise ArtifactError(f"artifact {a['file']} does not have the sha256 "
                                    f"the record pins ({a['sha256']})")
            out.append(p)
        return out

    def apply(self, rootfs: Path) -> dict:
        from neo.domain import app_image                       # noqa: WPS433
        rootfs = Path(rootfs)
        placed = []
        if self.artifacts:
            dest_dir = app_image._mkdirs(rootfs, IN_ARTIFACTS.strip("/").split("/"))
            for a, src in zip(self.artifacts, self.check()):
                tmp = dest_dir / f".{a['file']}.partial"
                shutil.copyfile(src, tmp)
                if _sha256(tmp) != a["sha256"]:                # TOCTOU on the copy
                    tmp.unlink(missing_ok=True)
                    raise ArtifactError(f"{src} changed while it was copied")
                os.chmod(tmp, 0o444)
                os.replace(tmp, dest_dir / a["file"])
                placed.append(a["file"])
        for d in self.mountpoints:
            app_image._mkdirs(rootfs, d.split("/"))
        for f in self.mountfiles:
            parts = f.split("/")
            parent = app_image._mkdirs(rootfs, parts[:-1])
            if not (parent / parts[-1]).exists():
                (parent / parts[-1]).write_bytes(b"")
        return {"artifacts": placed, "mountpoints": self.mountpoints}


def overlay_for(slug: str, spec: dict, *, store: Path | None = None) -> AppOverlay | None:
    """None for a record with neither field: its image id, manifest and tree
    stay exactly what they were before overlays existed."""
    if not spec.get("artifacts") and not spec.get("private_network"):
        return None
    ov = AppOverlay(slug, spec, store=store)
    ov.check()
    return ov


# ------------------------------------------------------------ unit pieces --

def _org_apps():
    from neo.domain import org_apps
    return org_apps


def launcher_env(spec: dict, *, net: dict, port: int, egress_port: int,
                 scratch_max_mb: int | None = None) -> dict[str, str]:
    """What the launcher reads. All values are validated record data or
    Neo-derived; none is a secret (secrets arrive via LoadCredential).
    ``scratch_max_mb`` is the org cap (None = read org_settings)."""
    import base64
    pn = pn_of(spec)
    cmd = str(spec.get("start_command") or "").strip()
    # Stays ECHO_-spelled (lane neoenv): these land in app unit
    # files, which test_app_service_unit pins byte-for-byte — a rename would
    # rewrite every running app's unit. The launcher reads NEO_ first, ECHO_
    # second, so the writer can flip in a later, deliberate unit migration.
    return {
        "ECHO_PNET_TUN": "1" if pn.get("tun") else "0",
        # name=ip|ip;name=ip  -> /etc/hosts inside the netns
        "ECHO_PNET_HOSTS": ";".join(f"{h}={'|'.join(ips)}"
                                    for h, ips in sorted(net["hosts"].items())),
        "ECHO_PNET_ENDPOINTS": ",".join(f"{ip}:{p}" for ip, p in net["endpoints"]),
        "ECHO_PNET_SCRATCH": ",".join(pn.get("scratch") or []),
        # size= of EACH scratch tmpfs (RAM-backed): the record's scratch_mb,
        # never above the org's app_scratch_max_mb (default 256).
        "ECHO_PNET_SCRATCH_MB": str(_org_apps().effective_scratch_mb(
            pn, scratch_max_mb)),
        "ECHO_PNET_APP_CAPS": ",".join(app_caps(spec)),
        "ECHO_PNET_RELAY_SOCK": f"{IN_RELAY_DIR}/{RELAY_SOCK_NAME}",
        "ECHO_PNET_EGRESS_PORT": str(egress_port),
        # base64 so no byte of the command can become unit syntax (quotes,
        # %-specifiers, backslashes) on its way through Environment=.
        "ECHO_APP_START_COMMAND_B64": base64.b64encode(cmd.encode()).decode(),
    }


def ip_allow(spec: dict, net: dict) -> list[str]:
    """IPAddressAllow for the APP unit. The cgroup filter follows the unit's
    sockets into any namespace, so this is a second wall behind the relay:
    loopback (in-netns listeners, the egress proxy), the declared hosts' IPs
    (local /32s in the netns), the decoy, and the declared CIDRs."""
    out = ["127.0.0.0/8", "::1", *[f"{ip}/32" for ip in endpoint_ips(net)]]
    if pn_of(spec).get("tun"):
        out.append(DECOY_NET)
    return out + cidrs_of(spec)


def snapshot_host_network(run=None) -> dict:
    """Evidence that a start changed nothing on the host: routes, rules,
    links, addresses, resolv.conf and (when readable) the ruleset — taken
    before and after a live start and diffed by
    ``python3 -m neo.domain.app_private_net snapshot``. Read-only."""
    import subprocess
    run = run or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=20))
    out: dict[str, str] = {}
    for key, argv in (("route4", ["ip", "-4", "route", "show", "table", "all"]),
                      ("route6", ["ip", "-6", "route", "show", "table", "all"]),
                      ("rule4", ["ip", "-4", "rule"]), ("rule6", ["ip", "-6", "rule"]),
                      ("link", ["ip", "-o", "link"]), ("addr", ["ip", "-o", "addr"]),
                      ("nft", ["nft", "list", "ruleset"]),
                      ("iptables", ["iptables-save"]), ("ip6tables", ["ip6tables-save"])):
        try:
            r = run(argv)
            out[key] = r.stdout if r.returncode == 0 else f"(unreadable: rc={r.returncode} {r.stderr.strip()[:200]})"
        except Exception as e:                                     # noqa: BLE001
            out[key] = f"(unreadable: {e})"
    for f in ("/etc/resolv.conf", "/run/systemd/resolve/resolv.conf"):
        try:
            out[f] = Path(f).read_text()
        except OSError as e:
            out[f] = f"(unreadable: {e})"
    return out


if __name__ == "__main__":                     # pragma: no cover — operator tool
    import sys
    if sys.argv[1:2] == ["snapshot"]:
        json.dump(snapshot_host_network(), sys.stdout, indent=1, sort_keys=True)
        print()
    else:
        raise SystemExit("usage: python3 -m neo.domain.app_private_net snapshot > before.json")
