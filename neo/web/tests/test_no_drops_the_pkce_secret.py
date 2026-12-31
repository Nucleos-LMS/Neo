"""The question before connecting and PKCE together, through the whole app:
No drops the one-time secret, Yes uses it."""
import pytest
from neo.web.tests.test_native_return import ADMIN, _jar, acme, app  # noqa: F401
from neo.web.tests.test_connect_confirm import _go, _press
from neo.web import oauth_state
from urllib.parse import parse_qs, urlparse
from neo.domain.app_plugins.salesforce import connect as salesforce


@pytest.mark.parametrize("slug", ["salesforce", "readai"])
def test_no_drops_the_verifier_and_yes_uses_it(app, acme, monkeypatch, slug):
    got = []
    monkeypatch.setattr(salesforce, "_exchange_code", lambda cfg, code, verifier: got.append(verifier) or {})
    monkeypatch.setattr(salesforce, "_load_client", lambda: {"client_id": "cid", "client_secret": "x", "redirect_uri": "https://neo.example.test/auth/salesforce/callback"})
    c = _jar(app, ADMIN)
    def held(url):
        s = parse_qs(urlparse(url).query)["state"][0]
        return oauth_state._pkce_store(type("R", (), {"app": app}))._get(f"_pkce_{slug}_{s}")
    url = _go(c, slug); page = c.get(url)
    assert held(url) and got == []
    _press(c, page, "no")
    assert held(url) is None and got == []
    if slug == "salesforce":
        url = _go(c, slug); _press(c, c.get(url))
        assert len(got) == 1 and len(got[0]) >= 43
