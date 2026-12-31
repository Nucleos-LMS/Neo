"""neo.core.config (NEO_* with ECHO_* fallback) and neo.core.units (unit names
by role), plus the optional host units and the shipped sudo rules."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


# --- config.setting -----------------------------------------------------------

def test_setting_prefers_neo_then_echo_then_default(monkeypatch):
    from neo.core.config import setting, setting_is_set
    monkeypatch.delenv("NEO_ZZ_KNOB", raising=False)
    monkeypatch.delenv("ECHO_ZZ_KNOB", raising=False)
    assert setting("ZZ_KNOB") is None
    assert setting("ZZ_KNOB", "d") == "d"
    assert not setting_is_set("ZZ_KNOB")
    monkeypatch.setenv("ECHO_ZZ_KNOB", "legacy")
    assert setting("ZZ_KNOB", "d") == "legacy"
    assert setting_is_set("ZZ_KNOB")
    monkeypatch.setenv("NEO_ZZ_KNOB", "new")
    assert setting("ZZ_KNOB", "d") == "new"
    # os.environ.get semantics: a SET-but-empty NEO_ name wins (deliberate blank)
    monkeypatch.setenv("NEO_ZZ_KNOB", "")
    assert setting("ZZ_KNOB", "d") == ""


def test_no_plain_echo_env_reads_left_in_neo():
    """Every ECHO_* read under neo/ goes through config.setting, except the
    documented exceptions (env_guard, the sandboxed egress proxy, modules run
    by path, and reads that already did NEO-then-ECHO inline)."""
    out = subprocess.run(
        ["git", "grep", "-nE", r"os\.(environ\.get|getenv)\(\s*['\"]ECHO_", "--",
         "neo/*.py", ":!*/tests/*"], cwd=ROOT, capture_output=True, text=True).stdout
    # Modules run BY PATH (hooks, the sandboxed app harness, stdlib-only
    # scripts) cannot import the neo package, so they keep their direct reads.
    allowed = ("neo/core/env_guard.py", "neo/domain/app_egress_proxy.py",
               "neo/core/bounded_reads.py", "neo/core/continuations.py",
               "neo/core/detach_guard.py", "neo/core/host_isolation.py",
               "neo/core/model_prices.py", "neo/core/vault.py",
               "neo/core/work_state.py", "neo/domain/app_git.py",
               "neo/domain/app_harness.py", "neo/domain/app_image.py")
    left = [l for l in out.splitlines()
            if not l.startswith(allowed) and 'os.environ.get("NEO_' not in l
            # env_guard's one switch: config.py says it must not gain a second spelling.
            and 'os.environ.get("ECHO_ALLOW_TEST_SEND")' not in l]
    assert left == []


# --- units --------------------------------------------------------------------

OPTIONAL = ROOT / "neo" / "install" / "units" / "optional"


def test_unit_names_are_the_neo_names():
    """A fresh install has only neo-* units; there is no legacy fallback."""
    from neo.core.units import unit
    assert unit("web") == "neo-web"
    assert unit("sessions") == "neo-sessions"
    assert unit("slack") == "neo-slack"
    assert unit("voice") == "neo-voice"


def test_role_of_reads_the_neo_names_only():
    from neo.core.units import role_of
    assert role_of("neo-web") == "web"
    assert role_of("neo-web.service") == "web"
    assert role_of("neo-slack") == "slack"
    assert role_of("nginx") is None
    for legacy in ("echo", "web", "sessions", "other-web"):
        assert role_of(legacy) is None, legacy


def test_no_role_names_a_legacy_unit():
    import neo.core.units as u
    for role in u.UNIT_NAMES:
        name = u.unit(role)
        assert name.startswith("neo-"), (role, name)


def _installable(name: str) -> bool:
    """A core unit ships in units/, an optional one in units/optional/."""
    return any((d / f"{name}.service").is_file() for d in (OPTIONAL.parent, OPTIONAL))


def test_every_role_has_an_installable_unit():
    import neo.core.units as u
    missing = [role for role in u.UNIT_NAMES if not _installable(u.unit(role))]
    assert not missing, missing


def test_mutation_a_role_with_no_unit_file_is_caught():
    assert _installable("neo-web") and _installable("neo-slack")
    assert not _installable("neo-no-such-role")


def test_optional_units_reference_only_neo_units():
    """A neo-* unit that Requires=/Unit=/After= an echo-* unit would pull in a
    unit no install creates."""
    for f in OPTIONAL.rglob("*"):
        if f.is_file():
            for line in f.read_text().splitlines():
                if line.startswith("#"):
                    continue
                assert not re.search(r"(?<![\w/-])echo(-[\w-]+)?\.(service|timer)\b", line), (f.name, line)


def test_units_cli_prints_role_names():
    run = lambda *a: subprocess.run(["python3", str(ROOT / "neo/core/units.py"), *a],
                                    capture_output=True, text=True)
    assert run("web", "slack").stdout.split() == ["neo-web", "neo-slack"]
    assert run("nope").returncode == 2


def test_only_the_read_only_sudo_rules_are_shipped():
    """A user who can write and start a unit file is root. What neo-diag may
    hold is checked in test_neo_diag."""
    assert [f.name for f in (ROOT / "tools" / "sudoers").iterdir()] == ["neo-diag"]


def test_github_token_timer_has_persistent_calendar_trigger():
    """OnBootSec/OnUnitActiveSec do not survive a reboot race (no
    next run after boot, token expired, promotions refused) and Persistent=
    only covers OnCalendar, so the timer needs the OnCalendar+Persistent pair."""
    p = OPTIONAL / "neo-github-token.timer"
    keys = [ln.strip() for ln in p.read_text().splitlines() if not ln.startswith("#")]
    assert any(k.startswith("OnCalendar=") for k in keys), p
    for keep in ("OnBootSec=", "OnUnitActiveSec="):
        assert any(k.startswith(keep) for k in keys), (p, keep)
    assert "Persistent=true" in keys, p
