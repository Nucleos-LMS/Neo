"""An app nobody has tried with a real account says so where a person adds it."""
from pathlib import Path

from neo.web import app_catalog


def _payload():
    return app_catalog.catalog_payload({"rows": [
        {"slug": "notion", "display_name": "Notion"},
        {"slug": "booking_browser", "display_name": "Booking.com"},
        {"slug": "our_own_tool", "display_name": "Our own tool"},
    ]})


def test_only_apps_tried_with_a_real_account_go_without_the_mark():
    marks = {a["id"]: a["not_yet_tested"] for part in _payload().values() for a in part}
    assert {i for i, mark in marks.items() if not mark} == (
        app_catalog.TRIED_WITH_REAL_ACCOUNTS | {"our_own_tool"})
    assert marks["booking_browser"] and marks["salesforce"] and marks["youtube"]


def test_an_app_that_ships_only_as_a_record_file_has_the_mark():
    from neo.core import app_plugins
    for slug in app_plugins.shipped_slugs():
        app_id = app_catalog.SLUG_TO_APP.get(slug, slug)
        assert app_catalog.not_yet_tested(app_id) == (
            app_id not in app_catalog.TRIED_WITH_REAL_ACCOUNTS), slug
    assert app_catalog.not_yet_tested("easypost") and app_catalog.not_yet_tested("buffer")


def test_the_docs_name_the_same_apps():
    text = (Path(__file__).parents[3] / "docs/CONNECTIONS.md").read_text()
    said = " ".join(text.split("### Not yet tested", 1)[1].split("###", 1)[0].split())
    named = said.split("real accounts:", 1)[1].split(".", 1)[0]
    for app_id in app_catalog.TRIED_WITH_REAL_ACCOUNTS - {"google_personal"}:
        assert app_catalog.APPS[app_id].name in named, app_id
    for app_id in set(app_catalog.APPS) - app_catalog.TRIED_WITH_REAL_ACCOUNTS:
        assert app_catalog.APPS[app_id].name not in named, app_id
