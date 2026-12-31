"""The app that records meetings is found by what it offers. What it stored
under its own id (recap threads, task source, share grants, files) must not move."""
from __future__ import annotations

import importlib
import subprocess
import sys

import pytest


def test_old_module_names_are_the_same_modules():
    base = "neo.domain.app_plugins.readai"
    for old, new in (("neo.domain.readai_search", f"{base}.client"),
                     ("neo.domain.triage_readai", f"{base}.followups")):
        assert importlib.import_module(old) is importlib.import_module(new)


def test_stored_ids_are_unchanged():
    from neo.core import app_capabilities
    from neo.web import automations, neo_aggregator
    src = app_capabilities.meeting_source()
    assert (src.source, src.thread_prefix) == ("readai", "readai-")
    assert (automations.SOURCE, automations.THREAD_PREFIX) == ("readai", "readai-")
    assert neo_aggregator.TASK_SOURCES == ("echo", "clickup", "slack", "calendar", "readai")


def test_sign_in_answers_on_the_apps_own_routes_first(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "invented-secret-for-tests-only")
    from neo.web.app import create_app
    paths = [getattr(r, "path", "") for r in create_app().routes]
    for path in ("/auth/readai/start", "/auth/readai/callback"):
        assert path in paths
    generic = [i for i, p in enumerate(paths) if p.startswith("/auth/{")]
    assert generic and paths.index("/auth/readai/callback") < min(generic)


def test_its_files_stay_protected():
    from neo.domain import org_apps
    assert "readai_oauth_client.json" in org_apps._shipped_client_files()
    assert {"readai_token.json", "readai_enabled.flag"} <= org_apps._credential_names_in_use()


def test_skill_rows_sit_where_they_were():
    from neo.web import neo_aggregator as agg
    names = [r[0] for r in agg._with_app_rows(agg.MCP_CONNECTORS, "mcp.")]
    assert names[names.index("mcp.readai") - 1] == "mcp.notion"
    names = [r[0] for r in agg._with_app_rows(agg.OWNED_WRAPPERS, "wrapper.")]
    assert names[names.index("wrapper.readai_search") - 1] == "wrapper.clickup"


WITHOUT = """
from neo.core import app_plugins
real = app_plugins.hook
app_plugins.hook = lambda slug, name: None if slug == "readai" else real(slug, name)
from neo.core import app_capabilities
app_capabilities._meetings = None
assert app_capabilities.meeting_source() is None
from neo.domain import triage
assert triage._run_and_post_meeting_followups() == 0
from neo.web import automations, neo_aggregator, org_logos
from neo.core import runner
assert "readai" not in neo_aggregator.TASK_SOURCES
assert org_logos._meeting_id("readai-1") is None
automations._setup_env = lambda: None
automations.warm_icons = automations.warm_app_icons = lambda *a: 0
def no(*a): raise AssertionError("a cached meeting was recapped again")
automations._meetings_since = no
assert automations._run(None, "poll") == 0
text = automations._prep_prompt({"title": "Call", "start": "", "end": "", "attendees": []})
assert "Read" + ".AI" not in text and "READ" + ".AI" not in text and "MCP" not in text
"""


def test_a_neo_without_a_meeting_app_runs_and_recaps_nothing(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "VULCAN_ENV": "dev",
           "NEO_STATE_DB": str(tmp_path / "s.db"), "NEO_CREDS_DIR": str(tmp_path),
           "WORKSPACE_BASE": str(tmp_path / "ws"),
           "PYTHONPATH": ":".join(p for p in sys.path if p)}
    run = subprocess.run([sys.executable, "-c", WITHOUT], env=env,
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr[-2000:]


@pytest.mark.parametrize("name", ["readai_search", "triage_readai"])
def test_old_source_files_are_gone(name):
    from pathlib import Path

    from neo import domain
    assert not (Path(domain.__file__).parent / f"{name}.py").exists()
