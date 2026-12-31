#!/usr/bin/env python3
"""Neo Cloud provisioner: one Neo server per org, run by an operator.

    python3 -m neo.cloud.provision create   --org acme --domain neo.example.org \\
        --admin-email admin@acme.example --operator-ip 203.0.113.7 \\
        --feed-host feed.neo.example.org [--region nyc3] [--size s-2vcpu-4gb] \\
        [--invite-file invite.txt] [--dry-run | --apply]
    python3 -m neo.cloud.provision status   --org acme --domain neo.example.org
    python3 -m neo.cloud.provision teardown --org acme --domain neo.example.org \\
        --export-dir ./exports [--dry-run | --apply]

WHAT create DOES, in order (every step is safe to re-run; each one first
looks for what an earlier run already made):
  1. ssh key      the operator's public key is registered with DigitalOcean
  2. firewall     per-org cloud firewall: 22 from the operator's IP only,
                  80/443 from anywhere; attached by tag, so it is in force
                  before the droplet boots
  3. droplet      Ubuntu 24.04, backups ON, tagged neo-org-<org>
  4. dns          A record <org>.<domain> -> the droplet's IPv4, through a
                  pluggable DNS provider (Google Cloud DNS first)
  5. wait dns     until the name resolves to that IP (Let's Encrypt needs it)
  6. install      over SSH: the feed's bootstrap install.sh with --domain,
                  --admin-email and --env prod. An invite file is streamed
                  over SSH stdin, never put in argv, and deleted afterwards.
  7. verify       https://<org>.<domain>/healthz. If it is not healthy (the
                  certificate step usually failed because DNS was still
                  propagating) the installer is re-run ONCE, then verified again.

teardown EXPORTS FIRST: state.db (+ storage.db) snapshots and the workspaces
are pulled to --export-dir and the archive is checked. Only then are the
droplet, the firewall and the DNS record deleted. A failed export deletes
nothing.

SAFETY. Dry-run is the default and makes no network call at all. --apply
spends money (a droplet bills by the hour), so it ALSO needs
NEO_CLOUD_APPLY_OK=1 in the environment; without it the command refuses
before any client is built. The DigitalOcean token comes from
NEO_CLOUD_DO_TOKEN and is never printed, logged or written to the ledger.

State lives in a JSON ledger OUTSIDE the repo (default ~/.neo-cloud/
ledger.json, NEO_CLOUD_LEDGER overrides). No Neo imports: this runs from an
operator's laptop as well as from a Neo checkout.
"""
from __future__ import annotations

import argparse
import base64
import datetime as _dt
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Protocol

ENV_TOKEN = "NEO_CLOUD_DO_TOKEN"
ENV_APPLY_OK = "NEO_CLOUD_APPLY_OK"
ENV_DISCARD_OK = "NEO_CLOUD_DISCARD_DATA_OK"
ENV_LEDGER = "NEO_CLOUD_LEDGER"
ENV_FEED_HOST = "NEO_CLOUD_FEED_HOST"
ENV_DNS_ZONE = "NEO_CLOUD_DNS_ZONE"
ENV_DNS_PROJECT = "NEO_CLOUD_DNS_PROJECT"

DO_API = "https://api.digitalocean.com/v2"
IMAGE = "ubuntu-24-04-x64"          # install.sh preflight wants Ubuntu 24.04

# Sizes that pass install.sh's preflight (>=2 CPU, >=4 GB RAM, >=20 GB disk),
# with the list price read 2026-12-10 (neo/cloud/README.md). Backups add 20%.
SIZES: dict[str, float] = {"s-2vcpu-4gb": 24.00, "s-4vcpu-8gb": 48.00}
BACKUP_RATE = 0.20
# US regions only for now for now (data residency).
REGIONS = ("nyc1", "nyc3", "sfo2", "sfo3", "atl1")
# Names that are, or will be, the operator's own hosts on the base domain.
RESERVED = frozenset({"www", "app", "api", "feed", "admin", "status", "mail",
                      "smtp", "imap", "ns1", "ns2", "cdn", "docs", "help",
                      "support", "billing", "neo", "root", "localhost"})
# Same shapes install.sh enforces (a DNS label; a host name; an email).
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_DOMAIN = re.compile(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_EMAIL = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9]([a-z0-9.-]*[a-z0-9])?\.[a-z]{2,63}$")

