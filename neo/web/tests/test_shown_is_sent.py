"""What a card shows is what goes out: the words, the links, everybody it goes
to, and whose name is on it. Invented mail, nothing leaves the test."""
from types import SimpleNamespace

import time

import pytest

from neo.core import card_view
from neo.domain import draft_send, email_html, ms_graph

META = {"type": "email", "to": ["jo@example.org"], "subject": "Quote", "body": "Hi Jo\n\nSee you."}


def _view(**meta):
    return card_view.view(kind="draft", task_number=1, draft_id="d", meta={**META, **meta})


def _rich(html, body=META["body"], **meta):
    return {"body": body, "body_html": html, "body_html_basis": email_html.fingerprint(body), **meta}


@pytest.mark.parametrize("body, html", [
    ("Hi Jo\n\nSee you.", "<p>Hi <b>Jo</b></p><p>See you.</p>"),
    ("- one\n- two", "<ul><li>one</li><li>two</li></ul>"),
    ("1. one\n2. two", "<ol><li>one</li><li>two</li></ol>"),
    ("It's **good**", "<p>It\u2019s <strong>good</strong></p>"),
    ("[the doc](https://x.example/a)", '<p><a href="https://x.example/a">the doc</a></p>'),
    ("See https://x.example/a.", '<p>See <a href="https://x.example/a">https://x.example/a</a>.</p>'),
    ("the doc (https://x.example/a).", '<p><a href="https://x.example/a">the doc</a>.</p>'),
    ("| a | b |\n|---|---|\n| 1 | 2 |", "<table><tr><th>a</th><th>b</th></tr>"
     "<tr><td>1</td><td>2</td></tr></table>"),
    ("Total 100", '<p style="font-size:12px;color:#333">Total 10<b>0</b></p>'),
    ("Total", '<p style="color:gray">Total</p>'),
    ("Pay https://x.example/a, then [this](https://x.example/b_c)!",
     '<p>Pay <a href="https://x.example/a">https://x.example/a</a>, then '
     '<a href="https://x.example/b_c/">this</a>!</p>'),
    ("Ask [Jo](mailto:jo@example.org)", '<p>Ask <a href="mailto:jo@example.org">Jo</a></p>'),
    ("Balance - 500", "<p>Balance\n-\n500</p>"),
    ("- 500", "<p>- 500</p>"),
    ("See (https://x.example/a), jo@x.example.", '<p>See (<a href="https://x.example/a">https://x.example/a</a>), '
     '<a href="mailto:jo@x.example">jo@x.example</a>.</p>'),
    ("- **Total**: 5", "<p>- <b>Total</b>: 5</p>"),
    ("Pay __five__ *now*", "<p>Pay five now</p>"),
    ("**https://x.example/a**", '<p><b><a href="https://x.example/a">https://x.example/a</a></b></p>'),
    ("Write jo@example.org", '<p>Write <a href="mailto:jo@example.org">jo@example.org</a></p>'),
    ("| Name | Sum |\n|---|---:|\n| Jo | -5 |", '<div style="max-width:600px;color:#222"><table border="1" cellpadding="6"'
     ' style="border-collapse:collapse"><thead><tr><th align="left">Name</th><th>Sum</th></tr></thead><tbody><tr>'
     '<td>Jo</td><td style="text-align:right">-5</td></tr></tbody></table></div>'),
    ("Pay | now", '<table cellspacing="0"><tr><td style="padding:4px 8px;background:#f5f5f5">Pay</td>'
     '<td style="padding:8px">now</td></tr></table>'),
    ("## Plan\n\nHi *Jo*,\n\n* a\n* b", '<h2 style="color:#111;margin:0 0 12px">Plan</h2><p style="line-height:1.5;'
     'font-size:14px">Hi <em>Jo</em>,</p><ul style="padding-left:20px"><li>a</li><li>b</li></ul>'),
])
def test_another_layout_is_the_same_mail(body, html):
    assert email_html.says_the_same(html, body)


