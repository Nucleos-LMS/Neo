#!/usr/bin/env python3
"""ROOT: keep turns off this server's inner networks.

    sudo python3 -I tools/turn_firewall.py install     # copy, start at boot, switch on
    sudo python3 -I /usr/local/lib/neo-turn-firewall/turn_firewall.py apply
    sudo python3 -I /usr/local/lib/neo-turn-firewall/turn_firewall.py remove
    python3 -I tools/turn_firewall.py show             # the rules as text, changes nothing

A turn reads mail and web pages other people wrote. If their text takes the turn over,
it can open any connection its Linux account can. These rules cover the turn accounts
and nothing else. Such an account may reach:

  * the internet, as before;
  * Neo's own port on this server, and the name servers this server is set to use;
  * its own ten ports out of NEO_TURN_OWN_PORTS (21000-21999) on this server, for a test
    server it starts. No other turn account can open them;
  * this server's own public address on ports 80 and 443;
  * what an administrator lists in neo.env, for example
    NEO_TURN_INNER_ALLOW=10.0.0.5:443,10.2.0.0/24:8080,[fd12::5]:443,127.0.0.1:5432

Refused: every other port of this server, private and link-local networks, and the
cloud's metadata addresses, which no setting opens, and the public IPv6 network this
server is plugged into. The rules look at the address a
connection really goes to, so a name that points to an inner address is refused too.

They live in one nftables table of their own (inet neo_turns). No other table is read
or changed, `remove` deletes that table and the files made here, and nothing else.
They are set again at boot and every five minutes: another tool may have emptied the
firewall, accounts are added, name servers change. NEO_TURN_FIREWALL=0 in neo.env
switches them off. This does NOT stop a turn from sending data to the internet.

What was done, or why it could not be, is in /run/neo-turn-firewall.json, which
Settings > Updates shows. Standard library only and it imports nothing of Neo: root
runs a private copy, because the Neo service can write Neo's code.
"""
import argparse
import grp
import ipaddress
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

LIB = "/usr/local/lib/neo-turn-firewall"
UNITS = "/etc/systemd/system"
STATE = "/run/neo-turn-firewall.json"
TABLE = "neo_turns"
NAME = "neo-turn-firewall"
WEB_PORT, STANDBY_PORT = 8443, 8444        # neo/core/units.py
OWN_PORTS = (21000, 21999)
PORTS_EACH = 10            # ports of one turn account, fewer when there are more accounts
KEYS = ("NEO_INNER_NETS", "NEO_TURN_FIREWALL", "NEO_TURN_INNER_ALLOW", "NEO_TURN_OWN_PORTS", "VULCAN_PORT",
        "NEO_ALLOW_SHARED_ACCOUNT", "ECHO_ALLOW_SHARED_ACCOUNT")    # neo/core/config.py: old name
NFT_DIRS = "/usr/sbin:/sbin:/usr/bin:/bin"

# Never opened, whatever the settings say. Azure, Alibaba and Oracle have some of their own.
METADATA4 = ("169.254.0.0/16", "168.63.129.16/32", "100.100.100.200/32", "192.0.0.192/32")
METADATA6 = ("fe80::/10", "fd00:ec2::/32", "fd20:ce::/32", "fd00:c1::/32")
INNER4 = ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "172.16.0.0/12",
          "192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/3")
# With the old ways to write an IPv4 address inside an IPv6 one.
INNER6 = ("::/96", "::ffff:0:0/96", "::ffff:0:0:0/96", "64:ff9b:1::/48", "2001::/32",
          "2002::/16", "fc00::/7", "fec0::/10", "ff00::/8")


def nat64(nets) -> list[str]:
    """The same IPv4 networks as a NAT64 gateway writes them."""
    base = int(ipaddress.ip_address("64:ff9b::"))
    return [str(ipaddress.ip_network((base + int(n.network_address), 96 + n.prefixlen)))
            for n in map(ipaddress.ip_network, nets)]


def _nets(names):
    return [ipaddress.ip_network(n) for n in names]


# ---------------------------------------------------------------- what this server has

def read_keys(path: str) -> dict:
    out = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                k, eq, v = line.strip().partition("=")
                k = k.removeprefix("export ").strip()
                if eq and k in KEYS:
                    out[k] = v.strip().strip("\"'")
    except OSError:
        pass
    return out


