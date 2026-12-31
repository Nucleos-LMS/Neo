"""Neo Cloud provisioner, against fakes only: no network, no cloud, no spend.

The two properties that matter most are pinned here AND were mutation-tested
(break the code, watch a test go red): --apply needs both keys, and teardown
exports (and verifies the export) before it deletes anything.
"""
from __future__ import annotations

import io
import json
import subprocess
import tarfile
from pathlib import Path

import pytest

from neo.cloud import provision as P

TOKEN = "dop_v1_" + "f" * 56          # fake, shaped like a real one
PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8g op@laptop"
DROPLET_IP = "198.51.100.10"
APPLY_ENV = {P.ENV_APPLY_OK: "1", P.ENV_TOKEN: TOKEN}


# ---------------------------------------------------------------- fakes
class Journal(list):
    """One ordered list of every side effect, shared by all fakes."""


class FakeDO:
    def __init__(self, journal: Journal, ip: str = "198.51.100.10"):
        self.j, self.ip = journal, ip
        self.keys: dict = {}
        self.firewalls: dict = {}
        self.drops: dict = {}
        self._n = 100

    def ssh_key(self, fp):
        return self.keys.get(fp)

    def create_ssh_key(self, name, pub):
        fp = P.ssh_fingerprint(pub)
        self.keys[fp] = {"id": 1, "fingerprint": fp}
        self.j.append(("do.create_ssh_key", fp))
        return self.keys[fp]

    def firewall(self, name):
        return self.firewalls.get(name)

    def create_firewall(self, body):
        self._n += 1
        fw = dict(body, id=f"fw-{self._n}")
        self.firewalls[body["name"]] = fw
        self.j.append(("do.create_firewall", body["name"]))
        return fw

    def update_firewall(self, fw_id, body):
        fw = dict(body, id=fw_id)
        self.firewalls[body["name"]] = fw
        self.j.append(("do.update_firewall", body["name"]))
        return fw

    def delete_firewall(self, fw_id):
        self.firewalls = {k: v for k, v in self.firewalls.items() if v["id"] != fw_id}
        self.j.append(("do.delete_firewall", fw_id))

    def droplets_by_tag(self, tag):
        return [d for d in self.drops.values() if tag in d["tags"]]

    def create_droplet(self, body):
        self._n += 1
        d = {"id": self._n, "status": "new", "tags": body["tags"], "body": body,
             "networks": {"v4": []}, "size_slug": body["size"], "region": {"slug": body["region"]}}
        self.drops[self._n] = d
        self.j.append(("do.create_droplet", body["name"]))
        return d

    def droplet(self, did):
        d = self.drops[did]
        d["status"] = "active"
        d["networks"] = {"v4": [{"type": "private", "ip_address": "10.0.0.2"},
                                {"type": "public", "ip_address": self.ip}]}
        return d

    def delete_droplet(self, did):
        self.drops.pop(did, None)
        self.j.append(("do.delete_droplet", did))


class FakeDNS:
    name = "fake"

    def __init__(self, journal):
        self.j, self.records = journal, {}

    def get_a(self, fqdn):
        return list(self.records.get(fqdn, []))

    def set_a(self, fqdn, ip, ttl=300):
        self.records[fqdn] = [ip]
        self.j.append(("dns.set_a", fqdn, ip))

    def delete_a(self, fqdn):
        if self.records.pop(fqdn, None):
            self.j.append(("dns.delete_a", fqdn))


def export_tar(with_state=True) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        files = {"./workspaces/thread-1/NOTES.md": b"hi"}
        if with_state:
            files["./state.db"] = b"SQLite format 3\x00"
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class FakeSsh:
    def __init__(self, journal, export_bytes=None, export_rc=0, install_rc=0):
        self.j = journal
        self.export_bytes = export_tar() if export_bytes is None else export_bytes
        self.export_rc, self.install_rc = export_rc, install_rc
        self.calls = []

    def run(self, ip, script, *, stdin=None, stdout=None, capture=True, timeout=3600):
        self.calls.append({"ip": ip, "script": script, "stdin": stdin})
        if script == "true":
            return subprocess.CompletedProcess([], 0, b"", b"")
        if script is P.EXPORT_SCRIPT:
            self.j.append(("ssh.export", ip))
            if stdout is not None:
                stdout.write(self.export_bytes)
            return subprocess.CompletedProcess([], self.export_rc, None, b"boom" if self.export_rc else b"")
        if "neo-bootstrap.sh" in script:
            self.j.append(("ssh.install", ip))
            return subprocess.CompletedProcess([], self.install_rc, b"", b"")
        self.j.append(("ssh.other", script))
        return subprocess.CompletedProcess([], 0, b"", b"")

    def forget(self, ip):
        pass


