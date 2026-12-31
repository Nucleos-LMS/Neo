#!/usr/bin/env python3
"""Safely enable ufw with default-deny + allowlist of 22/80/443.

Per bugs/security-B-ufw.md: before `ufw --force enable`, spawn a
watchdog that checks 60 seconds later whether sshd is still listening
on :22 and whether loopback can connect to :22. If either check fails
the watchdog runs `ufw disable` — recovering the SSH path before the owner
notices. After ufw is enabled, wait through a clean 90-second settle
window, then cancel the watchdog by touching the trigger file.

Usage:
    python3 tools/enable_ufw.py                  # apply on live VPS
    python3 tools/enable_ufw.py --dry-run        # print plan, no exec
    python3 tools/enable_ufw.py --owner-ip IP     # add extra belt rule

Exit codes:
    0  ufw active with the expected rules
    1  watchdog tripped / ufw failed to come up active
"""
from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence


def _legacy_owner_ip_flags() -> tuple:
    """The old spelling of --owner-ip, still accepted (older runbooks and
    scripts pass it). It lives in neo.core.legacy_names; this script may run
    from a checkout where neo is not importable, so resolve it defensively."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from neo.core.legacy_names import LEGACY_FLAG_OWNER_IP
        return (LEGACY_FLAG_OWNER_IP,)
    except Exception:  # noqa: BLE001 - the flag is a convenience, never fatal
        return ()
    finally:
        try:
            sys.path.remove(str(Path(__file__).resolve().parents[1]))
        except ValueError:
            pass


PORTS = ("22/tcp", "80/tcp", "443/tcp")
WATCHDOG_DEADLINE_SEC = 60
SETTLE_WINDOW_SEC = 90
SSH_PORT = 22


def plan(owner_ip: Optional[str] = None) -> List[List[str]]:
    """Return the sequence of ufw subcommands that lock the firewall down.

    Defaults come BEFORE allow-rules so a mid-apply abort never leaves
    the box in "default deny incoming + no allow for ssh + enabled" —
    enable is the last step, after the watchdog is armed.
    """
    cmds: List[List[str]] = [
        ["default", "deny", "incoming"],
        ["default", "allow", "outgoing"],
    ]
    for p in PORTS:
        cmds.append(["allow", p])
    if owner_ip:
        cmds.append(["allow", "from", owner_ip])
    return cmds


def watchdog_script(
    trigger_path: str,
    deadline_seconds: int = WATCHDOG_DEADLINE_SEC,
    ssh_port: int = SSH_PORT,
    ufw_bin: str = "ufw",
) -> str:
    """Return the bash watchdog script.

    Sleeps `deadline_seconds` in 1-second increments (so the cancel
    trigger lands fast), then runs two independent checks:
      (a) `ss -tlnp` shows a listener on the SSH port
      (b) loopback TCP connect to that port returns successfully
    If either check fails the watchdog runs `ufw disable` to recover
    SSH access. If the trigger file appears at any point the watchdog
    exits 0 without firing.
    """
    quoted_trigger = shlex.quote(trigger_path)
    quoted_ufw = shlex.quote(ufw_bin)
    return f"""#!/bin/bash
set -u
TRIGGER={quoted_trigger}
DEADLINE={deadline_seconds}
PORT={ssh_port}
UFW={quoted_ufw}

for _ in $(seq 1 $DEADLINE); do
  if [ -f "$TRIGGER" ]; then
    exit 0
  fi
  sleep 1
done

if [ -f "$TRIGGER" ]; then
  exit 0
fi

if ! ss -tlnp 2>/dev/null | grep -q ":$PORT\\b"; then
  "$UFW" disable
  echo "watchdog: sshd not on :$PORT - ufw disabled" >&2
  exit 1
fi

if ! (exec 3<>/dev/tcp/127.0.0.1/$PORT) 2>/dev/null; then
  "$UFW" disable
  echo "watchdog: loopback :$PORT unreachable - ufw disabled" >&2
  exit 1
fi
exec 3<&- 2>/dev/null || true
exit 0
"""


@dataclass
class Outcome:
    applied: List[List[str]] = field(default_factory=list)
    watchdog_pid: Optional[int] = None
    enabled: bool = False
    rolled_back: bool = False
    status_output: str = ""


def _run(argv: Sequence[str], *, check: bool = True,
         capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        list(argv), check=check, text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def apply(
    owner_ip: Optional[str] = None, *,
    dry_run: bool = False,
    skip_watchdog: bool = False,
    settle_seconds: int = SETTLE_WINDOW_SEC,
    ufw_bin: str = "ufw",
    runner=_run,
) -> Outcome:
    """Apply the ufw plan.

    `runner` is injected so tests can capture invocations without
    actually executing `ufw`.
    """
    cmds = plan(owner_ip)
    out = Outcome()
    if dry_run:
        out.applied = cmds
        return out

    for argv in cmds:
        runner([ufw_bin, *argv])
        out.applied.append(argv)

    trigger_path: Optional[str] = None
    if not skip_watchdog:
        fd, trigger_path = tempfile.mkstemp(prefix="ufw_watchdog_cancel_",
                                            suffix=".trigger")
        os.close(fd)
        os.unlink(trigger_path)
        script_fd, script_path = tempfile.mkstemp(prefix="ufw_watchdog_",
                                                  suffix=".sh")
        with os.fdopen(script_fd, "w") as fh:
            fh.write(watchdog_script(trigger_path, ufw_bin=ufw_bin))
        os.chmod(script_path, 0o755)
        proc = subprocess.Popen(
            ["/bin/bash", script_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            preexec_fn=os.setsid,
        )
        out.watchdog_pid = proc.pid

    runner([ufw_bin, "--force", "enable"])
    out.enabled = True

    if settle_seconds > 0:
        time.sleep(settle_seconds)

    status = runner([ufw_bin, "status"], capture=True)
    out.status_output = status.stdout or ""
    if "Status: active" not in out.status_output:
        out.rolled_back = True
        out.enabled = False

    if trigger_path is not None:
        Path(trigger_path).touch()
    return out


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely enable ufw with allowlist of 22/80/443.",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Print plan and exit; never invoke ufw.")
    parser.add_argument("--owner-ip", *_legacy_owner_ip_flags(), dest="owner_ip", default=None,
                        help="Optional belt-and-suspenders source IP.")
    parser.add_argument("--skip-watchdog", action="store_true",
                        help="(Tests only) Skip the watchdog spawn.")
    parser.add_argument("--settle", type=int, default=SETTLE_WINDOW_SEC,
                        help="Clean window before cancelling watchdog.")
    args = parser.parse_args(argv)

    if args.dry_run:
        for cmd in plan(args.owner_ip):
            print("ufw " + " ".join(cmd))
        return 0

    out = apply(owner_ip=args.owner_ip,
                skip_watchdog=args.skip_watchdog,
                settle_seconds=args.settle)
    if out.rolled_back or not out.enabled:
        print("ufw enable did not reach active state", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
