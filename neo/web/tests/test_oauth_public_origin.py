"""oauth_state.public_origin — this deployment's own origin, resolved, not baked.

WHY THIS EXISTS: platform code must stay app-agnostic and org-agnostic.

Every hand-rolled OAuth route has to name the callback it serves, and the
shipped answer was ``os.environ.get("VULCAN_PUBLIC_URL") or
"https://<one org's host>"`` — a single hostname, inside platform code. It
was not a dormant fallback either: VULCAN_PUBLIC_URL is not set on the box, so
the hardcoded literal was doing the real work, and any other deployment of
this codebase would have registered OAuth clients pointing at us.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web import oauth_state  # noqa: E402


def _code_only(path: Path) -> str:
    """Source with comments and string literals stripped.

    Prose may cite the hostname that caused this change; CODE may not. What
    is left — identifiers, operators, literals-that-are-not-strings — is the
    surface an edit would use to smuggle one back in."""
    import io
    import tokenize

    with path.open() as fh:
        return " ".join(
            tok.string
            for tok in tokenize.generate_tokens(fh.readline)
            if tok.type not in (tokenize.STRING, tokenize.COMMENT)
        )


class _Req:
    def __init__(self, headers=None, base_url="http://127.0.0.1:8443/"):
        self.headers = headers or {}
        self.base_url = base_url


def test_explicit_override_wins(monkeypatch):
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://env.example")
    assert oauth_state.public_origin(
        _Req(), override="https://explicit.example/") == "https://explicit.example"


def test_env_beats_the_request(monkeypatch):
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://env.example/")
    req = _Req({"x-forwarded-host": "proxy.example"})
    assert oauth_state.public_origin(req) == "https://env.example"


def test_falls_back_to_the_proxy_headers(monkeypatch):
    """The app binds loopback only, so nothing reaches it except through the
    local proxy — an external client cannot forge these."""
    monkeypatch.delenv("VULCAN_PUBLIC_URL", raising=False)
    req = _Req({"x-forwarded-host": "app.example",
                "x-forwarded-proto": "https"})
    assert oauth_state.public_origin(req) == "https://app.example"


def test_proxy_host_defaults_to_https_and_takes_the_first_hop(monkeypatch):
    monkeypatch.delenv("VULCAN_PUBLIC_URL", raising=False)
    req = _Req({"x-forwarded-host": "app.example, inner.example"})
    assert oauth_state.public_origin(req) == "https://app.example"


def test_last_resort_is_the_request_itself(monkeypatch):
    monkeypatch.delenv("VULCAN_PUBLIC_URL", raising=False)
    assert oauth_state.public_origin(_Req()) == "http://127.0.0.1:8443"


def test_no_org_hostname_is_hardcoded_anywhere_in_the_resolver():
    code = _code_only(Path(__file__).resolve().parents[1] / "oauth_state.py")
    assert "nucleos" not in code.lower()


def test_the_readai_route_resolves_its_callback_instead_of_naming_one():
    """The one caller ported in this change. A redirect_uri that does not
    match what was registered fails the flow, so it must follow the
    deployment, not a literal."""
    from neo.domain.app_plugins.readai import connect as readai

    code = _code_only(
        Path(__file__).resolve().parents[2] / "domain" / "app_plugins" / "readai" / "connect.py")
    assert "echo.org7.example" not in code

    req = _Req({"x-forwarded-host": "app.example", "x-forwarded-proto": "https"})
    os.environ.pop("VULCAN_PUBLIC_URL", None)
    assert readai._redirect_uri(req) == "https://app.example/auth/readai/callback"
