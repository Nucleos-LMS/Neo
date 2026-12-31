"""reconcile._norm stops early; its keys must equal the whole-body version."""
import random
import sys

from neo.web import reconcile as r


def _whole_body(body):
    s = body or ""
    last = None
    for last in r._SCAFFOLD_MARKER_RE.finditer(s):
        pass
    if last is not None:
        s = s[last.end():]
    s = r._SLACK_MENTION.sub("", s)
    s = r._SLACK_LINK.sub(r"\1", s)
    s = r._SLACK_BARE_LINK.sub("", s)
    return r._ALNUM.sub("", s.lower())[:140]


def test_random_bodies_match_whole_body_version():
    rng = random.Random(4262)
    parts = ["Hello ", "x9", "\n", "**b** ", "<@U123> ", "<https://a.co|Label> ",
             "<https://b.co>", "<", ">", "Latest message from Sam Member:",
             "\u0130", "\u212a", "\u03a3", "\u00e9", "\U0001f600", " " * 300, "-" * 511, "Z" * 139]
    for _ in range(4000):
        body = "".join(rng.choice(parts) for _ in range(rng.randrange(0, 30)))
        assert r._norm(body) == _whole_body(body), repr(body)


def test_every_character_at_a_chunk_edge():
    # Chunking is exact only if lowercasing to [a-z0-9] is context-free.
    chars = [chr(c) for c in range(sys.maxunicode + 1)
             if not 0xD800 <= c <= 0xDFFF and chr(c).lower() != chr(c)]
    for ch in chars:
        for pad in (511, 512):
            body = "-" * pad + ch + "Ab"
            assert r._norm(body) == _whole_body(body), hex(ord(ch))


def test_empty_and_late_text():
    assert r._norm(None) == r._norm("") == ""
    assert r._norm("-" * 5000 + "Tail 1") == "tail1"