class Health:
    """healthz answers from a script: each call pops the next answer."""

    def __init__(self, answers):
        self.answers, self.calls = list(answers), 0

    def __call__(self, method, url, headers, body):
        self.calls += 1
        ok = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return (200, b'{"ok": true}') if ok else (502, b"bad gateway")


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


@pytest.fixture
def world(tmp_path):
    j = Journal()
    pub = tmp_path / "id.pub"
    pub.write_text(PUB + "\n")
    clock = Clock()
    do, dns, ssh = FakeDO(j), FakeDNS(j), FakeSsh(j)
    health = Health([False, True])  # not live yet; healthy after install
    lines = []

    def make(env=APPLY_ENV, **kw):
        prov = P.Provisioner(do=kw.get("do", do), dns=kw.get("dns", dns), ssh=kw.get("ssh", ssh),
                             ledger=P.Ledger(tmp_path / "ledger" / "ledger.json"), env=dict(env),
                             http=kw.get("http", health), resolve=kw.get("resolve", lambda h: [do.ip]),
                             sleep=clock.sleep, clock=clock, out=lines.append)
        return prov

    spec = P.OrgSpec(org="acme", base_domain="neo.example.org", admin_email="Admin@Acme.example",
                     feed_host="feed.example.org", operator_ip="203.0.113.7", ssh_pubkey=str(pub))
    return {"j": j, "do": do, "dns": dns, "ssh": ssh, "health": health, "make": make, "spec": spec,
            "tmp": tmp_path, "lines": lines, "clock": clock, "pub": pub}


# ---------------------------------------------------------------- the gate
@pytest.mark.parametrize("val", [None, "", "0", "true", "yes", "1 ", "TRUE"])
def test_apply_gate_needs_exactly_1(val):
    env = {} if val is None else {P.ENV_APPLY_OK: val}
    with pytest.raises(P.ApplyRefused):
        P.check_apply_gate(env)
    P.check_apply_gate({P.ENV_APPLY_OK: "1"})


def test_create_without_second_key_touches_nothing(world):
    prov = world["make"](env={P.ENV_TOKEN: TOKEN})
    with pytest.raises(P.ApplyRefused):
        prov.create(world["spec"])
    assert world["j"] == [] and world["ssh"].calls == []
    assert not (world["tmp"] / "ledger" / "ledger.json").exists()


def test_teardown_without_second_key_touches_nothing(world):
    world["make"]().create(world["spec"])
    world["j"].clear()
    with pytest.raises(P.ApplyRefused):
        world["make"](env={P.ENV_TOKEN: TOKEN}).teardown(world["spec"], world["tmp"] / "exp")
    assert world["j"] == []


def _cli(world, argv, env):
    built = []

    def factory(a, e):
        built.append(a)
        return world["make"](env=e)
    out = []
    rc = P.main(argv, env=env, factory=factory, out=out.append)
    return rc, out, built


CREATE = ["create", "--org", "acme", "--domain", "neo.example.org", "--admin-email", "a@acme.example",
          "--feed-host", "feed.example.org", "--operator-ip", "203.0.113.7"]


def test_cli_defaults_to_dry_run_and_builds_no_client(world):
    rc, out, built = _cli(world, CREATE + ["--ssh-pubkey", str(world["pub"])], APPLY_ENV)
    assert rc == 0 and built == [] and world["j"] == []
    assert out[0].startswith("DRY RUN")
    assert any("backups on" in ln and "$28.80/mo" in ln for ln in out)


def test_cli_apply_without_env_refuses_before_any_client(world):
    rc, out, built = _cli(world, CREATE + ["--ssh-pubkey", str(world["pub"]), "--apply"],
                          {P.ENV_TOKEN: TOKEN})
    assert rc == 2 and built == [] and world["j"] == []
    assert out[-1].startswith("REFUSED") and P.ENV_APPLY_OK in out[-1]


def test_cli_teardown_apply_without_env_refuses(world):
    rc, out, built = _cli(world, ["teardown", "--org", "acme", "--domain", "neo.example.org",
                                  "--export-dir", str(world["tmp"] / "e"), "--apply"], {})
    assert rc == 2 and built == []


