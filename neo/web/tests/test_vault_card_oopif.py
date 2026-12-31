"""vault_card_fill reaches a Stripe-style CROSS-ORIGIN iframe.

Without that, a card fill on a checkout page ends in ``unreachable_frame``
(b.stripecdn.com, m.stripe.network) when the "Card" row lives inside the
Stripe iframe. This
end-to-end test serves a checkout page from ``localhost:<A>`` that embeds a
card iframe from ``127.0.0.1:<B>``: different SITES, so Chromium puts the
iframe in its own process (an OOPIF). The card form inside it is collapsed
behind a "Card" accordion button, next to a "Pay" button, and the parent has
a "Subscribe" button plus a hidden controller iframe.

Asserted: number / exp / cvc / zip are filled, ``unreachable`` is empty, the
Pay and Subscribe buttons were NEVER pressed, and the same fill also works
through the raw CDP path alone (Playwright's frame tree withheld), which is
the desktop-bridge fallback. Test card values only (4242...).
"""
from __future__ import annotations

import asyncio
import functools
import http.server
import socket
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

pw_api = pytest.importorskip("playwright.async_api")

from neo.web import vault_card  # noqa: E402

ENTRY = {"kind": "card", "card_number": "4242 4242 4242 4242", "exp_month": "7",
         "exp_year": "2031", "cvv": "123", "cardholder": "Test Person",
         "billing_zip": "94107"}

ELEMENTS = """<!doctype html><html><body>
<div id="acc">
  <button type="button" id="paypal-row">PayPal</button>
  <button type="button" id="card-row" aria-expanded="false">Card</button>
</div>
<div id="form" style="display:none">
  <input name="cardnumber" autocomplete="cc-number" placeholder="1234 1234 1234 1234">
  <input name="exp-date" autocomplete="cc-exp" placeholder="MM / YY">
  <input name="cvc" autocomplete="cc-csc" placeholder="CVC">
  <input name="postal" autocomplete="postal-code" placeholder="ZIP">
</div>
<button type="button" id="pay" onclick="window.paid = true">Pay</button>
<script>
  window.paid = false;
  document.getElementById('card-row').onclick = function () {
    document.getElementById('form').style.display = 'block';
    this.setAttribute('aria-expanded', 'true');
  };
</script>
</body></html>"""

CONTROLLER = "<!doctype html><html><body><script>window.c=1</script></body></html>"

CHECKOUT = """<!doctype html><html><body>
<h1>Upgrade</h1>
<iframe name="__privateStripeFrame1" title="Secure payment input frame"
        src="http://127.0.0.1:{b}/elements.html" style="width:420px;height:260px;border:0"></iframe>
<iframe name="__privateStripeController" title="Stripe controller"
        src="http://127.0.0.1:{b}/controller.html" style="width:0;height:0;border:0;display:none"></iframe>
<button id="subscribe" onclick="window.subscribed = true">Subscribe</button>
<script>window.subscribed = false;</script>
</body></html>"""


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):  # noqa: D401
        pass


def _serve(directory: Path, host: str, port: int):
    h = functools.partial(_Quiet, directory=str(directory))
    srv = http.server.ThreadingHTTPServer((host, port), h)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture()
def sites(tmp_path):
    a_dir, b_dir = tmp_path / "a", tmp_path / "b"
    a_dir.mkdir()
    b_dir.mkdir()
    pa, pb = _free_port(), _free_port()
    (b_dir / "elements.html").write_text(ELEMENTS)
    (b_dir / "controller.html").write_text(CONTROLLER)
    (a_dir / "checkout.html").write_text(CHECKOUT.replace("{b}", str(pb)))
    sa = _serve(a_dir, "127.0.0.1", pa)
    sb = _serve(b_dir, "127.0.0.1", pb)
    try:
        # localhost vs 127.0.0.1: cross-SITE, so the iframe is an OOPIF.
        yield f"http://localhost:{pa}/checkout.html"
    finally:
        sa.shutdown()
        sb.shutdown()


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


