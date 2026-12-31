"""H (round-2 review): the autouse org-key fixture must never preserve a
real key inherited from the environment."""
from pathlib import Path

import pytest


@pytest.fixture()
def cf(request):
    """The conftest module pytest ALREADY loaded for this directory. Never
    exec the file again: its top level mints the session state db and points
    NEO_STATE_DB at it, so a second copy repoints every later test at an
    unpinned db (it read as a FRESH install: allow_neo_mods off, the super
    admin guarded — 3 order-dependent workspace_guard failures, 4158 r3)."""
    want = (Path(__file__).resolve().parent / "conftest.py")
    for plugin in request.config.pluginmanager.get_plugins():
        f = getattr(plugin, "__file__", None)
        if f and Path(f).resolve() == want:
            return plugin
    raise AssertionError(f"conftest not loaded: {want}")


def test_a_real_inherited_key_is_replaced(cf, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-inherited-not-the-fake-key")
    cf.install_fake_org_key(monkeypatch)
    import os
    assert os.environ["ANTHROPIC_API_KEY"] == cf.FAKE_ORG_KEY


def test_the_running_test_sees_only_the_fake(cf):
    import os
    assert os.environ.get("ANTHROPIC_API_KEY") == cf.FAKE_ORG_KEY
