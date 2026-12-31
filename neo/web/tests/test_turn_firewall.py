"""Turns are kept off the server's inner networks (tools/turn_firewall.py).

No firewall is touched: nft and systemctl are stand-ins, and a small reader of the rule
text below answers what the kernel would do with one connection. That the kernel takes
the text as it is has to be shown on a real server.
"""
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for _p in (str(ROOT), str(ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import turn_firewall as F  # noqa: E402

SVC, TURN, OTHER, GID, PUBLIC = 500, 901, 1000, 990, "203.0.113.7"
CONF = {"group": "neo-turns", "service_user": "neo"}


@pytest.fixture
def box(monkeypatch, tmp_path):
    """A server with a Neo account, two turn accounts, and one that is only a member."""
    def pw(name, uid, gid):
        return types.SimpleNamespace(pw_name=name, pw_uid=uid, pw_gid=gid)
    people = [pw("root", 0, 0), pw("neo", SVC, SVC), pw("neo-turn-01", TURN, GID),
              pw("neo-turn-02", 902, GID), pw("old-turn", 903, 903), pw("alex", OTHER, OTHER)]
    group = types.SimpleNamespace(gr_name="neo-turns", gr_gid=GID, gr_mem=["neo", "old-turn"])

    def getgrnam(n):
        if n != "neo-turns":
            raise KeyError(n)
        return group
    monkeypatch.setattr(F, "pwd", types.SimpleNamespace(
        getpwall=lambda: people, getpwnam=lambda n: {p.pw_name: p for p in people}[n]))
    monkeypatch.setattr(F, "grp", types.SimpleNamespace(getgrnam=getgrnam))
    monkeypatch.setattr(F, "nft_path", lambda: "/usr/sbin/nft")
    return types.SimpleNamespace(people=people, state=str(tmp_path / "state.json"))


def _g(env=None, heard=None, dns=("127.0.0.53",), near=()):
    return F.gather(CONF, env or {}, heard or {}, list(dns), list(near))


def verdict(text, to, port, uid=TURN, gid=GID, proto="tcp", local=(PUBLIC,)):
    """What the rules do with a new connection of UID to TO."""
    chains = {n: [x.strip() for x in b.strip().splitlines()]
              for n, b in re.findall(r"  chain (\w+) \{\n(.*?)\n  \}", text, re.S)}
    ip = ipaddress.ip_address(to)
    here = ip.is_loopback or to in local

    def among(spec, value):
        for x in spec.strip("{ }").split(", "):
            lo, _, hi = x.partition("-")
            if int(lo) <= value <= int(hi or lo):
                return True
        return False

    def walk(name):
        for r in chains[name]:
            if r.startswith("type filter") or r.startswith("ct "):
                continue
            m = re.fullmatch(r"(?:meta (skuid|skgid) (\{.*?\}|\d+) ?)?(?:(ip6?) daddr (\{.*?\}|\S+) ?)?"
                             r"(?:(fib) daddr type (\{.*?\}|\w+) ?)?(?:oifname \"(lo)\" ?)?"
                             r"(?:meta l4proto (tcp) ?)?(?:(tcp|udp) dport (\{.*?\}|\d+) ?)?"
                             r"(accept|goto \w+|reject with .+)", r)
            assert m, f"a rule this reader does not know: {r}"
            who, ids, fam, nets, fib, kinds, lo, l4, l4p, ports, what = m.groups()
            if who and not among(ids, uid if who == "skuid" else gid):
                continue
            if fam and (ip.version != (4 if fam == "ip" else 6) or not any(
                    ip in ipaddress.ip_network(n) for n in nets.strip("{ }").split(", "))):
                continue
            if fib and not here:
                assert "local" in kinds
                continue
            if (lo and not here) or (l4 and proto != l4) \
                    or (l4p and (proto != l4p or not among(ports, port))):
                continue
            return walk(what[5:]) if what.startswith("goto") else what.split()[0]
        return "accept"
    return walk("out")


INNER = ["169.254.169.254", "169.254.170.2", "168.63.129.16", "100.100.100.200", "10.0.0.5",
         "172.16.0.1", "172.31.255.254", "192.168.1.1", "100.64.0.1", "0.0.0.0", "127.0.0.2",
         "224.0.0.251", "255.255.255.255", "fd00:ec2::254", "fd20:ce::254", "fe80::1", "fd12::5",
         "::", "::1", "::ffff:10.0.0.5", "64:ff9b::a9fe:a9fe", "64:ff9b::a00:5", "2002:a00:5::1",
         "ff02::1"]


@pytest.mark.parametrize("proto", ["tcp", "udp"])
@pytest.mark.parametrize("to", INNER)
def test_a_turn_is_refused_inside_and_others_are_not(box, to, proto):
    text = F.rules(_g())
    for port in (22, 53, 80, 443, 5432):
        assert verdict(text, to, port, proto=proto) == "reject"
        for uid, gid in ((0, 0), (SVC, SVC), (OTHER, OTHER)):
            assert verdict(text, to, port, uid, gid, proto) == "accept"


def test_what_a_turn_needs_still_works(box):
    text = F.rules(_g(dns=["127.0.0.53", "10.0.0.2", "169.254.169.254"]))
    for to in ("93.184.216.34", "8.8.8.8", "2606:4700::1111", "192.0.1.1", "172.32.0.1"):
        assert verdict(text, to, 443) == "accept" and verdict(text, to, 53, proto="udp") == "accept"
    assert verdict(text, "127.0.0.1", 8443) == "accept"
    assert verdict(text, "127.0.0.1", 21005) == verdict(text, "::1", 21005) == "accept"
    for ns in ("127.0.0.53", "10.0.0.2", "169.254.169.254"):    # some clouds: both in one address
        assert verdict(text, ns, 53, proto="udp") == verdict(text, ns, 53) == "accept"
        assert verdict(text, ns, 80) == "reject"


def test_other_programs_on_this_server_are_refused_by_every_address(box):
    text = F.rules(_g())
    for to in ("127.0.0.1", "::1", PUBLIC):
        for port in (22, 5432, 6379, 8085, 18500, 40000):
            assert verdict(text, to, port) == "reject", (to, port)
    assert verdict(text, PUBLIC, 443) == "accept" and verdict(text, "127.0.0.1", 443) == "reject"


def test_an_account_by_group_alone_and_by_membership_alone(box):
    text = F.rules(_g())
    assert verdict(text, "10.0.0.5", 80, uid=950, gid=GID) == "reject"      # made a minute ago
    assert verdict(text, "10.0.0.5", 80, uid=903, gid=903) == "reject"
    box.people.append(types.SimpleNamespace(pw_name="x", pw_uid=0, pw_gid=GID))
    with pytest.raises(SystemExit):
        _g()


def test_an_admin_opens_a_named_inner_address_and_nothing_next_to_it(box):
    g = _g({"NEO_TURN_INNER_ALLOW": "10.0.0.5:443, 10.2.0.0/24:8080,[fd12::5]:443 127.0.0.1:5432,192.168.7.9"},
           {5432: {70}, 6379: {71}})
    text = F.rules(g)
    assert not g["problems"] and g["refused"] == [6379]
    for to, port in (("10.0.0.5", 443), ("10.2.0.77", 8080), ("fd12::5", 443), ("127.0.0.1", 5432),
                     ("192.168.7.9", 22)):
        assert verdict(text, to, port) == "accept", to
    for to, port in (("10.0.0.5", 80), ("10.0.0.6", 443), ("10.2.1.1", 8080), ("127.0.0.1", 6379)):
        assert verdict(text, to, port) == "reject", to


@pytest.mark.parametrize("bad", [
    "169.254.169.254", "169.254.0.0/16", "168.63.129.16:80", "[fd00:ec2::254]:80", "fe80::1", "0.0.0.0/0",
    "::/0", "8.8.8.8", "127.0.0.1", "::1", "127.0.0.0/8", "::/96", "[fd00:c1::a9fe:a9fe]:80", "10.0.0.5:0", "10.0.0.5:70000", "tool.corp",
    "10.0.0.5;", "10.0.0.5:443}accept", "10.0.0.5/99", "[10.0.0.5", "10.0.0.5:443 # tool"])
def test_a_bad_or_dangerous_entry_is_named_and_opens_nothing(box, bad):
    g = _g({"NEO_TURN_INNER_ALLOW": bad})
    assert g["problems"], bad
    clean = F.rules(_g())
    if bad != "10.0.0.5:443 # tool":
        assert F.rules(g) == clean


@pytest.mark.parametrize("net", ["fc00::/7", "10.0.0.0/8", "100.64.0.0/10", "[::ffff:0:0]/96"])
def test_metadata_stays_shut_inside_a_wide_opening(box, net):
    text = F.rules(_g({"NEO_TURN_INNER_ALLOW": net}))
    for to in ("169.254.169.254", "fd00:ec2::254", "fd20:ce::254", "100.100.100.200"):
        assert verdict(text, to, 80) == "reject"


def test_the_own_ports_leave_out_what_another_account_holds(box):
    g = _g({"NEO_TURN_OWN_PORTS": "30000-32000"}, {30005: {70}, 30006: {TURN}, 30007: {902}, 8444: {OTHER}})
    text = F.rules(g)
    assert verdict(text, "127.0.0.1", 30005) == "reject" and verdict(text, "127.0.0.1", 30006) == "accept"
    assert verdict(text, "127.0.0.1", 30007) == "reject"     # another turn sits on this one's port
    assert verdict(text, "127.0.0.1", 21000) == "reject"
    assert verdict(text, "127.0.0.1", 8444) == "reject"      # not Neo's standby: someone else's
    assert any("30005" in p for p in g["problems"]) and any("wide" in p for p in g["problems"])
    for bad in ("80-90", "5-1", "30000", "30000-99999"):
        g = _g({"NEO_TURN_OWN_PORTS": bad})
        assert g["own_range"] == [21000, 21999] and g["problems"]


def test_one_accounts_test_server_is_shut_to_every_other_turn(box):
    g = _g()
    text = F.rules(g)
    assert g["shares"] == {901: (21000, 21009), 902: (21010, 21019), 903: (21020, 21029)}
    for owner, (lo, hi) in g["shares"].items():
        for to in ("127.0.0.1", "::1"):
            for port in (lo, hi):
                for uid in (901, 902, 903, 950):        # 950: only the group, no share yet
                    assert verdict(text, to, port, uid=uid) == (
                        "accept" if uid == owner else "reject"), (to, port, uid)
    assert verdict(text, "127.0.0.1", 21030) == "reject"
    assert all(verdict(text, "127.0.0.1", 8443, uid=u) == "accept" for u in (901, 902, 903, 950))


def test_shares_never_overlap_and_a_new_account_moves_nobody():
    for n, lo, hi in ((16, 21000, 21999), (100, 21000, 21999), (101, 21000, 21999), (5, 30000, 30003),
                      (3, 30000, 30099), (0, 21000, 21999)):
        part = F.shares(range(900, 900 + n), lo, hi)
        ports = [p for a, b in part.values() for p in range(a, b + 1)]
        assert len(ports) == len(set(ports)) and all(lo <= p <= hi for p in ports)
        assert len(part) == min(n, hi - lo + 1)
    assert F.shares([901, 902], 21000, 21999).items() <= F.shares([901, 902, 950], 21000, 21999).items()


def test_too_few_ports_is_said(box):
    g = _g({"NEO_TURN_OWN_PORTS": "30000-30001"})
    assert len(g["own"]) == 2 and any("too few" in p for p in g["problems"])


def test_a_turn_is_told_its_ports(box, monkeypatch, tmp_path):
    from neo.core import turn_user
    state = tmp_path / "fw.json"
    monkeypatch.setattr(turn_user, "FIREWALL_STATE", state)
    monkeypatch.setattr(turn_user, "pwd", F.pwd)
    assert turn_user.own_ports("neo-turn-02") == turn_user.ANY_PORTS
    F.apply(CONF, run=lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="", stderr=""),
            state_path=str(state), env={}, heard={}, dns=[], near=[])
    assert turn_user.own_ports("neo-turn-02") == "21010-21019"
    state.write_text('{"on": true}')            # an older firewall, or a brand new account
    assert turn_user.own_ports("neo-turn-02") == "none"
    state.write_text('{"on": false}')
    assert turn_user.own_ports("neo-turn-02") == turn_user.ANY_PORTS


def test_the_public_ipv6_network_next_door_is_refused_unless_opened(box, tmp_path):
    def row(net, via="0" * 32, flags="00000001", dev="eth0"):
        n = ipaddress.ip_network(net)
        return (f"{int(n.network_address):032x} {n.prefixlen:02x} {'0' * 32} 00 {via} 00000100 "
                f"00000001 00000000 {flags} {dev}\n")
    p = tmp_path / "ipv6_route"
    p.write_text(row("2a02:db8:1::/64") + row("2a02:db8::/32") + row("2a02:db9::/32", via="fe80" + "0" * 27 + "1")
                 + row("fe80::/64") + row("::/0", dev="lo") + row("2a02:dba::/64", flags="00200200")
                 + row("2a02:db8:1::7/128") + row("fd12::/64"))
    near = F.own_nets6(str(p))
    assert [str(n) for n in near] == ["2a02:db8::/32"] and F.own_nets6(str(p) + "-none") == []
    text = F.rules(_g(near=near))
    me = ("2a02:db8:1::7",)
    assert verdict(text, "2a02:db8:1::9", 445) == "reject" and verdict(text, "2a02:db9::1", 443) == "accept"
    assert verdict(text, me[0], 443, local=me) == "accept"
    g = _g({"NEO_TURN_INNER_ALLOW": "[2a02:db8:1::9]:445"}, near=near)
    assert not g["problems"] and verdict(F.rules(g), "2a02:db8:1::9", 445) == "accept"


def test_a_turns_own_packets_are_looked_at_every_time(box):
    """A connection opened before the rules were there does not live on."""
    est = [x for x in F.rules(_g()).splitlines() if "established" in x]
    assert [x.strip() for x in est] == ["ct state established ct direction reply accept"]


def test_only_our_own_table_is_named(box):
    text = F.rules(_g({"NEO_TURN_INNER_ALLOW": "10.0.0.5:443"}, dns=["127.0.0.11"]))
    assert text.startswith("table inet neo_turns\ndelete table inet neo_turns\ntable inet neo_turns {\n")
    assert len(re.findall(r"\btable\b", text)) == 3 and "flush" not in text and " mark " not in text
    assert "policy accept" in text and text.count("{") == text.count("}")
    assert "ct original ip daddr 127.0.0.11 ct original proto-dst 53 accept" in text
    assert "ct original" not in F.rules(_g())


def test_the_servers_files_are_read(tmp_path):
    (tmp_path / "resolv.conf").write_text(
        "# x\nnameserver 127.0.0.53\nnameserver fe80::1%eth0\nnameserver $(id)\nnameserver\nsearch a\n")
    assert F.name_servers(str(tmp_path / "resolv.conf")) == ["127.0.0.53", "fe80::1"]
    (tmp_path / "tcp").write_text(
        "head\n 0: 0100007F:1538 00000000:0000 0A 0:0 00:0 0 70 0 1\n 1: 0100007F:1539 0:0 01 0:0 00:0 0 70 0 1\n")
    (tmp_path / "tcp6").write_text("head\n 0: 00000000000000000000000000000000:1538 0:0 0A 0:0 00:0 0 0 0 1\n")
    assert F.listeners(str(tmp_path)) == {5432: {70, 0}}
    (tmp_path / "neo.env").write_text("export VULCAN_PORT='9000'\nSECRET=x\nNEO_TURN_FIREWALL=\"0\"\n")
    assert F.read_keys(str(tmp_path / "neo.env")) == {"VULCAN_PORT": "9000", "NEO_TURN_FIREWALL": "0"}


# --- setting and removing ------------------------------------------------------

def _run(calls, rc=0, err="", only=""):
    def run(argv, **kw):
        calls.append((argv, kw.get("input")))
        bad = rc and only in " ".join(argv)
        return subprocess.CompletedProcess(argv, rc if bad else 0, "", err if bad else "")
    return run


def _apply(box, env=None, calls=None, have=None, **kw):
    have = have or {}
    return F.apply(CONF, run=_run([] if calls is None else calls, **kw), state_path=box.state,
                   env=env or {}, heard={5432: {70}}, dns=["127.0.0.53"], near=[], **have)


def test_apply_loads_the_table_and_the_status_page_shows_it(box):
    from neo.web.routes import neo_updates as R
    calls = []
    s = _apply(box, {"NEO_TURN_INNER_ALLOW": "10.0.0.5:443"}, calls)
    assert [c[0] for c in calls] == [["/usr/sbin/nft", "-f", "-"]] and "chain turn" in calls[0][1]
    shown = R.turn_firewall(box.state)
    assert shown == s and shown["on"] and shown["accounts"] == 3
    assert shown["allowed"] == ["10.0.0.5 port 443"] and shown["refused_ports"] == [5432]
    assert os.stat(box.state).st_mode & 0o777 == 0o644
    Path(box.state).write_text(json.dumps({**s, "at": time.time() - 3600}))
    assert not R.turn_firewall(box.state)["on"]
    for junk in ("", "[]", '{"on": true}', '{"on": true, "at": "x"}'):
        Path(box.state).write_text(junk)
        assert not R.turn_firewall(box.state)["on"]
    assert not R.turn_firewall(box.state + "-none")["on"]


@pytest.mark.parametrize("case,words", [
    ("no nft", "nftables is not installed"), ("container", "NET_ADMIN"), ("shared", "stop Neo itself"),
    ("no accounts", "no turn accounts"), ("off", "NEO_TURN_FIREWALL")])
def test_when_the_rules_cannot_be_set_it_says_so(box, monkeypatch, case, words):
    env, kw, calls = {}, {}, []
    if case == "no nft":
        monkeypatch.setattr(F, "nft_path", lambda: None)
    elif case == "container":
        kw = {"rc": 1, "err": "Error: Operation not permitted"}
    elif case == "off":
        env = {"NEO_TURN_FIREWALL": "0"}
    else:
        box.people[:] = box.people[:2]
        env = {"NEO_ALLOW_SHARED_ACCOUNT": "1"} if case == "shared" else {}
    s = _apply(box, env, calls, **kw)
    assert s["on"] is False and words in s["why"] and F.say(s).startswith("NOT ON")
    assert json.loads(Path(box.state).read_text())["on"] is False
    if case == "off":
        assert calls[0][1] == "table inet neo_turns\ndelete table inet neo_turns\n"


def test_a_shared_account_is_off_even_when_the_accounts_exist(box):
    for k in ("NEO_ALLOW_SHARED_ACCOUNT", "ECHO_ALLOW_SHARED_ACCOUNT"):
        calls = []
        s = _apply(box, {k: "1"}, calls)
        assert not s["on"] and "stop Neo itself" in s["why"]
        assert calls[0][1] == "table inet neo_turns\ndelete table inet neo_turns\n"
    assert _apply(box, {"NEO_ALLOW_SHARED_ACCOUNT": "0", "ECHO_ALLOW_SHARED_ACCOUNT": "1"})["on"]


def test_old_rules_go_when_the_accounts_are_gone_and_a_crash_is_not_on(box, monkeypatch):
    assert _apply(box, {"VULCAN_PORT": "\u00b2"})["neo_ports"] == [8443, 8444]
    box.people[:] = box.people[:2]
    calls = []
    assert not _apply(box, {}, calls)["on"] and "delete table" in calls[0][1] and "chain" not in calls[0][1]
    monkeypatch.setattr(F, "gather", lambda *a, **k: 1 / 0)
    s = _apply(box)
    assert not s["on"] and "ZeroDivisionError" in s["why"]


def _install(box, tmp_path, calls, **kw):
    for d in ("units", "booted"):
        (tmp_path / d).mkdir(exist_ok=True)
    return F.install(CONF, run=_run(calls, **kw), owner=os.getuid(), lib=str(tmp_path / "lib"),
                     units=str(tmp_path / "units"), booted=str(tmp_path / "booted"),
                     state_path=box.state, env={}, heard={}, dns=[], near=[])


def test_install_lasts_over_a_restart_and_remove_takes_all_of_it_away(box, tmp_path):
    (tmp_path / "units").mkdir()
    (tmp_path / "units" / "other.service").write_text("theirs")
    calls = []
    for _ in range(2):      # an update runs it again
        state, lasting = _install(box, tmp_path, calls)
        assert state["on"] and not lasting
    done = [" ".join(c[0]) for c in calls]
    assert "systemctl enable neo-turn-firewall.service" in done
    assert "systemctl enable --now neo-turn-firewall-refresh.timer" in done
    assert (tmp_path / "lib/turn_firewall.py").read_bytes() == Path(F.__file__).read_bytes()
    assert json.loads((tmp_path / "lib/config.json").read_text()) == CONF
    for p in [*(tmp_path / "lib").iterdir(), *(tmp_path / "units").glob("neo-*")]:
        assert not p.stat().st_mode & 0o022
    calls.clear()
    assert F.remove(run=_run(calls), lib=str(tmp_path / "lib"), units=str(tmp_path / "units"),
                    state_path=box.state) == ""
    assert [p.name for p in (tmp_path / "units").iterdir()] == ["other.service"]
    assert not (tmp_path / "lib").exists() and not os.path.exists(box.state)
    nft = [c for c in calls if "nft" in c[0][0]]
    assert nft == [(["/usr/sbin/nft", "-f", "-"], "table inet neo_turns\ndelete table inet neo_turns\n")]


def test_install_says_when_it_will_not_last(box, tmp_path):
    _s, lasting = _install(box, tmp_path, [], rc=1, err="bus is gone", only="systemctl enable")
    assert "after a restart" in lasting and "bus is gone" in lasting
    state, lasting = F.install(CONF, run=_run([]), owner=os.getuid(), lib=str(tmp_path / "lib"),
                               units=str(tmp_path / "units"), booted=str(tmp_path / "nope"),
                               state_path=box.state, env={}, heard={}, dns=[], near=[])
    assert state["on"] and "no systemd" in lasting


def test_install_refuses_a_folder_that_is_a_link_or_open_to_others(box, tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "lib").symlink_to(tmp_path / "real")
    with pytest.raises(SystemExit):
        _install(box, tmp_path, [])
    (tmp_path / "lib").unlink()
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib").chmod(0o777)
    with pytest.raises(SystemExit):
        _install(box, tmp_path, [])


@pytest.mark.parametrize("pool,tool,words", [
    ("0", "", "skipped"), ("2", "import sys; sys.exit('nft is missing')", "nft is missing"),
    ("2", None, "NOT fully set up")])
def test_the_installer_goes_on_and_warns(tmp_path, pool, tool, words):
    sh = (ROOT / "neo/install/install.sh").read_text()
    fn = re.search(r"^step_turn_firewall\(\) \{.*?^\}$", sh, re.M | re.S)[0]
    (tmp_path / "tools").mkdir()
    if tool is not None:
        (tmp_path / "tools/turn_firewall.py").write_text(tool)
    r = subprocess.run(["bash", "-c", f'set -euo pipefail\nlog() {{ echo "$*"; }}\n'
                        f'signed_release() {{ echo {tmp_path}; }}\n{fn}\nstep_turn_firewall\necho WENT ON'],
                       capture_output=True, text=True, timeout=30, env={
        "PATH": os.environ["PATH"], "TURN_POOL": pool, "TURN_GROUP": "g", "SVC": "svc",
        "NEO_ETC": str(tmp_path)})
    assert r.returncode == 0 and "WENT ON" in r.stdout and "WARNING" in r.stdout and words in r.stdout
    assert re.search(r"^step_turn_pool\n(.*\n)*step_turn_firewall$", sh, re.M) and " nftables " in sh
