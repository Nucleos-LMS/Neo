"""One key, one fingerprint: the installer prints the form the source install,
the bootstrap and Settings > Releases show, so a person can compare them."""
import re
import subprocess
from pathlib import Path

from neo.release import signing

ROOT = Path(__file__).resolve().parents[3]
INSTALL = (ROOT / "neo/install/install.sh").read_text()


def _function(name: str) -> str:
    m = re.search(rf"^{name}\(\) \{{.*?^\}}$", INSTALL, re.S | re.M)
    assert m, f"install.sh has no {name}()"
    return m.group(0)


def test_installer_prints_the_same_fingerprint_as_signing(tmp_path):
    made = signing.generate_keypair(tmp_path)
    r = subprocess.run(["bash", "-c", _function("key_fingerprint") + '\nkey_fingerprint "$1"', "_", made["public_key"]],
                       capture_output=True, text=True, check=True)
    assert re.fullmatch(r"ed25519:[0-9a-f]{16}", made["fingerprint"])
    assert r.stdout.strip() == made["fingerprint"]


def test_the_pinned_key_line_uses_it():
    line = next(l for l in INSTALL.splitlines() if "publisher key pinned" in l)
    assert '$(key_fingerprint "$NEO_ETC/publisher.pub")' in line