def test_cli_apply_with_both_keys_runs(world):
    rc, out, built = _cli(world, CREATE + ["--ssh-pubkey", str(world["pub"]), "--apply"], APPLY_ENV)
    assert rc == 0 and len(built) == 1
    assert json.loads(out[-1]) == {"org": "acme", "state": "live"}


def test_dry_run_and_apply_are_exclusive():
    with pytest.raises(SystemExit):
        P.build_parser().parse_args(CREATE + ["--dry-run", "--apply"])


# ---------------------------------------------------------------- validation
@pytest.mark.parametrize("org", ["www", "API", "-x", "a_b", "a.b", "x" * 64, ""])
def test_bad_or_reserved_org_refused(org):
    with pytest.raises(P.ProvisionError):
        P.OrgSpec(org=org, base_domain="neo.example.org").validate_identity()


@pytest.mark.parametrize("field,val", [("operator_ip", "10.0.0.1"), ("operator_ip", "192.168.1.9"), ("operator_ip", "100.64.0.1"), ("operator_ip", "nope"),
                                       ("region", "fra1"), ("size", "s-1vcpu-1gb"),
                                       ("admin_email", "x"), ("feed_host", ""),
                                       ("ssh_pubkey", "/nonexistent.pub")])
def test_create_validation(world, field, val):
    spec = world["spec"]
    setattr(spec, field, val)
    with pytest.raises(P.ProvisionError):
        spec.validate_create()


def test_base_domain_is_a_parameter(world):
    spec = world["spec"]
    spec.base_domain = "Cloud.Other-Operator.NET."
    spec.validate_create()
    assert spec.host == "acme.cloud.other-operator.net"


# ---------------------------------------------------------------- create
def test_create_happy_path_order_and_ledger(world):
    rec = world["make"]().create(world["spec"])
    kinds = [e[0] for e in world["j"]]
    assert kinds == ["do.create_ssh_key", "do.create_firewall", "do.create_droplet",
                     "dns.set_a", "ssh.install"]
    assert rec["state"] == "live" and rec["ip"] == "198.51.100.10"
    body = world["do"].drops[rec["droplet_id"]]["body"]
    assert body["backups"] is True and body["image"] == "ubuntu-24-04-x64"
    assert "neo-org-acme" in body["tags"]
    fw = world["do"].firewalls["neo-org-acme"]
    ssh_rule = [r for r in fw["inbound_rules"] if r["ports"] == "22"][0]
    assert ssh_rule["sources"]["addresses"] == ["203.0.113.7/32"]
    assert {r["ports"] for r in fw["inbound_rules"]} == {"22", "80", "443"}
    assert world["dns"].records == {"acme.neo.example.org": ["198.51.100.10"]}
    inst = [c for c in world["ssh"].calls if "neo-bootstrap.sh" in c["script"]][0]["script"]
    assert "--domain acme.neo.example.org" in inst and "--env prod" in inst
    assert "--admin-email admin@acme.example" in inst


def test_create_is_idempotent(world):
    world["make"]().create(world["spec"])
    world["j"].clear()
    world["health"].answers = [True]
    rec = world["make"]().create(world["spec"])
    assert world["j"] == [] and rec["state"] == "live"
    assert len(world["do"].drops) == 1


def test_rerun_after_partial_create_reuses_droplet(world):
    world["dns"].set_a = lambda *a, **k: (_ for _ in ()).throw(P.ProvisionError("dns down"))
    with pytest.raises(P.ProvisionError):
        world["make"]().create(world["spec"])
    assert len(world["do"].drops) == 1
    del world["dns"].set_a
    world["make"]().create(world["spec"])
    assert len(world["do"].drops) == 1
    assert [e[0] for e in world["j"]].count("do.create_droplet") == 1


def test_firewall_drift_is_corrected(world):
    world["make"]().create(world["spec"])
    world["spec"].operator_ip = "203.0.113.99"
    world["health"].answers = [True]
    world["make"]().create(world["spec"])
    assert ("do.update_firewall", "neo-org-acme") in world["j"]


def test_two_droplets_with_the_tag_refuses(world):
    world["do"].drops = {1: {"id": 1, "tags": ["neo-org-acme"]}, 2: {"id": 2, "tags": ["neo-org-acme"]}}
    with pytest.raises(P.ProvisionError, match="2 droplets"):
        world["make"]().create(world["spec"])


def test_unhealthy_reruns_installer_once_then_live(world):
    world["health"].answers = [False, False, True]
    rec = world["make"]().create(world["spec"])
    assert [e[0] for e in world["j"]].count("ssh.install") == 2
    assert rec["state"] == "live"