REPO_ROOT = Path(__file__).resolve().parents[2]
# Operator IPs that can never be the source of an SSH connection from the
# internet (private, CGNAT, loopback, link-local). Documentation ranges are
# allowed so examples and tests read naturally.
import ipaddress as _ip
_NON_ROUTABLE = [_ip.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.168.0.0/16", "224.0.0.0/4", "::/128", "::1/128", "fc00::/7", "fe80::/10")]


class ProvisionError(RuntimeError):
    """A step failed; the message says which and what to do."""


class ApplyRefused(ProvisionError):
    """--apply without the second key (NEO_CLOUD_APPLY_OK=1)."""


# ---------------------------------------------------------------- the gate
def check_apply_gate(env) -> None:
    """Both keys or nothing: --apply on the command line AND
    NEO_CLOUD_APPLY_OK=1 in the environment. A droplet costs money from the
    moment it exists, so a single typo'd flag must never create one."""
    if env.get(ENV_APPLY_OK) != "1":
        raise ApplyRefused(
            f"--apply refused: it creates or deletes billed cloud resources. "
            f"Set {ENV_APPLY_OK}=1 in the environment as well to confirm.")


def utcnow() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- the spec
@dataclass
class OrgSpec:
    org: str
    base_domain: str
    admin_email: str = ""
    region: str = "nyc3"
    size: str = "s-2vcpu-4gb"
    feed_host: str = ""
    operator_ip: str = ""
    ssh_pubkey: str = ""            # path to the operator's .pub
    org_name: str = ""
    invite_file: str = ""

    @property
    def host(self) -> str:
        return f"{self.org}.{self.base_domain}"

    @property
    def tag(self) -> str:
        return f"neo-org-{self.org}"

    @property
    def droplet_name(self) -> str:
        return f"neo-{self.org}"

    @property
    def monthly_usd(self) -> float:
        return round(SIZES[self.size] * (1 + BACKUP_RATE), 2)

    def validate_identity(self) -> None:
        self.org = (self.org or "").strip().lower()
        self.base_domain = (self.base_domain or "").strip().lower().rstrip(".")
        if not _LABEL.match(self.org):
            raise ProvisionError(f"--org must be one DNS label ([a-z0-9-], <=63), got {self.org!r}")
        if self.org in RESERVED:
            raise ProvisionError(f"--org {self.org!r} is reserved for the operator's own hosts")
        if not _DOMAIN.match(self.base_domain):
            raise ProvisionError(f"--domain must be a host name like neo.example.org, got {self.base_domain!r}")
        if len(self.host) > 253:
            raise ProvisionError("the org host name is longer than 253 characters")

    def validate_create(self) -> None:
        self.validate_identity()
        self.admin_email = (self.admin_email or "").strip().lower()
        if not _EMAIL.match(self.admin_email):
            raise ProvisionError(f"--admin-email is not an email address: {self.admin_email!r}")
        if self.region not in REGIONS:
            raise ProvisionError(f"--region must be one of {', '.join(REGIONS)} (US only)")
        if self.size not in SIZES:
            raise ProvisionError(f"--size must be one of {', '.join(SIZES)} (install.sh preflight)")
        if not self.feed_host or not _DOMAIN.match(self.feed_host):
            raise ProvisionError(f"--feed-host (or {ENV_FEED_HOST}) must be the release feed's host name")
        try:
            import ipaddress
            ip = ipaddress.ip_address(self.operator_ip)
        except ValueError:
            raise ProvisionError("--operator-ip must be the operator's public IP (SSH is allowed from it only)")
        if any(ip in net for net in _NON_ROUTABLE if net.version == ip.version):
            raise ProvisionError(f"--operator-ip {self.operator_ip} is not a public address")
        if not self.ssh_pubkey or not Path(self.ssh_pubkey).expanduser().is_file():
            raise ProvisionError(f"--ssh-pubkey not found: {self.ssh_pubkey!r}")
        if self.invite_file and not Path(self.invite_file).is_file():
            raise ProvisionError(f"--invite-file not found: {self.invite_file}")


# ---------------------------------------------------------------- ledger
class Ledger:
    """Local JSON record of what exists per org. Outside the repo: it names
    customers and their IPs, which a checkout must never carry."""

    def __init__(self, path: Path):
        path = Path(path).expanduser().resolve()
        try:
            path.relative_to(REPO_ROOT)
        except ValueError:
            pass
        else:
            raise ProvisionError(f"ledger {path} is inside the repo; keep it outside ({ENV_LEDGER})")
        self.path = path

    @classmethod
    def default(cls, env) -> "Ledger":
        return cls(Path(env.get(ENV_LEDGER) or Path.home() / ".neo-cloud" / "ledger.json"))

    def load(self) -> dict:
        if not self.path.exists():
            return {"orgs": {}}
        data = json.loads(self.path.read_text() or "{}")
        data.setdefault("orgs", {})
        return data

    def get(self, org: str) -> dict:
        return dict(self.load()["orgs"].get(org) or {})

    def record(self, org: str, event: str, **fields) -> dict:
        data = self.load()
        rec = data["orgs"].setdefault(org, {"created_at": utcnow(), "events": []})
        rec.update({k: v for k, v in fields.items()})
        rec["updated_at"] = utcnow()
        rec.setdefault("events", []).append({"at": rec["updated_at"], "event": event})
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, self.path)
        return rec


