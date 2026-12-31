"""app_capabilities: apps are found by what their plugin offers, not by name."""
from neo.core import app_capabilities, app_plugins


def test_committed_row_lets_a_plugin_resolve():
    assert "google_admin" in app_plugins.plugin_slugs()
    mod = app_plugins.plugin("google_admin")
    assert mod is not None and mod.SLUG == "google_admin"


def test_a_plugin_dir_without_a_committed_row_or_record_is_not_a_plugin():
    # a made-up slug never resolves, and is never cached
    assert app_plugins.plugin("no_such_app") is None
    assert "no_such_app" not in app_plugins.plugin_slugs()


def test_directory_hook_keeps_the_stored_source_id():
    # user settings store "google_directory" in contacts_apps; it must not change
    assert [d.source for d in app_capabilities.directories()] == ["google_directory"]


def test_executor_name_is_the_slug_records_already_use():
    ex = app_capabilities.executors()
    assert set(ex) == {"google_admin"}
    assert callable(ex["google_admin"].execute)
