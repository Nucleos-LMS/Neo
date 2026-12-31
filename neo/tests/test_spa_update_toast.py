"""UpdateToast — a stale PWA window must notice a deploy, and must not reload
work out from under the reader.

Two real failures are pinned here.

1. THE BASELINE RACE: the app stopped prompting for a reload after an
   update. The component learned its own version by
   fetching /app/version.json on mount and remembering the first successful
   answer. If that first fetch failed, the next poll adopted whatever was live
   as the baseline — so a window open across a deploy could never tell it was
   stale. Fixed by compiling the build stamp INTO the bundle, so the running
   code knows its own identity and there is nothing to race.

2. AUTO-RELOAD DESTROYING A CREDENTIAL PASTE. The "is it safe to reload?"
   check looked at text/search/email/untyped inputs and textareas only. The
   workspace-setup wizard and the chat SecretCard render OAuth client secrets
   and API keys as type="password", which it ignored — so a silent reload could
   wipe a half-pasted secret. A silent reload is fine only if nothing is
   lost; this is the case where something is.

No JS test runner is configured for web, so these assert on the source
the same way test_vulcan_no_inline_scripts does for templates.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_SPA = _REPO / "web" / "src"
_TOAST = _SPA / "components" / "UpdateToast.tsx"
_VITE = _REPO / "web" / "vite.config.ts"


_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)


@pytest.fixture(scope="module")
def toast() -> str:
    return _TOAST.read_text()


@pytest.fixture(scope="module")
def toast_code(toast: str) -> str:
    """Source with comments stripped — the prose explains the OLD bug and
    would otherwise satisfy assertions about the new code."""
    return _COMMENT_RE.sub(" ", toast)


# --- 1. the baseline race ------------------------------------------------------

def test_build_stamp_is_compiled_into_the_bundle():
    """vite must inject the SAME stamp it writes to version.json."""
    cfg = _VITE.read_text()
    assert "const BUILD_VERSION" in cfg, "the stamp must be one shared constant"
    assert "__NEO_BUILD_VERSION__" in cfg and "define:" in cfg
    # Both consumers use the constant, not a fresh Date.now().
    assert cfg.count("Date.now()") == 1, (
        "two Date.now() calls means version.json and the bundle can disagree"
    )
    assert "JSON.stringify({ v: BUILD_VERSION })" in cfg


def test_declaration_exists_for_the_injected_global():
    d = (_SPA / "vite-env.d.ts").read_text()
    assert "__NEO_BUILD_VERSION__" in d


def test_own_version_is_not_learned_by_fetching(toast_code: str):
    """The regression: adopting a fetched version as the baseline."""
    assert "__NEO_BUILD_VERSION__" in toast_code
    assert re.search(r"MY_VERSION\s*[:=]", toast_code)
    # The old shape was `booted == null` / `booted = v`. It must be gone from
    # the CODE (the docstring still describes it, deliberately).
    assert "booted" not in toast_code, (
        "a fetched baseline can be raced by a failed first fetch"
    )


def test_a_failed_poll_is_not_treated_as_evidence(toast_code: str):
    """fetch failure must mean 'unknown', never 'up to date' or 'stale'."""
    assert "if (deployed == null) return false" in toast_code


# --- 2. reloading must not destroy work ---------------------------------------

def test_password_fields_block_an_automatic_reload(toast_code: str):
    """The wizard and SecretCard type secrets into password inputs."""
    assert 'input[type="password"]' in toast_code, (
        "a half-pasted OAuth secret must survive a deploy"
    )


def test_other_value_bearing_inputs_are_covered(toast_code: str):
    for sel in ('input[type="text"]', 'input[type="email"]',
                'input[type="url"]', 'input[type="tel"]',
                'input[type="number"]', 'input:not([type])', 'textarea'):
        assert sel in toast_code, sel
    assert 'contenteditable="true"' in toast_code


def test_components_can_opt_out_of_silent_reload(toast_code: str):
    assert "[data-reload-unsafe]" in toast_code


def test_the_credential_surfaces_actually_opt_out():
    """The marker is only worth having if the fragile screens use it."""
    wizard = (_SPA / "components" / "AppSetupForm.tsx").read_text()
    secret = (_SPA / "components" / "live" / "SecretCard.tsx").read_text()
    assert "data-reload-unsafe" in wizard, "setup wizard credential form"
    assert "data-reload-unsafe" in secret, "chat SecretCard"


def test_auto_reload_is_guarded_but_a_tap_always_wins(toast_code: str):
    """Visibility self-heal checks safety; the toast button does not."""
    assert "!reloadWouldLoseWork()" in toast_code
    assert "window.location.reload()" in toast_code
    # The manual path is an onClick with no safety condition attached.
    assert "onClick={() => window.location.reload()}" in toast_code


def test_toast_still_exists_as_the_fallback(toast: str):
    assert "Neo was updated" in toast


def test_toast_is_mounted_in_the_app():
    app = (_SPA / "App.tsx").read_text()
    assert "UpdateToast" in app and "<UpdateToast />" in app
