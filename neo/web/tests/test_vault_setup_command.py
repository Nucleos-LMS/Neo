"""Turning the vault on, as a stranger on an installed server does it.

The installer writes the vault's key but not its switch, so the vault is off
after an install. The page used to show ``python3 -m neo.core.vault init``,
which on an installed server finds no ``neo`` module (and as root in the right
folder would have used the wrong account). ``sudo neo-setup vault`` is the
command now; this runs the real script, with stand-ins only for root and
``runuser``, from an unrelated folder.
"""
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from neo.core import vault  # noqa: E402

KEY = "vault_master.key"


def _exe(path, body):
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o755)


@pytest.fixture
def server(tmp_path):
    """An installed layout: release, settings file, data folder, a caller's cwd."""
    etc, data, here, bin_ = (tmp_path / n for n in ("etc", "data", "elsewhere", "bin"))
    home = tmp_path / "opt/current"
    creds = data / "credentials"
    for d in (etc, creds, here, bin_, home / ".venv/bin"):
        d.mkdir(parents=True)
    (home / "neo").symlink_to(REPO / "neo")
    _exe(home / ".venv/bin/python", f'exec {sys.executable} "$@"')
    _exe(bin_ / "id", "echo 0")
    _exe(bin_ / "runuser", f'echo "$2" > {tmp_path}/ran-as; shift 3; exec "$@"')
    (etc / "neo.env").write_text(f"NEO_DATA_DIR={data}\nNEO_CREDS_DIR={creds}\n")
    text = (REPO / "neo/install/neo-setup").read_text()
    for k, v in {"ETC": etc, "PREFIX": tmp_path / "opt", "HOME": home, "USER": "svc"}.items():
        text = text.replace(f"@NEO_{k}@", str(v))

    def run(*args):
        return subprocess.run(["bash", "-c", text, "neo-setup", *args], cwd=here, text=True,
                              capture_output=True, timeout=60,
                              env={"PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(here)})
    run.creds, run.here, run.tmp = creds, here, tmp_path
    return run


def _installer_key(creds):
    """The key exactly as install.sh makes it (no newline, 0600)."""
    subprocess.run(["bash", "-c", 'umask 077; head -c 32 /dev/urandom | base64 | tr "+/" "-_" '
                    '| tr -d "\\n" > "$1"', "_", str(creds / KEY)], check=True)
    return (creds / KEY).read_bytes()


def test_the_old_command_did_not_work_there(server):
    r = subprocess.run([sys.executable, "-m", "neo.core.vault", "init"], cwd=server.here,
                       capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
    assert r.returncode != 0 and "No module named" in r.stderr


def test_neo_setup_vault_turns_it_on_and_keeps_the_installers_key(server):
    key = _installer_key(server.creds)
    r = server("vault")
    assert r.returncode == 0, r.stderr
    assert (server.creds / "vault_enabled.flag").exists()
    assert (server.creds / KEY).read_bytes() == key
    assert key.decode() not in r.stdout + r.stderr
    assert (server.tmp / "ran-as").read_text().strip() == "svc", "never as root"
    assert "vault is on" in r.stdout.lower()
    assert server("vault").returncode == 0, "safe to run twice"
    assert (server.creds / KEY).read_bytes() == key


def test_without_a_key_it_makes_a_private_one_and_does_not_show_it(server):
    r = server("vault")
    assert r.returncode == 0, r.stderr
    key = server.creds / KEY
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert key.read_text().strip() not in r.stdout + r.stderr


@pytest.mark.parametrize("broken", ["missing", "unusable"])
def test_a_lost_key_is_not_papered_over(server, broken):
    (server.creds / "vault_store.enc").write_bytes(b"old entries")
    if broken == "unusable":
        (server.creds / KEY).write_text("not a key")
    r = server("vault")
    assert r.returncode == 1 and "from your backup" in r.stdout
    assert not (server.creds / "vault_enabled.flag").exists()
    assert (server.creds / KEY).exists() is (broken == "unusable")


def test_every_place_that_names_the_command_names_the_real_one(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setattr(vault, "SETUP_BIN", tmp_path / "neo-setup")
    assert vault.setup_command().startswith("cd /")
    (tmp_path / "neo-setup").touch()
    with pytest.raises(vault.VaultDisabled, match="sudo neo-setup vault"):
        vault.add_entry("x", "login", username="u", password="invented")
    for rel in ("neo/web/routes/vault.py", "neo/web/templates/vault.html",
                "web/src/pages/settings/VaultPane.tsx"):
        assert "python3 -m neo.core.vault" not in (REPO / rel).read_text(), rel
