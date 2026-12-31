"""neo/install/access.sh + the installer's one-question email step, in real bash
with every system tool stubbed (ufw, nginx, systemctl, certbot, ip, apt-get).
Nothing here touches a real firewall, nginx or certificate: the stubs log their
argv and the paths are pointed into tmp.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
INST = ROOT / "neo" / "install"
ACCESS = INST / "access.sh"

pytestmark = pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")

HOST = "203-0-114-7.sslip.io"


class Harness:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.log = tmp / "calls.log"
        self.live = tmp / "le-live"
        self.site = tmp / "sites-available-neo-public"
        self.link = tmp / "sites-enabled-neo-public"
        self.acme = tmp / "acme"
        self.ufw_status = tmp / "ufw.status"
        self.ufw_status.write_text("Status: active\n\nTo Action From\n22/tcp ALLOW Anywhere\n")
        for tool in ("nginx", "systemctl", "apt-get", "install"):
            self._stub(tool, "exit 0")
        self._stub("ufw", f'[ "$1" = status ] && cat "{self.ufw_status}"; exit 0')
        self.certbot_rc = 0
        self.ip_out = ""

    def _stub(self, name: str, body: str):
        p = self.bin / name
        p.write_text(f'#!/bin/bash\nprintf "%s " {name} "$@" >> "{self.log}"\n'
                     f'printf "\\n" >> "{self.log}"\n{body}\n')
        p.chmod(0o755)

    def run(self, script: str) -> subprocess.CompletedProcess:
        # certbot: on success it leaves a cert where nginx-neo-public expects it
        self._stub("certbot", f'[ {self.certbot_rc} = 0 ] && mkdir -p "{self.live}/{HOST}" '
                              f'&& echo cert > "{self.live}/{HOST}/fullchain.pem"; exit {self.certbot_rc}')
        self._stub("ip", f"cat <<'EOF'\n{self.ip_out}\nEOF")
        env = {"PATH": f"{self.bin}:/usr/bin:/bin", "NEO_ACME_ROOT": str(self.acme),
               "NEO_PUBLIC_SITE": str(self.site), "NEO_PUBLIC_LINK": str(self.link),
               "NEO_LE_LIVE": str(self.live), "HOME": str(self.tmp)}
        return subprocess.run(["bash", "-c", f'set -u; . "{ACCESS}"; {script}'], env=env,
                              capture_output=True, text=True, timeout=30)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture()
def h(tmp_path):
    return Harness(tmp_path)


# --- detection ---------------------------------------------------------------

@pytest.mark.parametrize("ip,public", [
    ("203.0.114.7", True), ("147.1.2.3", True), ("8.8.8.8", True), ("100.63.255.1", True),
    ("10.1.2.3", False), ("172.16.0.1", False), ("172.31.9.9", False), ("192.168.1.10", False),
    ("100.64.0.1", False), ("100.127.0.1", False), ("127.0.0.1", False), ("169.254.1.1", False),
    ("0.0.0.0", False), ("192.0.2.1", False), ("198.51.100.1", False), ("203.0.113.9", False),
    ("198.18.0.1", False), ("224.0.0.1", False), ("255.255.255.255", False),
    ("256.1.1.1", False), ("1.2.3", False), ("1.2.3.4.5", False), ("a.b.c.d", False), ("", False),
])
def test_is_public_ipv4(h, ip, public):
    r = h.run(f'neo_is_public_ipv4 "{ip}"')
    assert (r.returncode == 0) is public, (ip, r.stderr)


def test_public_ipv4_skips_private_and_nat_addresses(h):
    h.ip_out = ("2: eth0    inet 10.0.0.5/24 brd 10.0.0.255 scope global eth0\n"
                "3: eth1    inet 100.80.1.2/10 scope global eth1\n"
                "4: eth2    inet 203.0.114.7/20 scope global eth2")
    r = h.run("neo_public_ipv4")
    assert r.returncode == 0 and r.stdout.strip() == "203.0.114.7"


def test_behind_nat_has_no_public_ipv4(h):
    h.ip_out = "2: eth0    inet 192.168.1.50/24 scope global eth0"
    r = h.run("neo_public_ipv4")
    assert r.returncode == 1 and r.stdout.strip() == ""


def test_sslip_name(h):
    assert h.run("neo_sslip_host 203.0.114.7").stdout.strip() == HOST


@pytest.mark.parametrize("host,ok", [
    (HOST, True), ("neo.example.org", True), ("a.io", True),
    ("203.0.114.7", False), ("localhost", False), ("Neo.Example.org", False),
    ("neo.example.org;", False), ("neo.example.org/x", False), ("-neo.example.org", False),
    ("neo.example.org server_name evil", False), ("neo..example.org", False), ("", False),
    ("neo.example.org\nlisten 8443", False), ("x" * 64 + ".example.org", False),
])
def test_valid_host(h, host, ok):
    r = h.run(f"neo_valid_host {json.dumps(host)}")
    assert (r.returncode == 0) is ok, host


# --- the direct path ------------------------------------------------------------

def test_direct_success_opens_ports_gets_cert_and_serves_only_that_name(h):
    r = h.run(f'neo_access_direct {HOST} "{INST}" && echo "HOST=$NEO_ACCESS_HOST"')
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"HOST={HOST}" in r.stdout
    calls = h.calls()
    assert "ufw allow 80/tcp " in calls and "ufw allow 443/tcp " in calls
    cert = [c for c in calls if c.startswith("certbot ")]
    assert len(cert) == 1
    assert f"--webroot -w {h.acme} -d {HOST} --non-interactive" in cert[0]
    assert "--agree-tos" in cert[0] and "--deploy-hook systemctl reload nginx" in cert[0]
    # restart, never reload, when the public :80 appears next to 127.0.0.1:80
    assert "systemctl restart nginx " in calls
    assert not any(c.startswith("systemctl reload") for c in calls)
    site = h.site.read_text()
    assert f"server_name {HOST};" in site and "{{HOST}}" not in site
    assert "listen 443 ssl http2;" in site and "ssl_reject_handshake on;" in site
    assert "Strict-Transport-Security" in site
    assert os.path.islink(h.link) and os.readlink(h.link) == str(h.site)
    assert not any("ufw delete" in c for c in calls)


def test_certificate_failure_falls_back_and_closes_what_it_opened(h):
    h.certbot_rc = 1
    r = h.run(f'neo_access_direct {HOST} "{INST}"; echo "rc=$? HOST=[$NEO_ACCESS_HOST]"')
    assert "rc=1 HOST=[]" in r.stdout
    assert "staying private" in r.stdout
    calls = h.calls()
    assert "ufw delete allow 80/tcp " in calls and "ufw delete allow 443/tcp " in calls
    assert not h.site.exists() and not os.path.lexists(h.link)
    assert calls[-1] == "systemctl restart nginx "   # back to loopback only


def test_failure_never_closes_ports_the_box_already_had_open(h):
    h.ufw_status.write_text("Status: active\n\n80/tcp ALLOW Anywhere\n443 ALLOW Anywhere\n")
    h.certbot_rc = 1
    r = h.run(f'neo_access_direct {HOST} "{INST}"; echo "rc=$?"')
    assert "rc=1" in r.stdout
    calls = h.calls()
    assert not any(c.startswith("ufw allow") for c in calls)
    assert not any("ufw delete" in c for c in calls)


def test_bad_host_touches_nothing(h):
    r = h.run(f'neo_access_direct 203.0.114.7 "{INST}"; echo "rc=$?"')
    assert "rc=1" in r.stdout
    assert h.calls() == []


def test_nginx_refusal_falls_back(h):
    h._stub("nginx", '[ "$1" = -t ] && exit 1; exit 0')
    r = h.run(f'neo_access_direct {HOST} "{INST}"; echo "rc=$?"')
    assert "rc=1" in r.stdout
    assert not any(c.startswith("certbot") for c in h.calls())
    assert "ufw delete allow 80/tcp " in h.calls()
    assert not h.site.exists()


def test_existing_certificate_is_reused(h):
    (h.live / HOST).mkdir(parents=True)
    (h.live / HOST / "fullchain.pem").write_text("cert")
    r = h.run(f'neo_access_direct {HOST} "{INST}"; echo "rc=$?"')
    assert "rc=0" in r.stdout
    assert not any(c.startswith("certbot") for c in h.calls())
    assert "listen 443 ssl http2;" in h.site.read_text()


# --- templates -----------------------------------------------------------------

def test_acme_template_serves_only_the_challenge():
    t = (INST / "nginx-neo-acme.conf.tmpl").read_text()
    assert "listen 443" not in t and "proxy_pass" not in t
    assert "location ^~ /.well-known/acme-challenge/" in t
    assert t.count("return 444;") == 2


def test_public_template_rejects_raw_ip_and_other_names():
    t = (INST / "nginx-neo-public.conf.tmpl").read_text()
    body = "\n".join(ln for ln in t.splitlines() if not ln.lstrip().startswith("#"))
    servers = re.split(r"\nserver \{", "\n" + body)[1:]
    assert len(servers) == 4
    defaults = [s for s in servers if "server_name _;" in s]
    assert len(defaults) == 2
    assert any("listen 80 default_server;" in s and "return 444;" in s for s in defaults)
    assert any("listen 443 ssl default_server;" in s and "ssl_reject_handshake on;" in s for s in defaults)
    named = [s for s in servers if "server_name {{HOST}};" in s]
    assert len(named) == 2
    # the app is reachable ONLY over TLS for that one name
    assert [s for s in servers if "proxy_pass" in s] == [s for s in named if "listen 443 ssl http2;" in s]
    assert "return 301 https://{{HOST}}$request_uri;" in body
    assert "8443" not in "".join(s for s in servers if "listen 80" in s)


# --- installer: one question, link only by email ---------------------------------

def _email_step_lib(tmp: Path) -> Path:
    sh = (INST / "install.sh").read_text()
    start = sh.index("# ---------------------------------------------------------------- 0 email")
    end = sh.index("# Tailscale: brings the box")
    lib = tmp / "email_step.sh"
    rx = re.search(r"^EMAIL_RE=.*$", sh, re.M).group(0)
    lib.write_text("log() { printf 'LOG %s\\n' \"$*\"; }\n"
                   "die() { printf 'DIE %s\\n' \"$*\"; exit 1; }\n"
                   "as_svc() { \"$@\"; }\n"
                   "has_tty() { return 1; }\n" + rx + "\n" + sh[start:end]
                   + "\nhas_tty() { return 1; }\n")
    return lib


def _email_step(tmp: Path, *, admin="", email="", yes=0, prefill=None):
    data = tmp / "data"
    data.mkdir(exist_ok=True)
    if prefill is not None:
        (data / "setup-prefill.json").write_text(json.dumps(prefill))
    lib = _email_step_lib(tmp)
    script = (f'NEO_DATA="{data}" ADMIN="{admin}" ADMIN_EMAIL="{email}" ASSUME_YES={yes}; '
              f'. "{lib}"; step_email; echo "EMAIL=[$ADMIN_EMAIL]"')
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                          env={"PATH": "/usr/bin:/bin"})


def test_email_step_without_terminal_or_flag_refuses(tmp_path):
    r = _email_step(tmp_path)
    assert r.returncode == 1 and "DIE no email address: pass --admin-email" in r.stdout


def test_email_step_takes_the_flag(tmp_path):
    r = _email_step(tmp_path, email="admin@example.org")
    assert r.returncode == 0 and "EMAIL=[admin@example.org]" in r.stdout


def test_email_step_rerun_reuses_the_pinned_address(tmp_path):
    r = _email_step(tmp_path, prefill={"admin_email": "Admin@Example.org"})
    assert r.returncode == 0 and "EMAIL=[admin@example.org]" in r.stdout


def test_email_step_refuses_a_different_address_than_the_pinned_one(tmp_path):
    r = _email_step(tmp_path, email="other@example.org", prefill={"admin_email": "admin@example.org"})
    assert r.returncode == 1 and "pinned to a different admin email" in r.stdout


def test_email_step_skipped_on_the_legacy_admin_path(tmp_path):
    r = _email_step(tmp_path, admin="dev@example.org")
    assert r.returncode == 0 and "EMAIL=[]" in r.stdout


def test_installer_never_prints_the_emailed_link():
    sh = (INST / "install.sh").read_text()
    # the installer no longer mints a token or builds a link itself
    assert "setup?token=" not in sh and "openssl rand -hex 24" not in sh
    assert '/usr/local/bin/neo-setup send --kind "$kind" --base "$BASE"' in sh
    assert "--print" not in sh
    # the only link echo is the legacy --admin dev-login path
    first_admin = sh[sh.index("step_first_admin() {"):sh.index("write_prefill() {")]
    legacy = first_admin[first_admin.index('if [ -n "$ADMIN" ]; then'):]
    legacy = legacy[:legacy.index("\n  fi\n")]
    assert first_admin.count("SETUP_LINK=") == 1 and "SETUP_LINK=" in legacy
    assert "neo-setup send" not in legacy


def test_installer_order_access_before_env_mail_after_health():
    sh = (INST / "install.sh").read_text()
    tail = sh[sh.rindex("\nstep_preflight\n"):]
    order = [ln for ln in tail.split() if ln.startswith("step_")]
    assert order.index("step_trust") < order.index("step_access") < order.index("step_env")
    assert order.index("step_install") < order.index("step_first_admin")
    # no onboarding questionnaire left in the terminal
    for gone in ("Administrator's name", "one person or an organization", "Time zone",
                 "Choose 1, 2 or 3", "Install with these answers"):
        assert gone not in sh


def test_resend_units_watch_the_file_the_web_app_writes():
    import sys
    sys.path.insert(0, str(ROOT))
    from neo.core import setup_link

    path_unit = (INST / "units" / "neo-setup-mail.path").read_text()
    want = setup_link.request_path(Path("@NEO_DATA@/setup-token.sha256"))
    assert f"PathExists={want}" in path_unit
    svc = (INST / "units" / "neo-setup-mail.service").read_text()
    assert "ExecStart=/usr/local/bin/neo-setup resend --from-request" in svc
    wrapper = (INST / "neo-setup").read_text()
    assert "from neo.core.setup_link import main" in wrapper
    assert os.access(INST / "neo-setup", os.X_OK)


def test_render_refuses_a_host_that_could_inject_nginx_syntax(h):
    bad = 'x.io;} server { listen 9000'
    r = h.run(f'neo_render_site "{INST}/nginx-neo-public.conf.tmpl" {json.dumps(bad)}; echo "rc=$?"')
    assert "rc=1" in r.stdout and "listen 9000" not in r.stdout.replace("rc=1", "")
    ok = h.run(f'neo_render_site "{INST}/nginx-neo-public.conf.tmpl" {HOST}')
    assert ok.returncode == 0 and f"server_name {HOST};" in ok.stdout


def test_the_default_webroot_is_in_roots_folder_not_the_service_users(h):
    r = h.run(f'unset NEO_ACME_ROOT; NEO_PREFIX=/p; NEO_DATA=/d; . "{ACCESS}"; echo "[$NEO_ACME_ROOT]"')
    assert r.stdout.strip() == "[/p/acme]", r.stderr


def test_an_older_certificate_renews_in_the_new_webroot(h):
    renewal = h.tmp / "renewal" / f"{HOST}.conf"
    renewal.parent.mkdir()
    old = f"{h.tmp}/data"
    renewal.write_text(f"webroot_path = {old}/acme,\n[[webroot_map]]\n{HOST} = {old}/acme\n"
                       f"other.example = {old}/acme2\n")
    r = h.run(f'NEO_DATA="{old}"; neo_access_direct {HOST} "{INST}"')
    assert r.returncode == 0, r.stdout + r.stderr
    assert renewal.read_text() == (f"webroot_path = {h.acme},\n[[webroot_map]]\n{HOST} = {h.acme}\n"
                                   f"other.example = {old}/acme2\n")


@pytest.mark.parametrize("was", ["/srv/data//acme", "/an/older/choice"])
def test_the_certificate_renews_where_the_site_answers_whatever_folder_it_had(h, was):
    renewal = h.tmp / "renewal" / f"{HOST}.conf"
    renewal.parent.mkdir()
    dotless = HOST.replace(".", "x")
    renewal.write_text(f"account = 1\nwebroot_path = {was},\n[[webroot_map]]\n{HOST} = {was}\n{dotless} = {was}\n")
    for _ in range(2):
        r = h.run(f'unset NEO_DATA; neo_access_direct {HOST} "{INST}"')
        assert r.returncode == 0, r.stdout + r.stderr
        assert renewal.read_text() == (f"account = 1\nwebroot_path = {h.acme},\n[[webroot_map]]\n"
                                       f"{HOST} = {h.acme}\n{dotless} = {was}\n")
