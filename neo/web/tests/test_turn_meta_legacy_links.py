"""A reply that names the instance's OLD (legacy) hostname is rewritten to the
public base URL before any surface shows or sends it ("why do these open on
echo still?"). Every surface (web, Slack, Teams, email, session worker) cleans
replies through turn_meta.extract, so that is where it happens. Hosts are
fixtures (example.org), never a real deployment's."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.core import public_urls as pu  # noqa: E402
from neo.web import turn_meta  # noqa: E402


@pytest.fixture
def hosts(monkeypatch):
    state = {"base": "https://new.example.org", "legacy": ["old.example.org"]}
    monkeypatch.setattr(pu, "base_url", lambda: state["base"])
    monkeypatch.setattr(pu, "legacy_hosts", lambda: list(state["legacy"]))
    return state


def test_canonical_links_rewrites_legacy_urls(hosts):
    text = ("Preview: https://old.example.org/static/site/a.html?v=1 and "
            "[the file](https://old.example.org/api/tasks/7/attachments/r.pdf). "
            "Also <https://OLD.example.org/app/tasks/7>.")
    out = pu.canonical_links(text)
    assert "old.example.org" not in out.lower()
    assert "https://new.example.org/static/site/a.html?v=1" in out
    assert "(https://new.example.org/api/tasks/7/attachments/r.pdf)" in out
    assert "<https://new.example.org/app/tasks/7>" in out


def test_canonical_links_leaves_other_hosts_alone(hosts):
    text = ("https://my-app.apps.old.example.org/ https://old.example.org.evil.example/x "
            "https://www.example.com/static/a.html old.example.org/no-scheme "
            "https://notold.example.org/x mail@old.example.org")
    assert pu.canonical_links(text) == text


def test_bare_host_and_port_variants(hosts):
    assert pu.canonical_links("go to https://old.example.org.") == "go to https://new.example.org."
    assert pu.canonical_links("http://old.example.org/x") == "https://new.example.org/x"
    assert pu.canonical_links("https://old.example.org:443/x") == "https://new.example.org/x"


def test_unconfigured_is_a_no_op(hosts):
    hosts["base"] = ""
    assert pu.canonical_links("https://old.example.org/x") == "https://old.example.org/x"
    hosts["base"], hosts["legacy"] = "https://new.example.org", []
    assert pu.canonical_links("https://old.example.org/x") == "https://old.example.org/x"


def test_extract_applies_it_to_every_surface(hosts):
    reply = ("Here it is: https://old.example.org/static/p.html\n\n"
             "[TOOLS: slack]\n[SUMMARY: Preview page]\n[TITLE: Preview Page]")
    clean, tools, summary, title = turn_meta.extract(reply)
    assert clean.strip() == "Here it is: https://new.example.org/static/p.html"
    assert tools == ["slack"] and title == "Preview Page"


def test_extract_never_raises_when_settings_break(monkeypatch):
    def boom():
        raise RuntimeError("settings unavailable")
    monkeypatch.setattr(pu, "legacy_hosts", boom)
    assert turn_meta.extract("https://old.example.org/x")[0] == "https://old.example.org/x"