async def _with_page(url, body):
    async with pw_api.async_playwright() as pw:
        try:
            # Force real OOPIFs (Playwright may relax site isolation by default).
            browser = await pw.chromium.launch(
                headless=True, args=["--site-per-process", "--enable-features=SitePerProcess"],
                ignore_default_args=["--disable-site-isolation-trials"])
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no chromium: {e}")
        try:
            page = await browser.new_page()
            await page.goto(url)
            await page.wait_for_timeout(500)
            return await body(page)
        finally:
            await browser.close()


def _card_frame(page):
    return next(f for f in page.frames if f.url.endswith("/elements.html"))


async def _is_oopif(page) -> bool:
    cdp = await page.context.new_cdp_session(page)
    try:
        tree = await cdp.send("Page.getFrameTree")
    finally:
        await cdp.detach()

    def urls(node):
        out = [node["frame"].get("url", "")]
        for c in node.get("childFrames") or []:
            out += urls(c)
        return out
    # An OOPIF does not appear in the PAGE target's own frame tree.
    return not any(u.endswith("/elements.html") for u in urls(tree["frameTree"]))


async def _values(page) -> dict:
    fr = _card_frame(page)
    return await fr.evaluate("""() => ({
        number: document.querySelector('[name=cardnumber]').value,
        exp: document.querySelector('[name="exp-date"]').value,
        cvc: document.querySelector('[name=cvc]').value,
        zip: document.querySelector('[name=postal]').value,
        paid: window.paid})""")


def test_the_card_iframe_really_is_cross_origin(sites):
    assert _run(_with_page(sites, _is_oopif)) is True


def test_fill_reaches_the_cross_origin_card_iframe_and_never_pays(sites):
    async def body(page):
        res = await vault_card.fill(page, dict(ENTRY))
        vals = await _values(page)
        subscribed = await page.evaluate("window.subscribed")
        return res, vals, subscribed
    res, vals, subscribed = _run(_with_page(sites, body))
    assert res["ok"] is True, res
    assert res["filled"]["number"] and res["filled"]["exp"] and res["filled"]["cvc"] \
        and res["filled"]["zip"], res
    assert res["unreachable"] == [], res
    assert vals["number"].replace(" ", "") == "4242424242424242"
    assert vals["exp"] == "07/31" and vals["cvc"] == "123" and vals["zip"] == "94107"
    assert vals["paid"] is False and subscribed is False
    # booleans only: no value of the card anywhere in the answer
    flat = repr(res)
    for secret in ("4242", "123", "07/31", "94107"):
        assert secret not in flat


def test_cdp_path_alone_fills_the_oopif(sites, monkeypatch):
    """The desktop-bridge fallback: Playwright's frame tree withheld (only
    the main frame), so the iframe is reached ONLY via Target.setAutoAttach
    + Runtime.evaluate + Input.insertText — including expanding "Card"."""
    real_frames = vault_card._frames
    monkeypatch.setattr(vault_card, "_frames",
                        lambda page: real_frames(page)[:1])

    async def body(page):
        res = await vault_card.fill(page, dict(ENTRY))
        return res, await _values(page), await page.evaluate("window.subscribed")
    res, vals, subscribed = _run(_with_page(sites, body))
    assert res["ok"] is True and res.get("via") == "cdp", res
    assert res["filled"]["number"] and res["filled"]["exp"] and res["filled"]["cvc"] \
        and res["filled"]["zip"], res
    assert res["unreachable"] == []
    assert vals["number"].replace(" ", "") == "4242424242424242"
    assert vals["cvc"] == "123" and vals["zip"] == "94107"
    assert vals["paid"] is False and subscribed is False


def test_without_any_frame_access_it_reports_the_host_not_a_fill(sites, monkeypatch):
    real_frames = vault_card._frames
    monkeypatch.setattr(vault_card, "_frames", lambda page: real_frames(page)[:1])

    async def no_cdp(page):
        return None
    monkeypatch.setattr(vault_card, "_open_cdp", no_cdp)

    async def body(page):
        return await vault_card.fill(page, dict(ENTRY))
    res = _run(_with_page(sites, body))
    assert res["ok"] is False and res["error"] == "unreachable_frame"
    assert res["unreachable"] == ["127.0.0.1"]