# ---------------------------------------------------------------- http
# transport(method, url, headers, body) -> (status, body_bytes)
Transport = Callable[[str, str, dict, Optional[bytes]], "tuple[int, bytes]"]


def urllib_transport(method: str, url: str, headers: dict, body: Optional[bytes],
                     timeout: float = 30) -> "tuple[int, bytes]":
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read() or b""
    except (urllib.error.URLError, OSError) as e:
        return 0, str(e).encode()


class DigitalOcean:
    """The few DigitalOcean v2 calls the provisioner needs."""

    def __init__(self, token: str, transport: Transport = urllib_transport):
        if not token:
            raise ProvisionError(f"{ENV_TOKEN} is not set")
        self.__token = token
        self._t = transport

    def __repr__(self) -> str:
        return "DigitalOcean(token=<redacted>)"

    def _redact(self, text: str) -> str:
        return text.replace(self.__token, "<redacted>") if self.__token else text

    def _call(self, method: str, path: str, body: Optional[dict] = None, ok=(200, 201, 202, 204)):
        headers = {"Authorization": f"Bearer {self.__token}", "Content-Type": "application/json"}
        data = json.dumps(body).encode() if body is not None else None
        status, raw = self._t(method, DO_API + path, headers, data)
        if status not in ok:
            detail = raw.decode("utf-8", "replace")[:300]
            raise ProvisionError(self._redact(f"DigitalOcean {method} {path}: HTTP {status}: {detail}"))
        return json.loads(raw) if raw.strip() else {}

    # ssh keys
    def ssh_key(self, fingerprint: str) -> Optional[dict]:
        try:
            return self._call("GET", f"/account/keys/{fingerprint}", ok=(200,))["ssh_key"]
        except ProvisionError as e:
            if "HTTP 404" in str(e):
                return None
            raise

    def create_ssh_key(self, name: str, public_key: str) -> dict:
        return self._call("POST", "/account/keys", {"name": name, "public_key": public_key})["ssh_key"]

    # firewalls
    def firewall(self, name: str) -> Optional[dict]:
        for fw in self._call("GET", "/firewalls?per_page=200").get("firewalls", []):
            if fw.get("name") == name:
                return fw
        return None

    def create_firewall(self, body: dict) -> dict:
        return self._call("POST", "/firewalls", body)["firewall"]

    def update_firewall(self, fw_id: str, body: dict) -> dict:
        return self._call("PUT", f"/firewalls/{fw_id}", body)["firewall"]

    def delete_firewall(self, fw_id: str) -> None:
        self._call("DELETE", f"/firewalls/{fw_id}", ok=(204, 404))

    # droplets
    def droplets_by_tag(self, tag: str) -> list:
        return self._call("GET", f"/droplets?tag_name={tag}&per_page=200").get("droplets", [])

    def create_droplet(self, body: dict) -> dict:
        return self._call("POST", "/droplets", body)["droplet"]

    def droplet(self, droplet_id: int) -> dict:
        return self._call("GET", f"/droplets/{droplet_id}")["droplet"]

    def delete_droplet(self, droplet_id: int) -> None:
        self._call("DELETE", f"/droplets/{droplet_id}", ok=(204, 404))


def public_ipv4(droplet: dict) -> str:
    for net in (droplet.get("networks") or {}).get("v4", []):
        if net.get("type") == "public" and net.get("ip_address"):
            return net["ip_address"]
    return ""


def ssh_fingerprint(public_key: str) -> str:
    """DigitalOcean's key id: MD5 of the key blob, colon-separated hex."""
    parts = public_key.strip().split()
    if len(parts) < 2:
        raise ProvisionError("the SSH public key is not in 'type base64 [comment]' form")
    try:
        blob = base64.b64decode(parts[1], validate=True)
    except ValueError:
        raise ProvisionError("the SSH public key's base64 does not decode")
    digest = hashlib.md5(blob).hexdigest()
    return ":".join(digest[i:i + 2] for i in range(0, 32, 2))