def test_still_unhealthy_after_one_rerun_fails_and_records(world):
    world["health"].answers = [False]
    with pytest.raises(P.ProvisionError, match="not healthy after one re-run"):
        world["make"]().create(world["spec"])
    assert [e[0] for e in world["j"]].count("ssh.install") == 2
    led = P.Ledger(world["tmp"] / "ledger" / "ledger.json").get("acme")
    assert led["state"] == "unhealthy"


def test_waits_for_dns_then_times_out(world):
    with pytest.raises(P.ProvisionError, match="resolve"):
        world["make"](resolve=lambda h: []).create(world["spec"])
    assert ("ssh.install", "198.51.100.10") not in world["j"]


def test_invite_goes_over_stdin_never_argv_and_only_once(world):
    inv = world["tmp"] / "invite.txt"
    inv.write_text("neo-inv-SECRETCODE\n")
    world["spec"].invite_file = str(inv)
    world["health"].answers = [False, False, True]
    world["make"]().create(world["spec"])
    calls = world["ssh"].calls
    assert all("SECRETCODE" not in c["script"] for c in calls)
    sent = [c for c in calls if c["stdin"] and b"SECRETCODE" in c["stdin"]]
    assert len(sent) == 1
    installs = [c["script"] for c in calls if "neo-bootstrap.sh" in c["script"]]
    assert "--invite-file" in installs[0] and "--invite-file" not in installs[1]
    assert "shred -u" in installs[0]


# ---------------------------------------------------------------- teardown
def _created(world):
    world["make"]().create(world["spec"])
    world["j"].clear()


def test_teardown_exports_before_any_delete(world):
    _created(world)
    rec = world["make"]().teardown(world["spec"], world["tmp"] / "exp")
    kinds = [e[0] for e in world["j"]]
    assert kinds[0] == "ssh.export"
    assert kinds.index("ssh.export") < kinds.index("do.delete_droplet")
    assert set(kinds) >= {"do.delete_droplet", "do.delete_firewall", "dns.delete_a"}
    exp = Path(rec["export_path"])
    assert exp.exists() and oct(exp.stat().st_mode & 0o777) == "0o600"
    assert "state.db" in P.verify_export(exp)
    assert rec["state"] == "torn_down"
    assert world["do"].drops == {} and world["dns"].records == {}


@pytest.mark.parametrize("ssh_kw", [{"export_rc": 3}, {"export_bytes": b""},
                                    {"export_bytes": b"not a tarball"},
                                    {"export_bytes": export_tar(with_state=False)}])
def test_failed_or_bad_export_deletes_nothing(world, ssh_kw):
    _created(world)
    ssh = FakeSsh(world["j"], **ssh_kw)
    with pytest.raises(P.ProvisionError):
        world["make"](ssh=ssh).teardown(world["spec"], world["tmp"] / "exp")
    kinds = [e[0] for e in world["j"]]
    assert not any(k.startswith("do.delete") or k == "dns.delete_a" for k in kinds)
    assert len(world["do"].drops) == 1


def test_discard_data_needs_its_own_key(world):
    _created(world)
    with pytest.raises(P.ApplyRefused):
        world["make"]().teardown(world["spec"], world["tmp"] / "exp", discard_data=True)
    assert world["j"] == []
    env = dict(APPLY_ENV, **{P.ENV_DISCARD_OK: "1"})
    world["make"](env=env).teardown(world["spec"], world["tmp"] / "exp", discard_data=True)
    assert "ssh.export" not in [e[0] for e in world["j"]]


def test_teardown_is_idempotent(world):
    _created(world)
    world["make"]().teardown(world["spec"], world["tmp"] / "exp")
    world["j"].clear()
    rec = world["make"]().teardown(world["spec"], world["tmp"] / "exp")
    assert world["j"] == [] and rec["state"] == "torn_down"


# ---------------------------------------------------------------- status
def test_status_is_read_only_and_needs_no_apply(world):
    _created(world)
    world["health"].answers = [True]
    st = world["make"](env={P.ENV_TOKEN: TOKEN}).status(world["spec"])
    assert world["j"] == []
    assert st["healthy"] and st["dns_a"] == ["198.51.100.10"] and st["ledger_state"] == "live"
    assert st["droplets"][0]["ip"] == "198.51.100.10"


