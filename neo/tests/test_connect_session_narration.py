"""The browser stream NARRATES itself to the connect wizard.

``_run_session`` always walked launching -> the human signs in -> verify ->
captured; it just never said so, which is why the surface around it could
only show a spinner or an unexplained browser. These tests cover the two
pieces that turn those beats into words: the classifier that reads what the
page is asking for, and the closure hygiene that makes the narration safe to
add to a function that was never written to be narrated.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path


import pytest  # noqa: E402

pytest.importorskip("fastapi")

from neo.web.routes import browser_session as bs  # noqa: E402

LOGIN = "https://login.salesforce.com/"


def _probe(**kw):
    base = {"url": LOGIN, "host": "login.salesforce.com", "title": "",
            "text": "", "captcha": False}
    base.update(kw)
    return base


def test_a_plain_login_page_is_just_sign_in():
    assert bs._classify_human(_probe(text="Username Password Log In"), LOGIN) == "sign_in"


def test_a_code_prompt_is_named_as_2fa_not_as_a_spinner():
    p = _probe(text="Enter the verification code we sent to your phone")
    assert bs._classify_human(p, LOGIN) == "2fa"


def test_a_challenge_beats_a_verify_wording():
    """A CAPTCHA page usually also says 'verify'. Order matters, so the user
    is told to tap the checkbox rather than hunt for a code that is not
    coming."""
    p = _probe(text="Verify you are human. Please complete the security check.",
               captcha=True)
    assert bs._classify_human(p, LOGIN) == "captcha"


def test_a_hop_to_another_domain_reads_as_sso():
    p = _probe(host="login.microsoftonline.com", text="Pick an account")
    assert bs._classify_human(p, LOGIN) == "sso"


def test_a_subdomain_of_the_login_host_is_not_mistaken_for_sso():
    p = _probe(host="na123.login.salesforce.com", text="Sign in")
    assert bs._classify_human(p, LOGIN) == "sign_in"


def test_every_human_reason_has_copy():
    for reason in ("sign_in", "2fa", "captcha", "sso"):
        assert bs._HUMAN_COPY[reason].format(app="Salesforce")


def _run_session_tree() -> ast.FunctionDef:
    src = Path(bs.__file__).read_text()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_run_session":
            return node
    raise AssertionError("_run_session not found")


def test_the_narration_does_not_shadow_the_name_it_narrates_with():
    """REGRESSION. ``label`` is computed once at the top of
    ``_run_session`` and read by the nested coroutines. A nested function
    that ASSIGNS it makes every read in that function local, so the
    "Checking the {label} session" line raised UnboundLocalError on every
    Save — the capture path, broken by a log line. Nothing nested may
    rebind it.
    """
    outer = _run_session_tree()
    offenders = []
    for inner in ast.walk(outer):
        if inner is outer or not isinstance(
                inner, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(inner):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) \
                    and node.id == "label":
                offenders.append((inner.name, node.lineno))
    assert not offenders, f"nested rebind of 'label' at {offenders}"
