"""A fresh install must not keep running with the settings from before
step_turn_pool wrote them (3.7: multi-user stayed off until a restart)."""
import re
import subprocess
from pathlib import Path

SH = Path(__file__).resolve().parents[1] / "install" / "install.sh"


def _run(tmp_path, running: str):
    text = SH.read_text()
    fn = re.search(r"^step_settings_in_use\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
    fn = fn.replace("/proc/$pid/environ", f"{tmp_path}/environ")
    (tmp_path / "environ").write_bytes(running.replace("\n", "\0").encode())
    (tmp_path / "neo.env").write_text("A=1\nVULCAN_MULTI_USER=1\nNEO_TURN_USERS=1\n")
    script = f'''set -euo pipefail
NEO_ETC={tmp_path}
log() {{ :; }}
die() {{ echo "DIE $*"; exit 1; }}
curl() {{ :; }}
systemctl() {{ if [ "$1" = show ]; then echo 42; else echo "$*"; fi; }}
{fn}
step_settings_in_use
'''
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout.split("\n")[:-1]


BOTH = ["restart neo-web.service", "restart neo-sessions.service"]


def test_started_before_the_settings_were_written(tmp_path):
    assert _run(tmp_path, "A=1\n") == BOTH


def test_running_with_the_other_value(tmp_path):
    assert _run(tmp_path, "VULCAN_MULTI_USER=0\nNEO_TURN_USERS=1\n") == BOTH


def test_already_in_use_interrupts_nobody(tmp_path):
    assert _run(tmp_path, "VULCAN_MULTI_USER=1\nNEO_TURN_USERS=1\n") == []


def test_runs_after_the_pool_and_before_the_first_admin():
    steps = re.findall(r"^step_\w+$", SH.read_text(), re.M)
    assert steps.index("step_turn_pool") < steps.index("step_settings_in_use") < steps.index("step_first_admin")