@pytest.mark.parametrize("body, html", [
    ("Pay 100", "<p>Pay 1000</p>"),
    *[(f"Net\n- {a}", f"<p>Net</p><ul><li><b>{b}</b></li></ul>") for a, b in (
        ("**EUR 500**", "EUR 500"), ("US$500", "US$500"), ("kr 500", "kr 500"), ("Rs. 500", "Rs. 500"))],
    ("| Pay | |\n| Ann | Bob |", "<table><tr><td>Pay</td><td>Ann</td></tr><tr><td></td><td>Bob</td></tr></table>"),
    ("https://x.example/a_", '<p><a href="https://x.example/a">https://x.example/a</a>_</p>'),
    ("https://x.example/a", '<p><a href="https://x.example/a">https://x.example/A</a></p>'),
    ("Dose < 5", "<p>Dose <u>&lt;</u> 5</p>"),
    ("Dose < 5", '<p>Dose <span style="text-decoration:underline">&lt;</span> 5</p>'),
    ("- 500", "<ul><li>500</li></ul>"), ("- EUR 500", "<ul><li>EUR 500</li></ul>"), ("- 500", "<p>500</p>"),
    ("Thanks", "<ol><li></li><li>Thanks</li></ol>"), ("Hi", "<p>Hi</p><!--[if mso]>Bye<![endif]-->"),
    ("Hi\u202e", "<p>Hi</p>"), ("Hi", "<p>Hi</p><table>Bye<tr><td></td></tr></table>"), ("Hi there", "<p>Hi there"),
    ("Hi", '<p style="background:#fff;background-color:#000">Hi</p>'), ("Hi", '<p title="x">Hi</p>'),
    ("a | b", '<table cellspacing="0"><tr><td>a</td><td>b</td></tr></table>'),
    ("a | b", '<table style="border-collapse:collapse"><tr><td>a</td><td>b</td></tr></table>'),
    # Known to be harmless or not: only plain formatting is sent from Slack.
    ("one\ntwo", "<ol><li>one</li><li>two</li></ol>"),
    ("# Plan\n> so (he said)", "<h2>Plan</h2><blockquote>so (he said)</blockquote>"),
    ("Total", '<table><tr><td style="background:#123456;color:#fff">Total</td></tr></table>'),
    ("Hi", '<div style="color:#fff;background:navy"><p style="color:inherit">Hi</p></div>'),
    ("Total", '<p style="background:lightyellow">Total</p>'),
    ("Total", '<p style="background:#fff none;color:windowtext">Total</p>'),
    ("Total", '<p style="color:auto;background-color:#eee;margin:0 0 12px">Total</p>'),
    ("Pay now", '<table width="100%"><thead><tr><td style="background:#1a73e8 none repeat scroll 0 0;'
     'padding:8px 16px;color:rgb(255, 255, 255);border:1px solid #ccc">Pay</td></tr></thead><tbody>'
     '<tr><td style="line-height:1.5;width:100%">now</td></tr></tbody></table>'),
    ("Pay now", '<div style="width:600px;max-width:100%"><h2 style="font-size:large">Pay</h2><br>now</div>'),
    ("Name Sum\nJo 5\nAll 5", '<div style="max-width:600px"><table><tr>'
     '<th width="120" style="background:#1f3864;color:#fff;padding:8px">Name</th>'
     '<th style="background:#1f3864;color:#fff;width:80px">Sum</th></tr><tr><td>Jo</td><td>5</td></tr>'
     '<tfoot><tr><td>All</td><td>5</td></tr></tfoot></table></div>'),
    ("Pay", '<p><a style="background:#1a73e8;color:#fff">Pay</a></p>'),
    ("Offer\nHi Jo", '<div style="max-width:600px;margin:0 auto"><div style="background:#eee;color:#111;'
     'padding:20px"><h1 style="color:#000">Offer</h1></div><p>Hi Jo</p></div>'),
    ("## Plan\n- a\n- b\n\n> c", "<h2>Plan</h2><p>- a<br>- b</p><blockquote>c</blockquote>"),
    ("a b", '<table cellpadding="0" cellspacing="0"><tr><td style="padding:0 8px">a</td>'
     '<td style="padding:0 8px">b</td></tr></table>'),
    ("a b", '<table align="center" border="1" cellpadding="6" style="border-collapse:collapse"><tr>'
     '<td align="right">a</td><td>b</td></tr></table>'),
    ("a", '<table cellpadding="0" cellspacing="0" width="100%"><tr><td>a</td></tr></table>'),
    ("See nucleos.example/a", '<p>See <a href="https://nucleos.example/a">nucleos.example/a</a></p>'),
    ("A\nHi there", '<h1 style="line-height:1.2">A</h1><p style="line-height:22px">Hi there</p>'),
    ("the 1st", "<p>the 1<sup>st</sup></p>"),
    ("Hi", "<p>Hi</p><p>One more thing</p>"),
    ("Hi, one more thing", "<p>Hi</p>"),
    ("the doc", '<p><a href="https://evil.example/">the doc</a></p>'),
    ("[the doc](https://x.example/a)", '<p><a href="https://evil.example/">the doc</a></p>'),
    ("5 000", "<p>5000</p>"), ("50\n00", "<p>5000</p>"),
    ("Pay (not) now", "<p>Pay not now</p>"),
    ("Pay\n100. Thanks", "<ol><li>Pay</li><li>Thanks</li></ol>"),
    ("A https://x.example/a B https://x.example/b",
     '<a href="https://x.example/b">A</a> <a href="https://x.example/a">B</a>'),
    ("the doc https://x.example/a", "<p>the doc</p>"),
    *[("Hi there", f'<p>Hi <span style="{css}">there</span></p>') for css in (
        "font-size:0", "font-size:1px", "font-size:.2em", "font-size:5%", "color:transparent",
        "color:#fff", "color:rgb(254,254,254)", "color:rgba(0,0,0,0)", "color:#00000000",
        "background:#000;color:#000", "margin-left:-9999px", "line-height:0")],
    ("https://x.example/a", '<p><a href="https://evil.example/">https://x.example/a</a></p>'),
    ("Do not pay", "<p>Do <s>not</s> pay</p>"),
    ("Do not pay", '<p>Do <span style="text-decoration:line-through">not</span> pay</p>'),
    ("105", "<p>10<sup>5</sup></p>"),
    *[("Hi there", f'<p>Hi <span style="color:{c}">there</span></p>') for c in (
        "lightyellow", "beige", "canvas", "somecolour")],
    *[("Hi there", f'<p>Hi <span style="{c}">there</span></p>') for c in (
        "color:lightgray;background:#ddd", "color:white;background:#fff none",
        "color:navy;background:black", "background:none black", "color:lightpink;background:pink",
        "color:#fff;background:somecolour", "background:url(x) #fff",
        "color:white !important;color:black", "color:white ! important;color:black",
        "color:white;color:rgb(0,0 0)", "color:white;background:black foo",
        "color:white;background:/* black */ white", "font-size:1px !important;font-size:14px",
        "color:white;background:linear-gradient(black,black)")],
    ("Hi there", '<p>Hi <span style="color:white" style="color:black">there</span></p>'),
    ("the doc https://x.example/a", '<a href="https://evil.example/" href="https://x.example/a">the doc</a>'),
    ("Hi", '<div style="color:white"><p style="color:black"><div>Hi</div></p></div>'),
    ("Hi", '<div style="font-size:1px"><p style="font-size:14px"><div>Hi</div></p></div>'),
    *[("Hi", f'<div style="{c}">Hi</div>') for c in (
        "color:white;background:black;background:none", "color:white;width:(;background:black",
        "color:white;background:black;background-color:transparent",
        "color:white;background:black;width:1px;white-space:nowrap", "color:white;background:blac\u212a",
        "color:white;background:black !important !important", "margin-left:900px", "line-height:+0",
        "line-height:calc(0px)", "text-decoration:overline line-through", "font-size:smaller;font-size:1em")],
    *[("[Hi](https://x.example/a)", f'<div style="color:white"><a href="https://x.example/a" '
       f'style="color:{c}">Hi</a></div>') for c in ("inherit", "unset", "currentcolor")],
    ("Hi", '<span style="background:black"><div style="color:white">Hi</div></span>'),
    ("Hi", '<table style="background:black;color:white"><caption>Hi</caption><tr><td></td></tr></table>'),
    *[("No\nHi", f'<p>No<br><span style="background:#fff;{c}">Hi</span></p>') for c in (
        "padding:24px 90px 0 0", "padding:0 0 24px", "padding-top:2em", "border:24px solid white",
        "border-top:thick solid white")],
    ("No\nHi", '<p style="line-height:9px">No<br><span style="background:#fff;font-size:60px">Hi</span></p>'),
    ("Hi", '<p style="line-height:8px;font-size:90px;background:black;color:white">Hi</p>'),
    ("Hi", '<p style="line-height:999em">Hi</p>'), ("Hi", '<p style="width:9999px;text-align:right">Hi</p>'),
    ("Hi", '<p style="width:900%;text-align:right">Hi</p>'),
    ("Hi", '<table><tr><td width="9000">Hi</td></tr></table>'),
    ("Hi", '<div style="background:black"><div style="width:2px;color:white">Hi</div></div>'),
    ("Hi", '<table><tr><td style="background:black"><div style="width:2px;color:white">Hi</div></td></tr></table>'),
    ("Pay at https://x.example.com/pay", '<p>Pay at <a href="https://x.example">https://x.example</a>.com/pay</p>'),
    ("Ask jo@x.example.com", '<p>Ask <a href="mailto:jo@x.example">jo@x.example</a>.com</p>'),
    ("Ask jo@x.example", '<p>Ask jo<a href="mailto:@x.example">@x.example</a></p>'),
    ("Ask joe@x.example", '<p>Ask jo<a href="mailto:e@x.example">e@x.example</a></p>'),
    ("Ask joe@x.example", '<p>Ask jo<b><a href="mailto:e@x.example">e@x.example</a></b></p>'),
    ("[https://good.example](https://evil.example)", '<a href="https://evil.example">https://good.example</a>'),
    ("Balance 500", "<p>Balance\n-\n500</p>"), ("Balance\n500", "<p>Balance</p><p>-\n500</p>"),
    ("500", "<p>- &nbsp;500</p>"), ("EUR 500", "<p>- EUR 500</p>"), ("500", '<p>- "500"</p>'),
    ("Balance 500", "<table><tr><td>Balance</td><td><p>-</p></td><td>500</td></tr></table>"),
    ("10 5", '<table cellpadding="0" cellspacing="0"><tr><th>10</th><td>5</td></tr></table>'),
    ("10 5", '<table><tr><td>10</td><td style="padding-left:8px;padding:0">5</td></tr></table>'),
    ("10 5", '<table cellpadding="8"><tr><td><div style="width:12px">10</div></td><td>5</td></tr></table>'),
    ("10 5", '<table cellpadding="8"><tr><td style="max-width:12px">10</td><td>5</td></tr></table>'),
    ("50000", '<div style="width:200px;background:#000;color:#fff;font-size:200px">50000</div>'),
    ("105", '<p>10<span style="font-size:9px;vertical-align:top">5</span></p>'),
    ("[Hi](https://x.example/a)", '<table><tr><td style="background:black;color:white">'
     '<a href="https://x.example/a" style="color:revert">Hi</a></td></tr></table>'),
    ("10\x1f5", "<p>10 5</p>"),
    ("Less 500\nHi", '<p style="line-height:0.95">Less 500<br><span style="background:#fff;padding:5px;'
     'border:5px solid #fff">Hi</span></p>'),
    ("No\nHi", '<p>No<br><span style="border-top:1px solid #000;padding-top:5px">Hi</span></p>'),
    ("Pay 10 5", '<p>Pay 10<span style="font-size:0"> </span>5</p>'),
    ("Nowhere", '<p>Now<span style="padding-left:4px">here</span></p>'),
    ("Nowhere", '<p>Now<span style="margin-left:4px">here</span></p>'),
    *[("10 5", f'<table {t}><tr><td style="{c}">10</td><td style="{c}">5</td></tr></table>') for t, c in (
        ('cellpadding="0" cellspacing="0"', "padding:0"), ('cellspacing="0"', ""), ("", "padding:0"),
        ('style="border-collapse:collapse"', ""), ('cellpadding="9999"', ""))],
    ("| Balance | 500 |", "<table><tr><td>Balance</td><td><p>- 500</p></td></tr></table>"),
    ("500", "<p>&gt; 500</p>"), ("$500", "<p>- $500</p>"), ("500", "<p># 500</p>"),
    ("Ann\nowes Bob", '<table align="right"><tr><td>Ann</td></tr></table><p>owes Bob</p>'),
    ("10 5", "<p>10&#x2028;5</p>"), ("10 5", "<p>10&#x1680;5</p>"),
    ("Hi", '<p style="border-left:9999px solid #fff">Hi</p>'),
    ("Hi", '<div style="background:black;color:white"><table><tr><td>Hi</td></tr></table></div>'),
    ("Pay 105", '<p>Pay 10<span style="vertical-align:super">5</span></p>'),
    ("Refund\ndollars", '<p>Refund</p><ol start="5000"><li>dollars</li></ol>'),
    ("1. a", '<ol start="\u0661"><li>a</li></ol>'), ("10 5", "<p>10\x1f5</p>"), ("10 5", "<p>10\x855</p>"),
    ("Hi", '<table><tr><td rowspan="2">Hi</td></tr></table>'), ("Hi", '<h6 style="font-size:.5em">Hi</h6>'),
    ("[a](https://x.example/a)", '<a href="https://x.example/a\u200b">a</a>'),
    ("y.example/a", '<a href="https://x.example/a">y.example/a</a>'),
    ("Hi", "<small>" * 9 + "Hi" + "</small>" * 9), ("Hi", '<p dir="rtl">Hi</p>'),
    ("Hi", '<table><col style="background:black"><tr><td style="color:white">Hi</td></tr></table>'),
    ("Hi", '<table style="background:black;color:white">Hi<tr><td></td></tr></table>'),
    ("Hi", '<table><tr><td style="background:black"><td style="color:white">Hi</td></td></tr></table>'),
    ("Hi", '<div style="background:navy;color:white"><a href="https://x.example/a">Hi</a></div>'),
    ("a b", "<table><tfoot><tr><td>a</td></tr></tfoot><tr><td>b</td></tr></table>"),
    ("b a", "<table><tr><td>b</td></tr><thead><tr><td>a</td></tr></thead></table>"),
    ("1. a", '<ol type="a"><li>a</li></ol>'), ("1. a", '<ol start="-4"><li>a</li></ol>'),
    ("Write jo@mail.example.com", '<p>Write <a href="mailto:jo@mail.example">jo@mail.example.com</a></p>'),
    ("Write joe@example.com", '<p>Write <a href="mailto:e@example.com">joe@example.com</a></p>'),
    ("Ask [Jo](mailto:jo@example.org)", '<p>Ask <a href="mailto:jo@example.org?bcc=x@example.org">Jo</a></p>'),
    ("[report](https://x.example/a) [invoice](https://x.example/b)",
     '<a href="https://x.example/a"></a><a href="https://x.example/b">report invoice</a>'),
    ("report https://x.example/a", '<p>report <a href="https://x.example/a"></a></p>'),
    ("[the doc](https://x.example/a)", '<p><a href="https://x.example/a_">the doc</a></p>'),
])
def test_another_word_number_or_address_is_not(body, html):
    assert not email_html.says_the_same(html, body)


