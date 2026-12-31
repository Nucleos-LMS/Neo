"""The app launcher's stand-in, for tests on a machine without it: the same harness
on a copy of the same run directory, WITHOUT the isolation. test_app_launcher.py pins
what the real one adds. Called like the real one: <run id> <limit> <proxy|none|change>.

STANDIN_NET names a file to read instead of /proc/self/net/dev."""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HARNESS = Path(__file__).resolve().parents[2] / "domain" / "app_harness.py"


def main(run_id: str, limit: str, alone: str) -> int:
    if os.environ.get("STANDIN_REFUSES"):
        print("neo-app-launcher: refused: " + os.environ["STANDIN_REFUSES"], file=sys.stderr)
        return 78
    assert alone == "change", alone
    src = Path(os.environ["NEO_DATA"]) / "app-runs" / run_id
    with tempfile.TemporaryDirectory(prefix="nbx-", dir="/tmp") as td:
        box = Path(td) / "run"
        shutil.copytree(src, box)
        dev = Path(td) / "dev"
        dev.write_text("Inter-| Receive\n face |bytes\n    lo: 0 0\n")
        s = box / "script.py"
        s.write_text(s.read_text().replace(
            "/proc/self/net/dev", os.environ.get("STANDIN_NET") or str(dev)))
        rc = subprocess.run(
            [os.environ.get("STANDIN_PYTHON") or sys.executable, str(HARNESS)], cwd=str(box),
            timeout=int(limit),
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(box), "LANG": "C.UTF-8",
                 "ECHO_APP_RUN_DIR": str(box)}).returncode
        for name in ("result.json", "scratch"):
            if (box / name).is_dir():
                shutil.copytree(box / name, src / name, dirs_exist_ok=True)
            elif (box / name).exists():
                shutil.copyfile(box / name, src / name)
    return rc


if __name__ == "__main__":
    sys.exit(main(*sys.argv[-3:]))