def firewall_body(spec: OrgSpec) -> dict:
    anywhere = {"addresses": ["0.0.0.0/0", "::/0"]}
    return {
        "name": spec.tag,
        "tags": [spec.tag],
        "inbound_rules": [
            {"protocol": "tcp", "ports": "22", "sources": {"addresses": [f"{spec.operator_ip}/32"]}},
            {"protocol": "tcp", "ports": "80", "sources": anywhere},
            {"protocol": "tcp", "ports": "443", "sources": anywhere},
        ],
        "outbound_rules": [
            {"protocol": "tcp", "ports": "0", "destinations": anywhere},
            {"protocol": "udp", "ports": "0", "destinations": anywhere},
            {"protocol": "icmp", "destinations": anywhere},
        ],
    }


def _rules_key(rules: list) -> list:
    out = []
    for r in rules or []:
        where = r.get("sources") or r.get("destinations") or {}
        out.append((r.get("protocol"), str(r.get("ports", "0")), tuple(sorted(where.get("addresses") or []))))
    return sorted(out)


# ---------------------------------------------------------------- dns
class DnsProvider(Protocol):
    name: str

    def get_a(self, fqdn: str) -> list: ...
    def set_a(self, fqdn: str, ip: str, ttl: int = 300) -> None: ...
    def delete_a(self, fqdn: str) -> None: ...


Runner = Callable[..., subprocess.CompletedProcess]


class GoogleCloudDns:
    """Google Cloud DNS through the gcloud CLI, so it uses whatever account
    the operator's gcloud is signed in as (no key file handled here)."""
    name = "gcloud"

    def __init__(self, project: str, zone: str, run: Runner = subprocess.run, gcloud: str = "gcloud"):
        if not project or not zone:
            raise ProvisionError(f"Google Cloud DNS needs --dns-project and --dns-zone "
                                 f"({ENV_DNS_PROJECT} / {ENV_DNS_ZONE})")
        self.project, self.zone, self._run, self._g = project, zone, run, gcloud

    def _gc(self, *args: str) -> subprocess.CompletedProcess:
        cmd = [self._g, "dns", "record-sets", *args, f"--project={self.project}", f"--zone={self.zone}"]
        p = self._run(cmd, capture_output=True, text=True, timeout=120)
        if p.returncode != 0:
            raise ProvisionError(f"gcloud dns record-sets {args[0]} failed: {(p.stderr or '').strip()[:300]}")
        return p

    def get_a(self, fqdn: str) -> list:
        p = self._gc("list", f"--name={fqdn}.", "--type=A", "--format=json")
        rows = json.loads(p.stdout or "[]")
        return sorted(ip for r in rows for ip in (r.get("rrdatas") or []))

    def set_a(self, fqdn: str, ip: str, ttl: int = 300) -> None:
        verb = "update" if self.get_a(fqdn) else "create"
        self._gc(verb, f"{fqdn}.", "--type=A", f"--ttl={ttl}", f"--rrdatas={ip}")

    def delete_a(self, fqdn: str) -> None:
        if self.get_a(fqdn):
            self._gc("delete", f"{fqdn}.", "--type=A")


DNS_PROVIDERS: dict[str, Callable[..., DnsProvider]] = {
    "gcloud": lambda project, zone, run=subprocess.run: GoogleCloudDns(project, zone, run=run),
}


def resolve_ipv4(host: str) -> list:
    try:
        return sorted(set(socket.gethostbyname_ex(host)[2]))
    except OSError:
        return []


# ---------------------------------------------------------------- ssh
class Ssh:
    """root@<ip> over the operator's key. Scripts go as the remote command;
    stdin carries DATA only (the invite), so nothing secret is ever argv."""

    def __init__(self, known_hosts: Path, identity: str = "", run: Runner = subprocess.run):
        self.known_hosts, self.identity, self._run = Path(known_hosts), identity, run

    def _base(self, ip: str) -> list:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
               "-o", f"UserKnownHostsFile={self.known_hosts}", "-o", "ConnectTimeout=10"]
        if self.identity:
            cmd += ["-i", self.identity]
        return cmd + [f"root@{ip}"]

    def run(self, ip: str, script: str, *, stdin: Optional[bytes] = None, stdout=None,
            capture: bool = True, timeout: float = 3600) -> subprocess.CompletedProcess:
        self.known_hosts.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        cmd = self._base(ip) + ["bash -c " + shlex.quote(script)]
        kw: dict = {"timeout": timeout, "input": stdin if stdin is not None else b""}
        if stdout is not None:
            kw["stdout"] = stdout
            kw["stderr"] = subprocess.PIPE
        elif capture:
            kw["capture_output"] = True
        return self._run(cmd, **kw)

    def forget(self, ip: str) -> None:
        if ip and self.known_hosts.exists():
            self._run(["ssh-keygen", "-R", ip, "-f", str(self.known_hosts)], capture_output=True)