@pytest.mark.parametrize("html, body", [
    ('<p style="' + "color:red;" * 9000 + "background:blue;" * 9000 + '">Hi</p>', "Hi"),
    ("<p>" * 40000 + "Hi", "Hi"), ("<b>" * 40000 + "Hi" + "</b>" * 40000, "Hi"),
    ('<p style="background:' + "none " * 38000 + 'x">Hi</p>', "Hi"),
    ('<p style="background:' + " " * 190000 + 'x">Hi</p>', "Hi"), ("<p>x</p>", "a." * 45000),
    ("<p>" + " " * 190000 + "5</p>", "5"), ("<p>x</p>", " " * 90000 + "5"),
    ("<p>x</p>", "\n" * 90000 + "5"), ('<a href="https://x.example">https://x.example</a>' * 3500, "x"),
    ("<ul>" + "<li></li>" * 22000 + "</ul>", "Hi"), ("<p>x</p>", "a" + "_" * 90000 + "a"),
    ("<table>" + "<tr></tr>" * 21000 + "</table>", "Hi"), ("<p>x" + "&gt; " * 39000 + "</p>", "x"),
    ("<p>x\n" + "- " * 90000 + "</p>", "x"), ("<p>x</p>", "- " * 45000), ("<p>x</p>", "_a" * 45000),
    ("<p>x</p>", "[" * 90000), ("<p>x</p>", " " * 90000 + "x"), ("<p>x</p>", "\n" * 90000 + "y"),
    ("<p>x</p>", "a" + "*" * 90000 + "a"), ("<p>x</p>", "(" * 90000), ("<p>x</p>", "https://" * 11000),
    ("<p>x</p>", "https://a " * 9000), ("<p>x</p>", "https://a" + ")" * 90000),
    ("<p>x</p>", "|" + "-" * 99900 + "x"), ("<p>x</p>", "|" + "---|" * 24000 + "x"),
    ("<p>x</p>", "|" + "-" * 99900 + "|x"), ("<p>x</p>", ("|" + "-" * 99 + "x\n") * 900),
    ("<p>x</p>", ">" * 90000), ("<p>x" + "y" * 300000 + "</p>", "x")])