# ---------------------------------------------------------------- the token
def test_do_client_sends_token_and_never_leaks_it_in_errors():
    seen = []

    def t(method, url, headers, body):
        seen.append((method, url, headers))
        return 401, json.dumps({"message": f"bad token {TOKEN}"}).encode()
    do = P.DigitalOcean(TOKEN, transport=t)
    with pytest.raises(P.ProvisionError) as e:
        do.droplets_by_tag("neo-org-acme")
    assert TOKEN not in str(e.value) and "<redacted>" in str(e.value)
    assert TOKEN not in repr(do)
    assert seen[0][2]["Authorization"] == f"Bearer {TOKEN}"
    assert seen[0][1] == "https://api.digitalocean.com/v2/droplets?tag_name=neo-org-acme&per_page=200"


def test_do_client_missing_token():
    with pytest.raises(P.ProvisionError, match=P.ENV_TOKEN):
        P.DigitalOcean("")


def test_do_ssh_key_404_is_none():
    do = P.DigitalOcean(TOKEN, transport=lambda *a: (404, b'{"id":"not_found"}'))
    assert do.ssh_key("aa:bb") is None


def test_token_never_reaches_ledger_or_output(world, tmp_path):
    rc, out, _ = _cli(world, CREATE + ["--ssh-pubkey", str(world["pub"]), "--apply"], APPLY_ENV)
    assert rc == 0
    ledger = (world["tmp"] / "ledger" / "ledger.json").read_text()
    assert TOKEN not in ledger and TOKEN not in "\n".join(out + world["lines"])
    assert oct((world["tmp"] / "ledger" / "ledger.json").stat().st_mode & 0o777) == "0o600"


# ---------------------------------------------------------------- pieces
def test_ledger_inside_repo_refused():
    with pytest.raises(P.ProvisionError, match="inside the repo"):
        P.Ledger(P.REPO_ROOT / "ledger.json")


def test_fingerprint_is_md5_of_blob():
    fp = P.ssh_fingerprint(PUB)
    assert len(fp.split(":")) == 16
    with pytest.raises(P.ProvisionError):
        P.ssh_fingerprint("garbage")


def test_gcloud_dns_commands():
    cmds = []
    state = {"rows": "[]"}

    def run(cmd, **kw):
        cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, state["rows"], "")
    dns = P.GoogleCloudDns("proj-1", "zone-a", run=run)
    dns.set_a("acme.neo.example.org", "198.51.100.10")
    assert cmds[-1][:4] == ["gcloud", "dns", "record-sets", "create"]
    assert "acme.neo.example.org." in cmds[-1] and "--rrdatas=198.51.100.10" in cmds[-1]
    assert "--project=proj-1" in cmds[-1] and "--zone=zone-a" in cmds[-1]
    state["rows"] = json.dumps([{"rrdatas": ["198.51.100.10"]}])
    assert dns.get_a("acme.neo.example.org") == ["198.51.100.10"]
    dns.set_a("acme.neo.example.org", "198.51.100.11")
    assert cmds[-1][3] == "update"
    dns.delete_a("acme.neo.example.org")
    assert cmds[-1][3] == "delete"
    with pytest.raises(P.ProvisionError):
        P.GoogleCloudDns("", "zone-a")


def test_ssh_puts_script_in_argv_and_data_on_stdin(tmp_path):
    got = {}

    def run(cmd, **kw):
        got["cmd"], got["kw"] = cmd, kw
        return subprocess.CompletedProcess(cmd, 0, b"", b"")
    s = P.Ssh(tmp_path / "kh", identity="/k", run=run)
    s.run(DROPLET_IP, "umask 077; cat > /x", stdin=b"SECRET")
    assert got["cmd"][0] == "ssh" and "root@" + DROPLET_IP in got["cmd"]
    assert "StrictHostKeyChecking=accept-new" in got["cmd"] and "BatchMode=yes" in got["cmd"]
    assert all("SECRET" not in c for c in got["cmd"]) and got["kw"]["input"] == b"SECRET"


def test_install_script_quotes_org_name(world):
    spec = world["spec"]
    spec.validate_create()
    spec.org_name = "Acme; rm -rf / #"
    s = P.install_script(spec, with_invite=False)
    assert "'Acme; rm -rf / #'" in s
    assert "https://feed.example.org/install.sh" in s


def test_healthz_parsing():
    assert P.healthz(lambda *a: (200, b'{"ok": true}'), "h") == (True, "ok")
    assert P.healthz(lambda *a: (503, b""), "h")[0] is False
    assert P.healthz(lambda *a: (200, b"<html>"), "h") == (False, "not JSON")
    assert P.healthz(lambda *a: (200, b'{"ok": false}'), "h")[0] is False
