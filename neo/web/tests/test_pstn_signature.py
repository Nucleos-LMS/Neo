"""The phone route checks Twilio's signature itself, with no ``twilio`` package.

The web app's environment does not carry that package (only the phone agent's
does), so a check that imported it refused every call. These tests hide the
package, so they fail if the route ever needs it again. Where the package is
installed, the last test compares the two on many invented requests.

Every token, number and address here is invented.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import random
import sys

import pytest

from neo.web.routes import pstn

TOKEN = "fake-twilio-auth-token"
URL = "https://voice.example.test/twilio/voice"
PARAMS = {"CallSid": "CA" + "a" * 32, "From": "+14135550100", "To": "+12015550142"}


class Multi:
    """The two multi-value forms the package accepts: getall and getlist."""

    def __init__(self, pairs, method):
        self.pairs = pairs
        setattr(self, method, lambda k: [v for n, v in pairs if n == k])

    def __iter__(self):
        return iter([k for k, _ in self.pairs])

    def __len__(self):
        return len(self.pairs)


def sign(text, token=TOKEN):
    return base64.b64encode(
        hmac.new(token.encode(), text.encode(), hashlib.sha1).digest()).decode()


def joined(params):
    return "".join(k + params[k] for k in sorted(params))


@pytest.fixture
def no_package(monkeypatch):
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", TOKEN)
    monkeypatch.setitem(sys.modules, "twilio", None)
    monkeypatch.setitem(sys.modules, "twilio.request_validator", None)


def test_a_signature_made_by_twilios_own_package(no_package, monkeypatch):
    """Expected value computed once with twilio 9.14's RequestValidator."""
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "12345")
    params = {"CallSid": "CA1234567890ABCDE", "Caller": "+14155550100",
              "Digits": "1234", "From": "+14155550100", "To": "+12015550142"}
    url = "https://phone.example.test/myapp?foo=1&bar=2"
    assert pstn._signature_ok(url, params, "gsaGaXRvVGYgNHUcbPTc1Nb/eks=") is True


def test_good_signature_accepted_without_the_package(no_package):
    assert pstn._signature_ok(URL, PARAMS, sign(URL + joined(PARAMS))) is True


@pytest.mark.parametrize("asked,signed", [
    ("https://a.example.test/x?q=1", "https://a.example.test:443/x?q=1"),
    ("https://a.example.test:443/x", "https://a.example.test/x"),
    ("https://a.example.test:8443/x", "https://a.example.test/x"),
    ("http://a.example.test/x", "http://a.example.test:80/x"),
])
def test_signed_with_or_without_the_port(no_package, asked, signed):
    assert pstn._signature_ok(asked, PARAMS, sign(signed + joined(PARAMS))) is True


@pytest.mark.parametrize("method", ["getall", "getlist"])
def test_repeated_keys_count_each_different_value_once_in_order(no_package, method):
    params = Multi([("B", "2"), ("A", "z"), ("A", "b"), ("A", "z")], method)
    assert pstn._signature_ok(URL, params, sign(URL + "AbAzB2")) is True
    assert pstn._signature_ok(URL, params, sign(URL + "AzAbAzB2")) is False


def test_bad_missing_or_altered_is_refused(no_package, monkeypatch):
    good = sign(URL + joined(PARAMS))
    for sig in ("", None, "x", good[:-1], good + "=", good + "\n", " " + good,
                good.swapcase(), "é" * len(good), "\ud800",
                sign(URL + joined(PARAMS), "another-token")):
        assert pstn._signature_ok(URL, PARAMS, sig) is False, repr(sig)
    for changed in ({**PARAMS, "From": "+14135550199"}, {**PARAMS, "Extra": "1"},
                    {k: v for k, v in PARAMS.items() if k != "To"}, {}):
        assert pstn._signature_ok(URL, changed, good) is False, changed
    for url in ("", URL + "?a=1", URL + "/", URL.replace("https", "http"),
                "https://other.example.test/twilio/voice",
                "https://voice.example.test:notaport/twilio/voice"):
        assert pstn._signature_ok(url, PARAMS, good) is False, url
    for token in ("", "   ", None):
        if token is None:
            monkeypatch.delenv("TWILIO_AUTH_TOKEN")
        else:
            monkeypatch.setenv("TWILIO_AUTH_TOKEN", token)
        assert pstn._signature_ok(URL, PARAMS, good) is False
        assert pstn._signature_ok(URL, PARAMS, sign(URL + joined(PARAMS), token or "")) is False


def test_same_answers_as_the_real_package(monkeypatch):
    RequestValidator = pytest.importorskip("twilio.request_validator").RequestValidator
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", TOKEN)
    real, rnd = RequestValidator(TOKEN), random.Random(3695)

    def reference(url, params, sig):
        try:
            return bool(real.validate(url, params, sig))
        except Exception:  # noqa: BLE001 — the route refuses when it raises
            return False

    chars = "abzAZ019 +&=%/:?#é漢\U0001f600\n"
    word = lambda n=8: "".join(rnd.choice(chars) for _ in range(rnd.randint(0, n)))  # noqa: E731
    hosts = ["a.example.test", "A.Example.TEST", "u:p@a.example.test", "[2001:db8::1]", "192.0.2.7"]
    ports = ["", "", ":443", ":80", ":8443", ":0", ":", ":99999", ":x"]
    tails = ["", "/", "/v", "/v?a=1&b=2", "/v?", "/v#f", "/v;p?q=%20", "/v?bodySHA256=00"]
    seen = {True: 0, False: 0}
    for i in range(20000):
        url = (rnd.choice(["https", "http", "HTTPS", "wss"]) + "://" + rnd.choice(hosts)
               + rnd.choice(ports) + rnd.choice(tails))
        pairs = [(word(3), word()) for _ in range(rnd.randint(0, 6))]
        if pairs and rnd.random() < 0.5:
            pairs.append((rnd.choice(pairs)[0], word()))
        kind = rnd.choice(["dict", "getall", "getlist"])
        params = dict(pairs) if kind == "dict" else Multi(pairs, kind)
        try:
            from urllib.parse import urlparse

            from twilio.request_validator import add_port, remove_port
            shape = rnd.choice([lambda u: u, lambda u: add_port(urlparse(u)),
                                lambda u: remove_port(urlparse(u))])
            sig = real.compute_signature(shape(url), params)
        except ValueError:  # an address with a broken port
            sig = real.compute_signature(url, params)
        change = rnd.randrange(6)
        if change == 0:
            sig = sig[:-2] + rnd.choice("ABab") + "="
        elif change == 1:
            url += rnd.choice(["x", "?", "/", "&c=3"])
        elif change == 2:
            sig = rnd.choice(["", sig.lower(), sig + " ", "é" + sig[1:]])
        want = reference(url, params, sig)
        assert pstn._signature_ok(url, params, sig) is want, (i, url, pairs, kind, sig)
        seen[want] += 1
    assert min(seen.values()) > 3000, seen