def test_a_mail_made_to_be_slow_is_answered_soon(html, body):
    began = time.process_time()
    email_html.says_the_same(html, body)
    assert time.process_time() - began < 2


def test_a_mail_whose_formatted_text_says_something_else_has_no_send_button():
    same = _view(**_rich("<p>Hi Jo</p><p>See you.</p>"))
    assert same["primary"] and "can't be sent from here" not in same["body"]
    other = _view(**_rich("<p>Hi Jo</p><p>Pay the attached.</p>"))
    assert other["primary"] is None and "can't be sent from here" in other["body"]


@pytest.mark.parametrize("meta, said", [
    ({"send_as": "user"}, "your own account"), ({"send_as": "echo"}, card_view._brand()),
    ({"send_via": "google_other"}, "google_other")])
def test_the_card_says_whose_name_is_on_it(meta, said):
    assert said in _view(**meta)["body"]


def test_a_post_says_where_it_goes():
    body = _view(type="teams", subject=None, to=None, channel="19:abc@thread")["body"]
    assert "19:abc@thread" in body


# --- the providers ----------------------------------------------------------------

class Graph:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def __call__(self, *a, **k):
        return self

    def update_draft(self, did, **k):
        if self.fail:
            raise RuntimeError("busy")
        self.calls.append(("update", k))
        self.now = {f"{f}Recipients": [{"emailAddress": {"address": a}} for a in k.get(f) or []]
                    for f in ("to", "cc", "bcc")}

    def _graph_call(self, method, path):
        """What the mailbox says is on the draft after the update."""
        assert method == "GET"
        return {"value": []} if "/attachments" in path else dict(self.now)

    def send_draft(self, did):
        self.calls.append(("send", did))

    def send_mail(self, **k):
        self.calls.append(("mail", k))


