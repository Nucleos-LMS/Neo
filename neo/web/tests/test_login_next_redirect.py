"""Post-login deep-link redirect (?next=) — must land the user where they
clicked, and must never be an open redirect.

Provenance: this feature arrived through Neo's own self-modification pathway
(branch selfmod/login-next-redirect) — the first change to do so.
The behaviour was right; the validation was not. Its check was

    nxt.startswith("/") and not nxt.startswith("//") and ":" not in nxt.split("?")[0]

which ACCEPTS "/\\evil.com" and "/\\/evil.com". Browsers normalise a backslash
to a slash in the authority position, so both navigate off-site: a link that
genuinely lands on the instance host/login and then bounces the signed-in user
to an attacker. Reviewed, merged, and hardened with one shared validator.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from neo.web.routes.auth import safe_next  # noqa: E402


# --- what must be allowed ------------------------------------------------------

@pytest.mark.parametrize("nxt", [
    "/app/",
    "/app/tasks/2531",
    "/api/tasks/2531/attachments/rubric.pdf",
    "/api/tasks/1/attachments/a.pdf?sig=abc&exp=123",
    "/app?x=https://example.com",   # a URL inside the QUERY is not a redirect
    "/app/apps/sample_app#/issues",   # SPA deep link with its hash
    "/app/apps/x#/finding/a:b",     # a ":" in the fragment is the app's route
])
def test_same_origin_paths_are_allowed(nxt):
    assert safe_next(nxt) == nxt


# --- what must be refused ------------------------------------------------------

@pytest.mark.parametrize("nxt", [
    "//evil.com",              # scheme-relative
    "https://evil.com",        # absolute
    "http://evil.com",
    "javascript:alert(1)",     # scheme in the path
    "data:text/html,<script>",
    r"/\evil.com",             # THE BUG: browsers read /\ as //
    r"/\/evil.com",
    r"/app\..\evil.com",       # backslash anywhere is not legitimate here
    "app/tasks/1",             # not rooted
    "",
    None,
])
def test_offsite_and_scheme_targets_are_refused(nxt):
    assert safe_next(nxt) is None


def test_the_original_check_would_have_failed_this():
    """Pins the specific bypass, so a future 'simplification' can't reopen it."""
    def original(nxt: str) -> bool:
        return (nxt.startswith("/") and not nxt.startswith("//")
                and ":" not in nxt.split("?")[0])

    for bypass in (r"/\evil.com", r"/\/evil.com"):
        assert original(bypass) is True, "this is the hole we are closing"
        assert safe_next(bypass) is None, "and it must now be closed"


def test_one_validator_is_used_at_both_sites():
    """Two copies of a security check drift apart; there must be one."""
    src = (_REPO / "neo" / "web" / "routes" / "auth.py").read_text()
    assert src.count("def safe_next(") == 1
    assert src.count("safe_next(") >= 3, "stash site + consume site + the def"
    # The old inline duplicate must be gone from both call sites.
    assert 'not nxt.startswith("//") and ":" not in' not in src