@pytest.mark.parametrize("label,ok", [
    ("Card", True), ("Credit card", True), ("Credit or debit card", True),
    ("  card  ", True), ("Debit card", True), ("Add payment method", True),
    ("Pay", False), ("Pay with card", False), ("Subscribe", False),
    ("Buy now", False), ("Place order", False), ("Confirm card", False),
    ("Continue with card", False), ("Checkout", False), ("", False),
    ("Card ending 4242", False),
])
def test_only_exact_card_reveal_labels_are_ever_clicked(label, ok):
    assert vault_card._is_expander_text(label) is ok


# ---------------------------------------------------------------------------
# Stripe Payment Element nested two frames deep.
#
# The shell iframe (site B) ANSWERS the frame walk but holds no inputs; the
# real fields sit in a NESTED iframe on a third site (C), and use Stripe's
# bare names (number / expiry / cvc / postalCode, ids Field-numberInput...).
# vault_card_fill returned no_field because answering frames count as reached,
# so the CDP fallback never ran.

NESTED_SHELL = """<!doctype html><html><body>
<div>Payment</div>
<iframe name="inner" src="http://{c}/fields.html" style="width:400px;height:200px;border:0"></iframe>
</body></html>"""

STRIPE_FIELDS = """<!doctype html><html><body>
<label for="Field-numberInput">Card number</label>
<input id="Field-numberInput" name="number" autocomplete="cc-number" placeholder="1234 1234 1234 1234">
<input id="Field-expiryInput" name="expiry" autocomplete="cc-exp" placeholder="MM / YY">
<input id="Field-cvcInput" name="cvc" autocomplete="cc-csc" placeholder="CVC">
<input id="Field-postalCodeInput" name="postalCode" autocomplete="postal-code" placeholder="12345">
</body></html>"""

CHECKOUT_NESTED = """<!doctype html><html><body>
<h1>Update payment</h1>
<iframe name="__privateStripeFrame2" title="Secure payment input frame"
        src="http://127.0.0.1:{b}/shell.html" style="width:420px;height:260px;border:0"></iframe>
<button id="subscribe" onclick="window.subscribed = true">Update</button>
<script>window.subscribed = false;</script>
</body></html>"""

# Below the fold, and the fields only render once the iframe is scrolled in.
LAZY_SHELL = """<!doctype html><html><body>
<div id="host"></div>
<script>
  new IntersectionObserver((es) => { es.forEach((e) => { if (e.isIntersecting && !window.built) {
    window.built = true;
    document.getElementById('host').innerHTML =
      '<input name="cardnumber" autocomplete="cc-number"><input name="exp-date" autocomplete="cc-exp">' +
      '<input name="cvc" autocomplete="cc-csc">';
  } }); }, {threshold: 0.5}).observe(document.body);
</script>
</body></html>"""

CHECKOUT_LAZY = """<!doctype html><html><body>
<div style="height:2400px">address form here</div>
<iframe name="__privateStripeFrame3" title="Secure payment input frame"
        src="http://127.0.0.1:{b}/lazy.html" style="width:420px;height:160px;border:0"></iframe>
</body></html>"""


@pytest.fixture()
def nested_site(tmp_path):
    a_dir, b_dir, c_dir = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    for d in (a_dir, b_dir, c_dir):
        d.mkdir()
    pa, pb, pc = _free_port(), _free_port(), _free_port()
    (c_dir / "fields.html").write_text(STRIPE_FIELDS)
    (b_dir / "shell.html").write_text(NESTED_SHELL.replace("{c}", f"127.0.0.2:{pc}"))
    (b_dir / "lazy.html").write_text(LAZY_SHELL)
    (a_dir / "checkout.html").write_text(CHECKOUT_NESTED.replace("{b}", str(pb)))
    (a_dir / "lazy.html").write_text(CHECKOUT_LAZY.replace("{b}", str(pb)))
    sa = _serve(a_dir, "127.0.0.1", pa)
    sb = _serve(b_dir, "127.0.0.1", pb)
    sc = _serve(c_dir, "127.0.0.2", pc)
    try:
        yield {"nested": f"http://localhost:{pa}/checkout.html",
               "lazy": f"http://localhost:{pa}/lazy.html"}
    finally:
        for x in (sa, sb, sc):
            x.shutdown()