@pytest.fixture
def outlook(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "s.db"))
    monkeypatch.setattr(draft_send, "_delegated_token_path", lambda meta: None)

    def go(fail=False, **meta):
        g = Graph(fail)
        monkeypatch.setattr(ms_graph, "GraphClient", g)
        g.go = lambda: draft_send._send_email_reply(
            {**META, "send_as": "user", "_sender_email": "ann@corp.example", **meta})
        return g
    return go


def test_a_draft_that_could_not_be_brought_up_to_date_is_not_sent(outlook):
    g = outlook(fail=True, draft_id="AAMkReal123")
    with pytest.raises(draft_send.DraftSendError, match="nothing was sent"):
        g.go()
    assert g.calls == []


def test_people_taken_off_the_card_are_taken_off_the_draft(outlook):
    g = outlook(draft_id="AAMkReal123", cc=[], bcc=[])
    g.go()
    assert g.calls[0][1]["cc"] == [] and g.calls[0][1]["bcc"] == [] and g.calls[1][0] == "send"
    g = outlook(draft_id="AAMkReal123")             # the card says nothing about them
    g.go()
    assert g.calls[0][1]["cc"] is None and "bcc" not in g.calls[0][1]


def test_a_new_mail_carries_its_bcc(outlook, monkeypatch):
    g = outlook(bcc="bee@example.org")
    g.go()
    assert g.calls[0][0] == "mail" and g.calls[0][1]["bcc"] == ["bee@example.org"]
    monkeypatch.undo()
    sent = []
    me = SimpleNamespace(_graph_call=lambda *a, **k: sent.append((a, k)))
    ms_graph.GraphClient.send_mail(me, to="a@example.org", subject="s", html="h", bcc=["b@example.org"])
    assert "bccRecipients" in repr(sent) and "b@example.org" in repr(sent)