def accounts(group: str, service_user: str) -> tuple:
    """(gid or None, {uid}) of the turn accounts: the pool as neo/core/turn_user.py sees it."""
    try:
        g = grp.getgrnam(group)
    except KeyError:
        return None, set()
    users = [p for p in pwd.getpwall() if p.pw_gid == g.gr_gid or p.pw_name in g.gr_mem]
    if any(p.pw_gid == g.gr_gid and (p.pw_uid == 0 or p.pw_name == service_user) for p in users):
        raise SystemExit(f"group {group} is the main group of root or of Neo itself: not touched")
    return g.gr_gid, {p.pw_uid for p in users if p.pw_uid and p.pw_name != service_user}


def name_servers(path: str = "/etc/resolv.conf") -> list[str]:
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                w = line.split()
                if len(w) > 1 and w[0] == "nameserver":
                    try:
                        ip = ipaddress.ip_address(w[1].split("%")[0])
                    except ValueError:
                        continue
                    if str(ip) not in out:
                        out.append(str(ip))
    except OSError:
        pass
    return out


def own_nets6(path: str = "/proc/net/ipv6_route") -> list:
    """Public IPv6 networks this server is plugged into. At home that is every computer in
    the house, with only the router's rules between them and the world."""
    out = []
    try:
        with open(path, encoding="ascii") as f:
            rows = [x.split() for x in f]
    except OSError:
        return out
    for w in rows:
        if len(w) < 10 or w[9] == "lo" or int(w[4], 16) or int(w[8], 16) & 0x200:
            continue        # through a router, or a route that refuses
        net = ipaddress.ip_network((int(w[0], 16), int(w[1], 16)), strict=False)
        if 16 <= net.prefixlen < 128 and not any(net.overlaps(n) for n in _nets(INNER6 + METADATA6)):
            out.append(net)
    return list(ipaddress.collapse_addresses(out))


def listeners(proc: str = "/proc/net") -> dict:
    """{tcp port: {uid}} of everything that listens on this server."""
    out = {}
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(proc, name), encoding="ascii") as f:
                rows = f.read().splitlines()[1:]
        except OSError:
            continue
        for w in map(str.split, rows):
            if len(w) > 7 and w[3] == "0A":
                out.setdefault(int(w[1].rsplit(":", 1)[1], 16), set()).add(int(w[7]))
    return out


# ---------------------------------------------------------------- settings

def inner_nets(text: str) -> tuple:
    """NEO_INNER_NETS -> ([network], [what is wrong])."""
    good, bad = [], []
    for item in filter(None, re.split(r"[,\s]+", (text or "").strip())):
        try:
            net = ipaddress.ip_network(item.replace("[", "").replace("]", ""), strict=False)
        except ValueError:
            net = None
        if net is None or net.prefixlen < (8 if net.version == 4 else 16):
            bad.append(f"NEO_INNER_NETS: {item[:60]} is not a network like 203.0.113.0/24. Not used")
        else:
            good.append(net)
    return good, bad


def parse_allow(text: str, near=()) -> tuple:
    """NEO_TURN_INNER_ALLOW -> ([(network, port or None)], [what is wrong])."""
    good, bad = [], []
    for item in re.split(r"[,\s]+", text.strip()):
        if not item:
            continue
        m = re.fullmatch(r"\[([0-9a-fA-F:.]+)\](/\d{1,3})?(?::(\d{1,5}))?", item) \
            or re.fullmatch(r"([0-9.]+)(/\d{1,2})?(?::(\d{1,5}))?", item) \
            or re.fullmatch(r"([0-9a-fA-F:.]+)(/\d{1,3})?()", item)
        try:
            net = ipaddress.ip_network(m[1] + (m[2] or ""), strict=False)
            port = int(m[3]) if m[3] else None
        except (TypeError, ValueError):
            bad.append(f"{item[:80]}: not an address. Write 10.0.0.5:443, 10.0.0.0/24 or [fd12::5]:443")
            continue
        inner = _nets(INNER4 if net.version == 4 else INNER6) + [n for n in near if n.version == net.version]
        meta = _nets(METADATA4 if net.version == 4 else METADATA6)
        if port is not None and not 0 < port < 65536:
            bad.append(f"{item}: no such port")
        elif any(net.subnet_of(n) for n in meta):
            bad.append(f"{item}: a link-local or cloud metadata address is never opened")
        elif not any(net.subnet_of(n) for n in inner):
            bad.append(f"{item}: not an inner network, or larger than one")
        elif port is None and any(net.overlaps(n) for n in _nets(
                ["127.0.0.0/8"] if net.version == 4 else ["::1/128"])):
            bad.append(f"{item}: name one port of this server, like 127.0.0.1:5432")
        else:
            good.append((net, port))
    return good, bad