# Remote paths are relative to the SSH login's $HOME (never a spelled-out
# home directory): the droplet's admin account is whatever the image says.
INVITE_PATH = '"$HOME/neo-invite.txt"'
BOOTSTRAP_PATH = '"$HOME/neo-bootstrap.sh"'


def install_script(spec: OrgSpec, with_invite: bool) -> str:
    q = shlex.quote
    args = ["--domain", spec.host, "--admin-email", spec.admin_email, "--env", "prod", "--yes"]
    if spec.org_name:
        args += ["--org-name", spec.org_name]
    if with_invite:
        invite = ["--invite-file", INVITE_PATH]  # already shell-quoted ($HOME expands)
    else:
        invite = []
    url = f"https://{spec.feed_host}/install.sh"
    return "\n".join([
        "set -euo pipefail",
        f"trap 'shred -u {INVITE_PATH} 2>/dev/null || rm -f {INVITE_PATH}' EXIT",
        "cloud-init status --wait >/dev/null 2>&1 || true",
        f"curl --proto '=https' --tlsv1.2 -fsSL {q(url)} -o {BOOTSTRAP_PATH}",
        f"bash {BOOTSTRAP_PATH} " + " ".join(invite + [q(a) for a in args]),
    ])


EXPORT_SCRIPT = r"""set -euo pipefail
# The data dir is the installer's choice: read NEO_DATA from the web unit's
# environment or its EnvironmentFile (the instance env), never assume one.
data="${NEO_DATA:-}"
if [ -z "$data" ]; then
  data=$(systemctl show neo-web -p Environment --value 2>/dev/null | tr ' ' '\n' | sed -n 's/^NEO_DATA=//p' | head -n1)
fi
if [ -z "$data" ]; then
  for f in $(systemctl show neo-web -p EnvironmentFiles --value 2>/dev/null | awk '{print $1}'); do
    [ -r "$f" ] && data=$(sed -n 's/^\(export \)\{0,1\}NEO_DATA=//p' "$f" | tr -d '"'"'"'"' | head -n1)
    [ -n "$data" ] && break
  done
fi
[ -n "$data" ] || { echo "cannot resolve NEO_DATA on this server" >&2; exit 3; }
d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
for db in state.db storage.db; do
  if [ -f "$data/$db" ]; then sqlite3 "$data/$db" ".backup '$d/$db'"; fi
done
[ -f "$d/state.db" ] || { echo "no $data/state.db on this server" >&2; exit 3; }
mkdir -p "$d/workspaces"
if [ -d "$data/workspaces" ]; then cp -a "$data/workspaces/." "$d/workspaces/"; fi
tar -C "$d" -czf - .
"""


def verify_export(path: Path) -> list:
    """The export is real only if it is a readable tar with a state.db in it."""
    if not path.exists() or path.stat().st_size == 0:
        raise ProvisionError(f"export {path} is empty")
    try:
        with tarfile.open(path, "r:gz") as t:
            names = [n.lstrip("./") for n in t.getnames()]
    except (tarfile.TarError, OSError) as e:
        raise ProvisionError(f"export {path} is not a readable archive: {e}")
    if "state.db" not in names:
        raise ProvisionError(f"export {path} has no state.db")
    return names


# ---------------------------------------------------------------- health
def healthz(transport: Transport, host: str) -> "tuple[bool, str]":
    status, raw = transport("GET", f"https://{host}/healthz", {"Accept": "application/json"}, None)
    if status != 200:
        return False, f"HTTP {status}"
    try:
        ok = bool(json.loads(raw).get("ok"))
    except (ValueError, AttributeError):
        return False, "not JSON"
    return ok, "ok" if ok else raw.decode("utf-8", "replace")[:200]


# ---------------------------------------------------------------- plans
def plan_create(spec: OrgSpec) -> list:
    return [
        f"register SSH key {spec.ssh_pubkey or '(default)'} with DigitalOcean (skip if present)",
        f"firewall {spec.tag}: 22 from {spec.operator_ip}/32, 80+443 from anywhere",
        f"droplet {spec.droplet_name}: {spec.size} in {spec.region}, {IMAGE}, backups on, tag {spec.tag}"
        f"  (~${spec.monthly_usd:.2f}/mo incl. backups)",
        f"DNS A {spec.host} -> droplet IPv4",
        f"wait until {spec.host} resolves to it",
        f"ssh root@<ip>: https://{spec.feed_host}/install.sh --domain {spec.host} "
        f"--admin-email {spec.admin_email} --env prod"
        + (" (invite streamed via stdin, then shredded)" if spec.invite_file else ""),
        f"verify https://{spec.host}/healthz; re-run the installer once if it is not healthy",
    ]