async def _nested_values(page) -> dict:
    fr = next(f for f in page.frames if f.url.endswith("/fields.html"))
    return await fr.evaluate("""() => ({
        number: document.getElementById('Field-numberInput').value,
        exp: document.getElementById('Field-expiryInput').value,
        cvc: document.getElementById('Field-cvcInput').value,
        zip: document.getElementById('Field-postalCodeInput').value})""")


def test_nested_oopif_fields_fill_when_the_shell_frame_answers(nested_site, monkeypatch):
    """The shell frame answers the walk (so it is NOT 'unreachable') but the
    inputs live in a nested OOPIF the runtime's frame tree does not expose.
    Before the fix: error no_field. After: the CDP path walks into the nested
    target and fills it."""
    real_frames = vault_card._frames
    monkeypatch.setattr(vault_card, "_frames", lambda page: real_frames(page)[:2])

    async def body(page):
        await page.wait_for_timeout(500)
        res = await vault_card.fill(page, dict(ENTRY))
        vals = await _nested_values(page)
        return res, vals, await page.evaluate("window.subscribed")
    res, vals, subscribed = _run(_with_page(nested_site["nested"], body))
    assert res["ok"] is True and res.get("via") == "cdp", res
    assert res["filled"]["number"] and res["filled"]["exp"] and res["filled"]["cvc"], res
    assert vals["number"].replace(" ", "") == "4242424242424242"
    assert vals["exp"].replace(" ", "") == "07/31" and vals["cvc"] == "123"
    assert subscribed is False
    for secret in ("4242", "123", "07/31"):
        assert secret not in repr(res)


def test_nested_oopif_fields_fill_through_the_normal_frame_walk(nested_site):
    """Stripe's bare names (number/expiry/cvc/postalCode) are recognised."""
    async def body(page):
        await page.wait_for_timeout(500)
        res = await vault_card.fill(page, dict(ENTRY))
        return res, await _nested_values(page)
    res, vals = _run(_with_page(nested_site["nested"], body))
    assert res["ok"] is True and res["filled"]["number"] and res["filled"]["exp"] \
        and res["filled"]["cvc"], res
    assert vals["number"].replace(" ", "") == "4242424242424242" and vals["cvc"] == "123"


def test_lazy_payment_iframe_below_the_fold_is_scrolled_into_view(nested_site):
    """Fields only render once the Payment Element iframe is scrolled into
    view. Before the fix the first scan saw an empty frame: no_field."""
    async def body(page):
        await page.wait_for_timeout(500)
        res = await vault_card.fill(page, dict(ENTRY))
        fr = next(f for f in page.frames if f.url.startswith("http://127.0.0.1") and f.url.endswith("/lazy.html"))
        n = await fr.evaluate("document.querySelector('[name=cardnumber]') && "
                              "document.querySelector('[name=cardnumber]').value")
        return res, n
    res, n = _run(_with_page(nested_site["lazy"], body))
    assert res["ok"] is True and res["filled"]["number"], res
    assert (n or "").replace(" ", "") == "4242424242424242"


def test_cdp_runs_whenever_no_number_was_filled(monkeypatch):
    """Unit: an answering frame with no fields no longer suppresses cdp_fill."""
    calls = []

    async def fake_scan(page):
        return {"has": False, "fields": [], "unreachable": [], "frames": []}

    async def fake_cdp(page, vals):
        calls.append(1)
        return {"filled": {"number": True}, "reached": [], "via": "cdp"}

    async def noop(*a, **k):
        return 0
    monkeypatch.setattr(vault_card, "scan", fake_scan)
    monkeypatch.setattr(vault_card, "cdp_fill", fake_cdp)
    monkeypatch.setattr(vault_card, "_reveal_payment_frames", noop)

    async def no_expand(page):
        return False
    monkeypatch.setattr(vault_card, "_expand_card_form", no_expand)
    res = _run(vault_card.fill(object(), dict(ENTRY)))
    assert calls == [1] and res["ok"] is True and res["via"] == "cdp"
