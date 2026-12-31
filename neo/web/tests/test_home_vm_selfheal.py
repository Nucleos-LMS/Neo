"""A stale homevm.sh heals itself on the first verb it does not know
(the Air's script predated the window verbs, `neo vm new-tab`
answered "unknown: newwin", and nothing on the _step path refreshed it).

What these pin:
  * a step answered with homevm.sh's catch-all ("usage", "unknown: <verb>")
    pushes the current script once (refresh_script, sha-checked) and retries
    the step once; the retry's answer is the step's answer;
  * no loop: when the script is already current, an unknown verb fails
    straight away (no refresh, no retry), and a refresh that leaves the verb
    unknown fails after exactly one retry;
  * the agent token is never touched (no install_agent / agent verb).
"""
from __future__ import annotations

import shlex
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.domain import home_vm as hv  # noqa: E402

WINDOW_VERBS = {"wins", "newwin", "focus", "closewin"}


class StaleMac:
    """The Mac: an old homevm.sh without the window verbs until refreshed."""

    def __init__(self, sha: str = "0" * 64, heals: bool = True):
        self.sha, self.heals = sha, heals
        self.commands: list[str] = []
        self.refreshed = 0

    def __call__(self, command: str, timeout: int = 60) -> tuple[int, str]:
        self.commands.append(command)
        body = command.split("\n")[-1]
        if body.startswith("shasum"):
            return 0, f"{self.sha}  homevm.sh\n"
        if "base64 -D | tar -xzf -" in body:
            self.refreshed += 1
            self.sha = hv.HOST_SCRIPT_SHA
            return 0, f"{self.sha}  homevm.sh\n"
        verb = shlex.split(body)[1]
        if verb == "agent":
            raise AssertionError("the agent token must never be rotated here")
        stale = self.sha != hv.HOST_SCRIPT_SHA or not self.heals
        if verb in WINDOW_VERBS and stale:
            return 2, '{"ok":false,"step":"usage","msg":"unknown: %s"}' % verb
        if verb == "newwin":
            return 0, '{"ok":true,"step":"newwin","msg":"25165826 scratch"}'
        return 0, '{"ok":true,"step":"%s","msg":"ok"}' % verb

    def verb_calls(self, verb: str) -> int:
        n = 0
        for c in self.commands:
            body = c.split("\n")[-1]
            if body.split(" ")[0].endswith("homevm.sh") and shlex.split(body)[1] == verb:
                n += 1
        return n


def test_unknown_window_verb_refreshes_the_script_and_retries_once():
    mac = StaleMac()
    vm = hv.HomeVM("dev1", "owner@example.com", runner=mac, label="Air")
    got = vm._step("newwin", "https://example.com/", timeout=60)  # noqa: SLF001
    assert got["ok"] and got["msg"].startswith("25165826")
    assert mac.refreshed == 1
    assert mac.verb_calls("newwin") == 2
    # healed for the process: the next window verb goes straight through
    n = len(mac.commands)
    vm._step("wins")  # noqa: SLF001
    assert mac.refreshed == 1 and len(mac.commands) == n + 1


def test_a_verb_the_new_script_also_lacks_fails_after_one_retry_no_loop():
    mac = StaleMac(heals=False)
    vm = hv.HomeVM("dev1", "owner@example.com", runner=mac, label="Air")
    with pytest.raises(hv.HomeVMError, match="unknown: newwin"):
        vm._step("newwin", "https://example.com/")  # noqa: SLF001
    assert mac.refreshed == 1 and mac.verb_calls("newwin") == 2
    # a second call does not refresh or retry again
    with pytest.raises(hv.HomeVMError, match="unknown: newwin"):
        vm._step("newwin", "https://example.com/")  # noqa: SLF001
    assert mac.refreshed == 1 and mac.verb_calls("newwin") == 3


def test_current_script_unknown_verb_fails_without_refresh_or_retry():
    mac = StaleMac(sha=hv.HOST_SCRIPT_SHA, heals=False)
    vm = hv.HomeVM("dev1", "owner@example.com", runner=mac, label="Air")
    vm.refresh_script()                      # confirmed current this process
    n = len(mac.commands)
    with pytest.raises(hv.HomeVMError, match="unknown: wins"):
        vm._step("wins")  # noqa: SLF001
    assert mac.refreshed == 0 and len(mac.commands) == n + 1


def test_other_failures_do_not_trigger_a_refresh():
    def mac(command, timeout=60):
        mac.commands.append(command)
        return 1, '{"ok":false,"step":"ensure","msg":"limactl: VM not running"}'
    mac.commands = []
    vm = hv.HomeVM("dev1", "owner@example.com", runner=mac, label="Air")
    with pytest.raises(hv.HomeVMError, match="VM not running"):
        vm.ensure()
    assert len(mac.commands) == 1