def own_range(text: str) -> tuple:
    """NEO_TURN_OWN_PORTS -> ((low, high), what is wrong or None)."""
    if not text.strip():
        return OWN_PORTS, None
    m = re.fullmatch(r"(\d{4,5})-(\d{4,5})", text.strip())
    if m and 1024 <= int(m[1]) <= int(m[2]) <= 65535:
        return (int(m[1]), int(m[2])), None
    return OWN_PORTS, "NEO_TURN_OWN_PORTS: write low-high, above 1023. Not used"


def shares(uids, lo: int, hi: int) -> dict:
    """{uid: (first, last)}: every account's own part of the range, by its place in the list.
    A later account has a higher number, so it does not move the others. More accounts than
    ports: the last ones have none."""
    each = min(PORTS_EACH, max(1, (hi - lo + 1) // max(1, len(uids))))
    return {u: (lo + i * each, lo + (i + 1) * each - 1) for i, u in enumerate(sorted(uids))
            if lo + (i + 1) * each - 1 <= hi}


def gather(conf: dict, env=None, heard=None, dns=None, near=None) -> dict:
    """Everything the rules depend on, read now."""
    env = read_keys(conf["env_file"]) if env is None else env
    heard = listeners() if heard is None else heard
    gid, uids = accounts(conf["group"], conf["service_user"])
    named, odd = inner_nets(env.get("NEO_INNER_NETS", ""))
    near = [*(own_nets6() if near is None else near), *named]
    allow, problems = parse_allow(env.get("NEO_TURN_INNER_ALLOW", ""), near)
    problems += odd
    (lo, hi), wrong = own_range(env.get("NEO_TURN_OWN_PORTS", ""))
    problems += [wrong] if wrong else []
    try:
        svc = {pwd.getpwnam(conf["service_user"]).pw_uid}
    except KeyError:
        svc = set()
    port = env.get("VULCAN_PORT", "")
    port = int(port) if re.fullmatch("[0-9]{1,5}", port) and 0 < int(port) < 65536 else WEB_PORT
    neo = [port] + [p for p in (STANDBY_PORT,) if p != port and heard.get(p, set()) <= svc]
    part = shares(uids, lo, hi)
    # Whoever else listens there, another turn account too, is not who this one means to call.
    taken = sorted(p for u, (a, b) in part.items() for p in range(a, b + 1)
                   if heard.get(p, set()) - {u})
    if len(part) < len(uids):
        problems.append(f"NEO_TURN_OWN_PORTS has too few ports: {len(uids) - len(part)} turn "
                        "accounts have none for a test server")
    if taken:
        problems.append("in use by another program or account, so refused to turns: port "
                        + ", ".join(map(str, taken)))
    if hi - lo >= 1000:
        problems.append("NEO_TURN_OWN_PORTS is wide: a port another program opens there is open "
                        "to turns until the next check, at most five minutes later")
    return {"gid": gid, "uids": sorted(uids), "neo": neo, "allow": allow, "problems": problems,
            "near": near,
            "own": {u: [p for p in range(a, b + 1) if p not in taken] for u, (a, b) in part.items()},
            "shares": part, "own_range": [lo, hi],
            "dns": name_servers() if dns is None else dns,
            "refused": sorted(p for p, who in heard.items()
                              if p not in neo and p != 53 and who - uids
                              and not any(n.is_loopback and q == p for n, q in allow))}


# ---------------------------------------------------------------- the rules

def _ports(ports) -> str:
    out, ports = [], sorted(set(ports))
    while ports:
        n = 1
        while n < len(ports) and ports[n] == ports[0] + n:
            n += 1
        out.append(str(ports[0]) if n == 1 else f"{ports[0]}-{ports[n - 1]}")
        ports = ports[n:]
    return "{ " + ", ".join(out) + " }"


def rules(g: dict) -> str:
    """The whole table as nft text. Loading it replaces the old one in one step."""
    def fam(net):
        return "ip" if net.version == 4 else "ip6"

    def block(names):
        return "{ " + ", ".join(names) + " }"
    who = [f"meta skuid {block(map(str, g['uids']))} goto turn"] if g["uids"] else []
    who.append(f"meta skgid {g['gid']} goto turn")
    # Answers to somebody else's connection. What a turn sends on its own is looked at packet
    # by packet: a connection opened before the rules, or past them, ends here.
    r = ["ct state established ct direction reply accept"]
    for s in g["dns"]:
        ip = ipaddress.ip_address(s)
        r += [f"{fam(ip)} daddr {ip} {p} dport 53 accept" for p in ("udp", "tcp")]
        if s == "127.0.0.11":       # Docker's name server: Docker has moved it to another port by now
            r.append(f"ct original ip daddr {s} ct original proto-dst 53 accept")
    r += [f"ip daddr {block(METADATA4)} goto refuse",
          f"ip6 daddr {block(list(METADATA6) + nat64(METADATA4))} goto refuse",
          f"ip daddr 127.0.0.1 tcp dport {_ports(g['neo'])} accept"]
    for uid, own in g["own"].items():
        r += [f"meta skuid {uid} {to} tcp dport {_ports(own)} accept"
              for to in ("ip daddr 127.0.0.1", "ip6 daddr ::1") if own]
    for net, port in g["allow"]:
        r.append(f"{fam(net)} daddr {net} " + (f"tcp dport {port} accept" if port else "accept"))
    r += [f"ip daddr {block(INNER4)} goto refuse",
          f"ip6 daddr {block(list(INNER6) + nat64(INNER4))} goto refuse",
          # What is left has a public address. This server's own public address is still this server.
          "fib daddr type local tcp dport { 80, 443 } accept",
          "fib daddr type { local, broadcast, anycast, multicast } goto refuse",
          'oifname "lo" goto refuse']
    # Merged: nft takes no set whose networks overlap, and then no rule at all stands.
    near4 = [str(n) for n in ipaddress.collapse_addresses(n for n in g["near"] if n.version == 4)]
    near6 = [str(n) for n in ipaddress.collapse_addresses(
        [n for n in g["near"] if n.version == 6] + _nets(nat64(near4)))]
    if near4:
        r.append(f"ip daddr {block(near4)} goto refuse")
    if near6:
        r.append(f"ip6 daddr {block(near6)} goto refuse")
    body = {"out": ["type filter hook output priority 0; policy accept;", *who], "turn": r,
            "refuse": ["meta l4proto tcp reject with tcp reset",
                       "reject with icmpx type admin-prohibited"]}
    chains = "".join(f"  chain {n} {{\n" + "".join(f"    {x}\n" for x in body[n]) + "  }\n"
                     for n in ("refuse", "turn", "out"))
    return (f"table inet {TABLE}\ndelete table inet {TABLE}\n"
            f"table inet {TABLE} {{\n{chains}}}\n")


# ---------------------------------------------------------------- doing it

def nft_path():
    return shutil.which("nft", path=NFT_DIRS)


def _nft(args, run, text=None):
    exe = nft_path()
    if not exe:
        return "nftables is not installed here (apt-get install nftables)"
    try:
        r = run([exe, *args], input=text, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    if r.returncode == 0:
        return ""
    why = (r.stderr or r.stdout or f"exit {r.returncode}").strip().splitlines()[0][:300]
    if "not permitted" in why.lower():
        why += " (in a container: it was started without the right to set a firewall, NET_ADMIN)"
    return why


def drop_table(run) -> str:
    """Delete our table; no table is fine too."""
    return _nft(["-f", "-"], run, f"table inet {TABLE}\ndelete table inet {TABLE}\n")


def write_state(state: dict, path: str) -> dict:
    state = {"at": int(time.time()), **state}
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".neo-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f)
        os.fchmod(f.fileno(), 0o644)
    os.replace(tmp, path)
    return state


def apply(conf: dict, *, run=subprocess.run, state_path: str = STATE, **have) -> dict:
    """Set the rules for what is true now, and write down what came of it."""
    env = have.pop("env", None)
    env = read_keys(conf["env_file"]) if env is None else env

    def off(why, by_admin=False, drop=True):
        # Rules for accounts that no turn uses must not stay: Linux gives their numbers out again.
        left = drop_table(run) if drop and nft_path() else ""
        why += f", and the old rules could not be taken away: {left}" if left else ""
        return write_state({"on": False, "by_admin": by_admin, "why": why}, state_path)
    if env.get("NEO_TURN_FIREWALL", "").lower() in ("0", "off", "false", "no"):
        return off("switched off by NEO_TURN_FIREWALL in neo.env", True)
    if env.get("NEO_ALLOW_SHARED_ACCOUNT", env.get("ECHO_ALLOW_SHARED_ACCOUNT", "")).strip().lower() \
            in ("1", "on", "true", "yes"):      # counts even when the accounts exist (turn_user.enabled)
        return off("turns run under Neo's own account (NEO_ALLOW_SHARED_ACCOUNT), and rules for "
                   "that account would stop Neo itself", True)
    try:
        g = gather(conf, env, **have)
    except SystemExit as e:
        return off(str(e))
    except Exception as e:  # noqa: BLE001 - never leave an old "on" standing
        return off(f"the rules could not be worked out: {type(e).__name__}: {e}", drop=False)
    if g["gid"] is None or not g["uids"]:
        return off(f"there are no turn accounts (group {conf['group']})")
    why = _nft(["-f", "-"], run, rules(g))
    if why:
        return off(why, drop=False)     # rules from before, if any, are better than none
    return write_state({
        "on": True, "accounts": len(g["uids"]), "neo_ports": g["neo"], "own_ports": g["own_range"],
        "account_ports": {str(u): list(r) for u, r in g["shares"].items()},
        "dns": g["dns"], "refused_ports": g["refused"], "problems": g["problems"],
        "allowed": [f"{n if n.num_addresses > 1 else n.network_address}"
                    + (f" port {p}" if p else " (every port)") for n, p in g["allow"]]}, state_path)


def say(s: dict) -> str:
    if not s["on"]:
        return (f"NOT ON: {s['why']}. A turn can reach this server's inner network and the "
                "cloud's metadata address")
    out = [f"on for {s['accounts']} turn accounts: inner networks and metadata addresses are refused",
           "open on this server: port " + ", ".join(map(str, s["neo_ports"]))
           + " (Neo), {}-{} (test servers, each turn account its own part)".format(*s["own_ports"]),
           "refused on this server, now in use: port "
           + (", ".join(map(str, s["refused_ports"])) or "none")]
    out += [f"opened by an administrator: {a}" for a in s["allowed"]]
    return "\n".join(out + [f"WARNING: {p}" for p in s["problems"]])


RUN = f"/usr/bin/python3 -I {LIB}/turn_firewall.py apply"
UNIT_FILES = {
    f"{NAME}.service": f"""# Neo: keep turns off this server's inner networks (tools/turn_firewall.py).
[Unit]
Description=Neo turn firewall
After=nftables.service ufw.service firewalld.service systemd-resolved.service
Before=neo-web.service neo-sessions.service cron.service atd.service
PartOf=nftables.service
ReloadPropagatedFrom=nftables.service

[Service]
Type=oneshot
TimeoutStartSec=90
RemainAfterExit=yes
ExecStart={RUN}
ExecReload={RUN}

[Install]
WantedBy=multi-user.target
""",
    f"{NAME}-refresh.service": f"""[Unit]
Description=Neo turn firewall, set again

[Service]
Type=oneshot
TimeoutStartSec=90
ExecStart={RUN}
LogLevelMax=warning
""",
    f"{NAME}-refresh.timer": """[Unit]
Description=Neo turn firewall, every five minutes

[Timer]
OnBootSec=30s
OnUnitActiveSec=5min
AccuracySec=10s

[Install]
WantedBy=timers.target
""",
}


def _own_dir(path: str, owner: int) -> None:
    """PATH is a real folder of OWNER that nobody else can write. Made if missing."""
    try:
        os.mkdir(path, 0o755)
        os.chmod(path, 0o755)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022:
        raise SystemExit(f"{path} is a link, or somebody other than root can change it: not touched")


def _put(folder: str, name: str, body: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".neo-")
    with os.fdopen(fd, "wb") as f:
        f.write(body)
        os.fchmod(f.fileno(), 0o644)
    os.replace(tmp, os.path.join(folder, name))


def _systemctl(run, *args) -> str:
    try:
        r = run(["systemctl", *args], capture_output=True, text=True, timeout=120)
        return "" if r.returncode == 0 else (r.stderr or r.stdout or "failed").strip()[:300]
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)


def install(conf: dict, *, run=subprocess.run, owner: int = 0, lib: str = LIB, units: str = UNITS,
            booted: str = "/run/systemd/system", source: str = __file__, **kw) -> tuple:
    """Our copy, the boot unit and the timer, then the rules. (state, what will not last)."""
    with open(source, "rb") as f:
        body = f.read()
    _own_dir(lib, owner)
    _put(lib, "turn_firewall.py", body)
    _put(lib, "config.json", json.dumps(conf).encode())
    lasting = ""
    if not os.path.isdir(booted) or not os.path.isdir(units):
        lasting = f"no systemd here, so nothing sets the rules again after a restart: run  {RUN}  at every start"
    else:
        for name, text in UNIT_FILES.items():
            _put(units, name, text.encode())
        lasting = (_systemctl(run, "daemon-reload")
                   or _systemctl(run, "enable", f"{NAME}.service")
                   or _systemctl(run, "enable", "--now", f"{NAME}-refresh.timer"))
        if lasting:
            lasting = f"the rules will not come back after a restart: {lasting}"
    state = apply(conf, run=run, **kw)
    if not lasting:      # running, so a restart of nftables.service sets the rules again
        _systemctl(run, "start", f"{NAME}.service")
    return state, lasting


def remove(*, run=subprocess.run, lib: str = LIB, units: str = UNITS, state_path: str = STATE) -> str:
    """Only what install made. '' or why the rules are still there."""
    if any(os.path.lexists(os.path.join(units, n)) for n in UNIT_FILES):
        _systemctl(run, "disable", "--now", f"{NAME}-refresh.timer", f"{NAME}.service")
        _systemctl(run, "stop", f"{NAME}-refresh.service")      # one that runs now would set them again
        for n in UNIT_FILES:
            if os.path.lexists(os.path.join(units, n)):
                os.unlink(os.path.join(units, n))
        _systemctl(run, "daemon-reload")
    left = drop_table(run) if nft_path() else ""
    for p in (state_path, os.path.join(lib, "config.json"), os.path.join(lib, "turn_firewall.py")):
        if os.path.lexists(p):
            os.unlink(p)
    if os.path.isdir(lib) and not os.listdir(lib):
        os.rmdir(lib)
    return left


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Keep Neo's turns off this server's inner networks.")
    ap.add_argument("do", choices=("install", "apply", "remove", "show"))
    ap.add_argument("--env-file")
    ap.add_argument("--group")
    ap.add_argument("--service-user")
    a = ap.parse_args(argv)
    conf = {"env_file": "/etc/neo/neo.env", "group": "neo-turns", "service_user": "neo"}  # install-path-ok: the installer's default
    try:
        with open(os.path.join(LIB, "config.json"), encoding="utf-8") as f:
            conf.update(json.load(f))
    except (OSError, ValueError):
        pass
    conf.update({k: v for k, v in (("env_file", a.env_file), ("group", a.group),
                                   ("service_user", a.service_user)) if v})
    if a.do == "show":
        g = gather(conf)
        print(rules(g) if g["gid"] is not None else f"no group {conf['group']} here")
        return 0
    if os.geteuid() != 0:
        raise SystemExit("run as root")
    if a.do == "remove":
        left = remove()
        print(f"the rules are still there: {left}" if left else "removed")
        return 1 if left else 0
    lasting = ""
    if a.do == "install":
        state, lasting = install(conf)
    else:
        state = apply(conf)
    ok = (state["on"] or state.get("by_admin")) and not lasting
    print(say(state), file=sys.stdout if ok else sys.stderr)
    if lasting:
        print(f"WARNING: {lasting}", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
