"""The service worker must cache the React app's real payload.

Almost nothing used to be cached, for two independent reasons:

  1. sw.js precached and cached only '/static/' — the RETIRED Jinja UI's asset
     prefix. The thing users actually load, /app/assets/<name>-<hash>.js
     (~1.4 MB), never entered the SW cache at all.
  2. nginx sends `Cache-Control: no-cache` for everything under /app/,
     hashed build output included, so the HTTP cache couldn't hold it either.

This file pins (1). (2) lives in /etc/nginx/sites-available/echo, outside the
repo — see docs/CACHING.md for the patch.

Why cache-first is SAFE here specifically: vite puts a content hash in every
asset filename, so the URL *is* the version and a new build produces new names.
The staleness that forced /static/ onto stale-while-revalidate cannot happen.
index.html and version.json are deliberately excluded — they are how the app
learns a new build exists.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_SW = Path(__file__).resolve().parents[2] / "neo" / "web" / "static" / "sw.js"


@pytest.fixture(scope="module")
def sw() -> str:
    return _SW.read_text()


def test_hashed_app_assets_are_recognised(sw: str):
    assert "function isHashedAppAsset" in sw
    assert "'/app/assets/'" in sw


def test_they_are_served_cache_first(sw: str):
    """cache-first, not stale-while-revalidate: a hashed URL can't go stale."""
    body = sw.split("function isHashedAppAsset")[1]
    assert "caches.match(req).then((hit) => hit ||" in sw, (
        "cache-first means: return the hit, only fetch on miss"
    )
    assert body  # predicate exists ahead of the handler


def test_the_branch_runs_before_the_static_and_preview_rules(sw: str):
    """Ordering matters — a later rule would shadow it."""
    i_hashed = sw.index("if (isHashedAppAsset(url))")
    i_preview = sw.index("if (isPreview(url))")
    i_static = sw.index("if (isStatic(url))")
    assert i_hashed < i_preview < i_static


def test_the_shell_and_version_stamp_are_NOT_cache_first(sw: str):
    """They are how a stale window discovers a new build. Caching them
    aggressively is how you pin an old bundle forever."""
    assert "'/app/assets/'" in sw
    pred = sw.split("function isHashedAppAsset")[1].split("}")[0]
    assert "version.json" not in pred
    assert "index.html" not in pred


def test_cache_name_was_bumped(sw: str):
    """A new caching rule needs a new cache, or old clients keep the old one."""
    m = re.search(r"const CACHE_NAME = 'echo-v(\d+)'", sw)
    assert m, "CACHE_NAME must be a versioned echo-vN"
    assert int(m.group(1)) >= 12, "bump when caching behaviour changes"


def test_writes_and_auth_flows_still_bypass_the_sw(sw: str):
    """Regressions here caused real incidents; keep the guards."""
    assert "if (req.method !== 'GET') return;" in sw
    assert "url.pathname.startsWith('/auth/')" in sw
    assert "url.pathname === '/login'" in sw


# --------------------------------------------------------------------------- #
# The 124-second load
# --------------------------------------------------------------------------- #
#
# Server-side the whole boot path measured under 2s (/api/tasks 0.62s, home
# aggregator 1.98s), yet Alex recorded a 124-second load. The mechanism: the
# SW's HTML handler was network-first with NO timeout, so a navigation fetch
# stalling on a flaky cellular link blocked for however long the OS allowed —
# minutes — before the .catch finally served the cached shell that had been
# sitting there the whole time.

def test_shell_fetch_is_bounded(sw: str):
    assert "SHELL_NETWORK_MS" in sw, "the shell fetch must have a deadline"
    m = re.search(r"SHELL_NETWORK_MS = (\d+)", sw)
    assert m and 1000 <= int(m.group(1)) <= 10000, (
        "deadline must be seconds, not minutes — and not so short that a "
        "healthy-but-slow connection never gets fresh HTML"
    )


def test_timeout_serves_the_cached_shell(sw: str):
    """On timeout OR failure the cached copy answers; the network fetch keeps
    running in the background to refresh the cache for next time."""
    assert "Promise.race" in sw
    assert "winner === 'timeout' || winner === 'failed'" in sw
    assert "network.catch(() => {});" in sw, (
        "the losing fetch must still refresh the cache, and must not become "
        "an unhandled rejection"
    )


def test_first_visit_still_waits_for_the_network(sw: str):
    """No cached shell = nothing better to show; keep waiting, then /offline."""
    body = sw.split("if (isHTML(req))")[1]
    assert "if (cached)" in body
    assert "'/offline'" in body


def test_cache_name_bumped_for_v13(sw: str):
    m = re.search(r"const CACHE_NAME = 'echo-v(\d+)'", sw)
    assert m and int(m.group(1)) >= 13


def test_desktop_apps_go_straight_to_the_server(sw: str):
    """A saved copy would be the old app after an update; it also hid the
    "Still downloading" page."""
    handler = sw[sw.index("addEventListener('fetch'"):]
    skip = handler.index("if (url.pathname.startsWith('/static/desktop/')) return;")
    assert skip < handler.index("respondWith")
