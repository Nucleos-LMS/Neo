"""The `apps` automation pass must NOT drop privilege before spawning.

The scheduled-app tick shipped dropping every pass to the service
user. The brain passes need that; the `apps` pass cannot survive it. It asks
app_runner to start a systemd transient unit, which needs root, and writes
its run directory under a root-owned runs dir. So for 3.5 hours
the tick fired every 15 minutes and failed every time:

    Permission denied: '<root-owned app-runs dir>/anthropic_cost-...'
    Failed to start transient service unit: Interactive authentication required

...while the Home card it feeds sat at a stale figure and nothing surfaced.
Dropping first bought no safety either: app_runner's own drop is strictly
stronger (the app's script runs as the apps user, filesystem hidden, egress
pinned). These tests pin the policy so a future tidy-up cannot re-flatten it.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web.app import PRIVILEGED_AUTOMATION_MODES, automation_spawn_env  # noqa: E402

BASE = {"PATH": "/usr/bin", "HOME": "/fixed/root-home", "VULCAN_ENV": "prod"}


def test_apps_pass_keeps_root():
    env, drop = automation_spawn_env("apps", BASE)
    assert drop is False
    assert env["HOME"] == "/fixed/root-home"
    assert env["PATH"] == "/usr/bin"


def test_brain_passes_drop_to_echo():
    for mode in ("poll", "meetings"):
        env, drop = automation_spawn_env(mode, BASE)
        assert drop is True, mode
        # the service account's home — resolved, never a spelled-out path.
        from neo.core.paths import service_home
        assert env["HOME"] == service_home(), mode
        assert env["PATH"].startswith(service_home() + "/.local/bin:"), mode


def test_every_pass_is_unbuffered():
    for mode in ("poll", "apps", "meetings"):
        env, _ = automation_spawn_env(mode, BASE)
        assert env["PYTHONUNBUFFERED"] == "1", mode


def test_base_env_is_not_mutated():
    before = dict(BASE)
    automation_spawn_env("poll", BASE)
    automation_spawn_env("apps", BASE)
    assert BASE == before


def test_other_env_is_carried_through():
    for mode in ("poll", "apps", "meetings"):
        env, _ = automation_spawn_env(mode, BASE)
        assert env["VULCAN_ENV"] == "prod", mode


def test_only_apps_is_privileged():
    assert PRIVILEGED_AUTOMATION_MODES == {"apps"}