def plan_teardown(spec: OrgSpec, export_dir: str) -> list:
    return [
        f"EXPORT state.db (+storage.db) and workspaces to {export_dir}/ and verify the archive",
        f"delete droplet(s) tagged {spec.tag}  (only after the export verified)",
        f"delete firewall {spec.tag}",
        f"delete DNS A {spec.host}",
    ]


# ---------------------------------------------------------------- engine
@dataclass
class Provisioner:
    do: DigitalOcean
    dns: DnsProvider
    ssh: Ssh
    ledger: Ledger
    env: dict
    http: Transport = urllib_transport
    resolve: Callable[[str], list] = resolve_ipv4
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    out: Callable[[str], None] = print
    droplet_wait: float = 600
    dns_wait: float = 900
    ssh_wait: float = 300

    def _wait(self, what: str, fn: Callable[[], bool], timeout: float, every: float = 10) -> None:
        end = self.clock() + timeout
        while True:
            if fn():
                return
            if self.clock() >= end:
                raise ProvisionError(f"timed out after {int(timeout)}s waiting for {what}")
            self.sleep(every)

    # -- create --------------------------------------------------------------
    def create(self, spec: OrgSpec) -> dict:
        check_apply_gate(self.env)
        spec.validate_create()
        L = self.ledger
        L.record(spec.org, "create:start", host=spec.host, base_domain=spec.base_domain,
                 region=spec.region, size=spec.size, admin_email=spec.admin_email, state="provisioning")

        # 1. ssh key
        pub = Path(spec.ssh_pubkey).expanduser().read_text().strip()
        fp = ssh_fingerprint(pub)
        if not self.do.ssh_key(fp):
            self.do.create_ssh_key(f"neo-cloud-operator-{fp[-5:].replace(':', '')}", pub)
            self.out(f"ssh key registered ({fp})")
        L.record(spec.org, "ssh_key", ssh_key_fingerprint=fp)

        # 2. firewall (tag-attached: in force before the droplet boots)
        want = firewall_body(spec)
        fw = self.do.firewall(spec.tag)
        if not fw:
            fw = self.do.create_firewall(want)
            self.out(f"firewall {spec.tag} created")
        elif _rules_key(fw.get("inbound_rules")) != _rules_key(want["inbound_rules"]) \
                or spec.tag not in (fw.get("tags") or []):
            fw = self.do.update_firewall(fw["id"], want)
            self.out(f"firewall {spec.tag} updated")
        L.record(spec.org, "firewall", firewall_id=fw["id"])

        # 3. droplet
        found = self.do.droplets_by_tag(spec.tag)
        if len(found) > 1:
            raise ProvisionError(f"{len(found)} droplets carry tag {spec.tag}; expected at most one. "
                                 "Resolve by hand before re-running.")
        if found:
            drop = found[0]
            self.out(f"droplet {drop['id']} already exists; reusing it")
        else:
            drop = self.do.create_droplet({
                "name": spec.droplet_name, "region": spec.region, "size": spec.size,
                "image": IMAGE, "ssh_keys": [fp], "backups": True, "ipv6": False,
                "monitoring": True, "tags": ["neo-cloud", spec.tag],
            })
            self.out(f"droplet {drop['id']} created")
        L.record(spec.org, "droplet", droplet_id=drop["id"])
        box: dict = {}

        def active() -> bool:
            d = self.do.droplet(drop["id"])
            box["ip"] = public_ipv4(d)
            return d.get("status") == "active" and bool(box["ip"])
        self._wait("the droplet to become active", active, self.droplet_wait)
        ip = box["ip"]
        L.record(spec.org, "droplet:active", ip=ip)

        # 4. dns
        if self.dns.get_a(spec.host) != [ip]:
            self.dns.set_a(spec.host, ip)
            self.out(f"DNS {spec.host} -> {ip}")
        L.record(spec.org, "dns", dns_provider=self.dns.name)

        # 5. wait dns (Let's Encrypt resolves the name before it will issue)
        self._wait(f"{spec.host} to resolve to {ip}", lambda: self.resolve(spec.host) == [ip],
                   self.dns_wait, every=15)

        # 6+7. install, verify, re-run once
        ok, why = healthz(self.http, spec.host)
        if ok:
            self.out(f"https://{spec.host}/healthz already healthy; install skipped")
        else:
            self._wait("SSH on the droplet",
                       lambda: self.ssh.run(ip, "true", timeout=30).returncode == 0, self.ssh_wait)
            enrolled = bool(L.get(spec.org).get("installed_once"))
            self._install(spec, ip, with_invite=bool(spec.invite_file) and not enrolled)
            L.record(spec.org, "install", installed_once=True)
            ok, why = healthz(self.http, spec.host)
            if not ok:
                self.out(f"healthz not healthy ({why}); re-running the installer once "
                         "(the certificate step needs DNS to have propagated)")
                self._install(spec, ip, with_invite=False)
                L.record(spec.org, "install:rerun")
                ok, why = healthz(self.http, spec.host)
        if not ok:
            L.record(spec.org, "verify:failed", state="unhealthy", last_health=why)
            raise ProvisionError(f"https://{spec.host}/healthz is not healthy after one re-run ({why}). "
                                 f"Check: ssh root@{ip} 'journalctl -u neo-* -n 200'")
        rec = L.record(spec.org, "live", state="live", last_health=why)
        self.out(f"LIVE: https://{spec.host}  (the setup link was emailed to {spec.admin_email}; "
                 "give them the code the installer printed, by another channel)")
        return rec

    def _install(self, spec: OrgSpec, ip: str, with_invite: bool) -> None:
        if with_invite:
            data = Path(spec.invite_file).read_bytes()
            p = self.ssh.run(ip, f"umask 077; cat > {INVITE_PATH}", stdin=data, timeout=60)
            if p.returncode != 0:
                raise ProvisionError("could not copy the invite to the droplet")
        # Output streams to the operator's terminal: it carries the setup code
        # the admin needs (never written to the ledger).
        p = self.ssh.run(ip, install_script(spec, with_invite), capture=False)
        if p.returncode != 0:
            self.out(f"installer exited {p.returncode}")

    # -- teardown ------------------------------------------------------------
    def teardown(self, spec: OrgSpec, export_dir: Path, discard_data: bool = False) -> dict:
        check_apply_gate(self.env)
        spec.validate_identity()
        L = self.ledger
        if discard_data and self.env.get(ENV_DISCARD_OK) != "1":
            raise ApplyRefused(f"--discard-data also needs {ENV_DISCARD_OK}=1: it deletes the org's data unexported")
        drops = self.do.droplets_by_tag(spec.tag)
        L.record(spec.org, "teardown:start", state="tearing_down")
        export_path = None
        # EXPORT FIRST. Nothing below runs unless every droplet's data is
        # safely on the operator's disk (or the data was explicitly discarded).
        for d in drops:
            if discard_data:
                self.out(f"droplet {d['id']}: data DISCARDED without export ({ENV_DISCARD_OK}=1)")
                continue
            ip = public_ipv4(d)
            if not ip:
                raise ProvisionError(f"droplet {d['id']} has no public IP; cannot export. Nothing deleted.")
            export_dir = Path(export_dir).expanduser()
            export_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            export_path = export_dir / f"{spec.org}-{d['id']}-{stamp}.tar.gz"
            fd = os.open(export_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                p = self.ssh.run(ip, EXPORT_SCRIPT, stdout=f, timeout=3600)
            if p.returncode != 0:
                err = (p.stderr or b"")
                err = err.decode("utf-8", "replace") if isinstance(err, bytes) else str(err)
                raise ProvisionError(f"export from droplet {d['id']} failed (exit {p.returncode}): "
                                     f"{err.strip()[:300]}. Nothing deleted.")
            names = verify_export(export_path)
            L.record(spec.org, "export", export_path=str(export_path))
            self.out(f"exported {len(names)} entries to {export_path}")
        for d in drops:
            self.do.delete_droplet(d["id"])
            self.ssh.forget(public_ipv4(d))
            self.out(f"droplet {d['id']} deleted")
        fw = self.do.firewall(spec.tag)
        if fw:
            self.do.delete_firewall(fw["id"])
            self.out(f"firewall {spec.tag} deleted")
        self.dns.delete_a(spec.host)
        self.out(f"DNS {spec.host} removed")
        return L.record(spec.org, "torn_down", state="torn_down", ip=None, droplet_id=None,
                        **({"export_path": str(export_path)} if export_path else {}))

    # -- status (read only; no gate) ------------------------------------------
    def status(self, spec: OrgSpec) -> dict:
        spec.validate_identity()
        drops = self.do.droplets_by_tag(spec.tag)
        ok, why = healthz(self.http, spec.host)
        return {
            "org": spec.org, "host": spec.host,
            "ledger_state": self.ledger.get(spec.org).get("state", "unknown"),
            "droplets": [{"id": d["id"], "status": d.get("status"), "ip": public_ipv4(d),
                          "size": d.get("size_slug"), "region": (d.get("region") or {}).get("slug")}
                         for d in drops],
            "dns_a": self.dns.get_a(spec.host),
            "resolves_to": self.resolve(spec.host),
            "healthz": why, "healthy": ok,
        }


# ---------------------------------------------------------------- cli
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python3 -m neo.cloud.provision",
                                 description="Provision one Neo Cloud server per org (operator tool).")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--org", required=True, help="org slug; becomes <org>.<domain>")
        p.add_argument("--domain", required=True, help="base domain, e.g. neo.example.org")
        p.add_argument("--admin-email", default="")
        p.add_argument("--dns-provider", default="gcloud", choices=sorted(DNS_PROVIDERS))
        p.add_argument("--dns-zone", default=os.environ.get(ENV_DNS_ZONE, ""))
        p.add_argument("--dns-project", default=os.environ.get(ENV_DNS_PROJECT, ""))
        p.add_argument("--ssh-identity", default="", help="private key for ssh (default: ssh's own)")

    def mode(p: argparse.ArgumentParser) -> None:
        g = p.add_mutually_exclusive_group()
        g.add_argument("--dry-run", dest="apply", action="store_false", help="(default) print the plan only")
        g.add_argument("--apply", dest="apply", action="store_true",
                       help=f"do it for real; also needs {ENV_APPLY_OK}=1")
        p.set_defaults(apply=False)

    c = sub.add_parser("create", help="create (or finish creating) an org's server")
    common(c)
    mode(c)
    c.add_argument("--region", default="nyc3", choices=REGIONS)
    c.add_argument("--size", default="s-2vcpu-4gb", choices=sorted(SIZES))
    c.add_argument("--feed-host", default=os.environ.get(ENV_FEED_HOST, ""))
    c.add_argument("--operator-ip", default="", help="your public IP; the only SSH source")
    c.add_argument("--ssh-pubkey", default=str(Path.home() / ".ssh" / "id_ed25519.pub"))
    c.add_argument("--org-name", default="")
    c.add_argument("--invite-file", default="", help="feed invite code file (streamed via stdin)")

    s = sub.add_parser("status", help="droplet + DNS + healthz (read only)")
    common(s)

    t = sub.add_parser("teardown", help="export the org's data, then delete its server")
    common(t)
    mode(t)
    t.add_argument("--export-dir", required=True)
    t.add_argument("--discard-data", action="store_true",
                   help=f"skip the export (needs {ENV_DISCARD_OK}=1 too)")
    return ap