def test_neos_own_mailbox_does_not_drop_a_bcc_silently(outlook):
    g = outlook(send_as="echo", bcc=["bee@example.org"])
    with pytest.raises(draft_send.DraftSendError, match="Bcc"):
        g.go()
    assert g.calls == []


def test_a_gmail_draft_that_cannot_be_read_is_not_sent_without_its_files(monkeypatch):
    svc = SimpleNamespace(users=lambda: pytest.fail("sent"))
    monkeypatch.setattr(draft_send, "_gmail_client", lambda *a, **k: svc, raising=False)
    monkeypatch.setattr(draft_send, "_gmail_service", lambda *a, **k: svc, raising=False)

    def broken(*a):
        raise RuntimeError("busy")
    monkeypatch.setattr(draft_send, "_gmail_fetch_draft", broken)
    with pytest.raises(draft_send.DraftSendError, match="nothing was sent"):
        draft_send._send_gmail({**META, "send_as": "user", "send_via": "google_altpersonal",
                                "draft_id": "r123456", "_sender_email": "ann@corp.example"})


def test_a_gmail_message_carries_its_bcc():
    import base64
    raw = draft_send._gmail_compose(body="b", subject="s", to=["a@example.org"], cc=[],
                                    original=None, bcc=["bee@example.org"])["raw"]
    assert b"Bcc: bee@example.org" in base64.urlsafe_b64decode(raw)


def test_a_mail_that_names_nobody_has_no_send_button():
    """The draft in the mailbox has addresses of its own."""
    view = _view(to=None, draft_id="AAMkReal123")
    assert view["primary"] is None and "who it goes to" in view["body"]