def spec_from_args(a: argparse.Namespace) -> OrgSpec:
    return OrgSpec(org=a.org, base_domain=a.domain, admin_email=a.admin_email,
                   region=getattr(a, "region", "nyc3"), size=getattr(a, "size", "s-2vcpu-4gb"),
                   feed_host=getattr(a, "feed_host", ""), operator_ip=getattr(a, "operator_ip", ""),
                   ssh_pubkey=getattr(a, "ssh_pubkey", ""), org_name=getattr(a, "org_name", ""),
                   invite_file=getattr(a, "invite_file", ""))


def default_factory(a: argparse.Namespace, env) -> Provisioner:
    ledger = Ledger.default(env)
    do = DigitalOcean(env.get(ENV_TOKEN, ""))
    dns = DNS_PROVIDERS[a.dns_provider](a.dns_project, a.dns_zone)
    ssh = Ssh(ledger.path.parent / "known_hosts", identity=a.ssh_identity)
    return Provisioner(do=do, dns=dns, ssh=ssh, ledger=ledger, env=env)


def main(argv: Optional[list] = None, env=None,
         factory: Callable[[argparse.Namespace, dict], Provisioner] = default_factory,
         out: Callable[[str], None] = print) -> int:
    env = os.environ if env is None else env
    a = build_parser().parse_args(argv)
    spec = spec_from_args(a)
    try:
        if a.cmd == "status":
            spec.validate_identity()
            out(json.dumps(factory(a, env).status(spec), indent=2))
            return 0
        if a.cmd == "create":
            spec.validate_create()
            steps = plan_create(spec)
        else:
            spec.validate_identity()
            steps = plan_teardown(spec, a.export_dir)
        if not a.apply:
            out(f"DRY RUN ({a.cmd} {spec.host}). Nothing was changed. Steps --apply would run:")
            for i, s in enumerate(steps, 1):
                out(f"  {i}. {s}")
            return 0
        check_apply_gate(env)
        prov = factory(a, env)
        prov.out = out
        if a.cmd == "create":
            rec = prov.create(spec)
        else:
            rec = prov.teardown(spec, Path(a.export_dir), discard_data=a.discard_data)
        out(json.dumps({"org": spec.org, "state": rec.get("state")}))
        return 0
    except ApplyRefused as e:
        out(f"REFUSED: {e}")
        return 2
    except ProvisionError as e:
        out(f"FAILED: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
