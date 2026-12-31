"""neo/domain/mail.py — the provider-neutral mail interface.

Apps such as Microsoft and Google plug into one mail interface, and the mail
features require a connected mail account.

Pins the three things that make it a capability rather than a wrapper:
  * providers are DISCOVERED by asking apps what they provide, so a row
    becoming an org_apps record changes nothing here;
  * a person only ever gets their OWN mailbox — a borrowed or org grant is
    refused, not quietly used (otherwise a teammate's reply would be
    drafted in the wrong mailbox, because the default client is the org's);
  * "no mail account" is a typed, actionable outcome, because mail features
    genuinely require one.
"""
import os
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.domain import mail  # noqa: E402
from neo.domain import mail_adapters  # noqa: E402


class _Grant:
    def __init__(self, source, token_path="/tmp/tok.json"):
        self.source = source
        self.token_path = Path(token_path) if token_path else None
        self.requires_approval = False

    @property
    def available(self):
        return self.token_path is not None and not self.requires_approval


def _install_fake_connections(monkeypatch, mod):
    # ``from neo.core import connections`` resolves through the ATTRIBUTE on
    # the neo.core package once any earlier test imported the real module
    # (test_grants_borrow does), so patching sys.modules alone is not enough.
    monkeypatch.setitem(sys.modules, "neo.core.connections", mod)
    import neo.core
    monkeypatch.setattr(neo.core, "connections", mod, raising=False)


def _fake_connections(monkeypatch, answers):
    mod = types.SimpleNamespace(
        credentials_for=lambda person, slug, **kw: answers[slug])
    _install_fake_connections(monkeypatch, mod)
    return mod


# ---- the declaration vocabulary -----------------------------------------

@pytest.mark.parametrize("provides,expected", [
    (("mail:microsoft_graph",), "microsoft_graph"),
    (("mail:gmail",), "gmail"),
    (("calendar:microsoft_graph", "mail:gmail"), "gmail"),
    ((), None),
    (("mail",), None),                       # no protocol -> not trusted
    (("mail:carrier_pigeon",), None),        # unknown protocol -> ignored
    (("files:gmail",), None),                # wrong capability
])
def test_a_declaration_must_say_capability_and_protocol(provides, expected):
    assert mail._protocol_of(provides) == expected


def test_microsoft_is_discovered_from_the_registry_not_named_here():
    """The interface must not contain a list of vendors."""
    assert "ms_graph" in mail.providers()
    src = (Path(__file__).resolve().parents[3] / "neo" / "domain" / "mail.py").read_text()
    import io
    import tokenize
    code = " ".join(
        t.string for t in tokenize.generate_tokens(io.StringIO(src).readline)
        if t.type not in (tokenize.STRING, tokenize.COMMENT))
    assert "ms_graph" not in code and "google" not in code.lower()


def test_records_can_provide_mail_without_a_commit(monkeypatch):
    """The migration's whole point: a provider that is DATA still registers."""
    from neo.domain import org_apps

    monkeypatch.setattr(org_apps, "list_specs", lambda: [
        {"slug": "acme_mail", "provides": ["mail:gmail"]},
        {"slug": "not_mail", "provides": ["files:gmail"]},
    ])
    found = dict(mail._declared_providers())
    assert found["acme_mail"] == "gmail"
    assert "not_mail" not in found


# ---- whose mailbox -------------------------------------------------------

def test_a_person_gets_their_own_mailbox(monkeypatch):
    _fake_connections(monkeypatch, {"ms_graph": _Grant("own")})
    acct = mail.for_user("alex@example.com")
    assert isinstance(acct, mail_adapters.MicrosoftGraphMail)
    assert acct.slug == "ms_graph"
    assert acct.address == "alex@example.com"


def test_a_borrowed_mailbox_is_refused_not_downgraded(monkeypatch):
    """A teammate's reply is never drafted with the default client. An org-level grant is available — and still refused."""
    _fake_connections(monkeypatch, {"ms_graph": _Grant("org")})
    with pytest.raises(mail.NoMailAccount):
        mail.for_user("grayson.example@example.com")


def test_no_account_names_what_to_connect(monkeypatch):
    _fake_connections(monkeypatch, {"ms_graph": _Grant("none", token_path=None)})
    with pytest.raises(mail.NoMailAccount) as e:
        mail.for_user("newhire@example.com")
    assert "ms_graph" in e.value.connect_slugs
    assert "ms_graph" in str(e.value), "the message must carry the fix"


def test_has_account_is_the_installability_check(monkeypatch):
    _fake_connections(monkeypatch, {"ms_graph": _Grant("own")})
    assert mail.has_account("alex@example.com") is True
    _fake_connections(monkeypatch, {"ms_graph": _Grant("none", token_path=None)})
    assert mail.has_account("alex@example.com") is False


def test_one_broken_provider_does_not_hide_the_rest(monkeypatch):
    def boom(person, slug, **kw):
        if slug == "ms_graph":
            raise RuntimeError("token store on fire")
        return _Grant("own")

    monkeypatch.setattr(mail, "_declared_providers",
                        lambda: [("ms_graph", "microsoft_graph"),
                                 ("acme_mail", "gmail")])
    _install_fake_connections(
        monkeypatch, types.SimpleNamespace(credentials_for=boom))
    assert mail.for_user("x@y.com").slug == "acme_mail"


def test_an_org_mailbox_must_be_asked_for_by_name(monkeypatch):
    """echo@ sending as itself is legitimate — but never what you get when
    you asked for a person's mailbox and they had none."""
    monkeypatch.setattr(mail, "_declared_providers",
                        lambda: [("ms_graph", "microsoft_graph")])
    asked = []

    def fake_credentials_for(p, s, **kw):
        asked.append(p)
        return _Grant("org")

    _install_fake_connections(
        monkeypatch, types.SimpleNamespace(
            credentials_for=fake_credentials_for,
            AUTOMATION_PRINCIPAL=lambda: "automation@example.com"))
    assert mail.for_org("ms_graph").slug == "ms_graph"
    # The org mailbox is asked for under the NAMED automation principal, never
    # None (None now means nobody and gets nothing).
    assert asked == ["automation@example.com"]
    with pytest.raises(mail.NoMailAccount):
        mail.for_org("nope")


# ---- the interface contract ---------------------------------------------

def test_an_unsupported_operation_says_so_instead_of_returning_nothing():
    acct = mail.MailAccount(slug="x", address="a@b.c")
    with pytest.raises(mail.MailNotSupported):
        acct.thread("t")
    with pytest.raises(mail.MailNotSupported):
        acct.send_draft("d")


def test_sweep_unions_dedupes_by_thread_and_sorts_newest_first():
    class _Fake(mail.MailAccount):
        def search(self, query, top=10):
            return {
                "a": [mail.Message(id="1", thread_id="T1", received_at="2026-01-02")],
                "b": [mail.Message(id="2", thread_id="T1", received_at="2026-01-02"),
                      mail.Message(id="3", thread_id="T2", received_at="2026-01-05")],
            }[query]

    got = _Fake(slug="x").sweep(["a", "b"])
    assert [m.id for m in got] == ["3", "1"], "deduped by thread, newest first"


# ---- normalization -------------------------------------------------------

def test_graph_message_normalizes_the_fields_call_sites_read():
    raw = {
        "id": "AAM=", "conversationId": "CONV1", "subject": "Re: project",
        "from": {"emailAddress": {"address": "drew@example.com"}},
        "toRecipients": [{"emailAddress": {"address": "alex@example.com"}}],
        "ccRecipients": [{"emailAddress": {"address": "neo@example.com"}}],
        "receivedDateTime": "2026-09-22T18:00:00Z",
        "bodyPreview": "quick one", "body": {"content": "<p>quick one</p>"},
        "isDraft": False,
    }
    m = mail_adapters.MicrosoftGraphMail._msg(raw)
    assert (m.id, m.thread_id, m.subject) == ("AAM=", "CONV1", "Re: project")
    assert m.sender == "drew@example.com"
    assert m.to == ["alex@example.com"] and m.cc == ["neo@example.com"]
    assert m.received_at == "2026-09-22T18:00:00Z"
    assert m.raw is raw, "the provider payload stays reachable"


def test_gmail_message_normalizes_and_walks_multipart():
    import base64
    b64 = lambda s: base64.urlsafe_b64encode(s.encode()).decode()  # noqa: E731
    raw = {
        "id": "18d4", "threadId": "TH1", "snippet": "hi",
        "labelIds": ["INBOX"],
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "Subject", "value": "Itinerary"},
                {"name": "From", "value": "ellis@example.com"},
                {"name": "To", "value": "alex@example.com, drew@example.com"},
                {"name": "Date", "value": "Mon, 22 Sep 2026 11:00:00 -0700"},
            ],
            "parts": [
                {"mimeType": "text/html", "body": {"data": b64("<p>no</p>")}},
                {"mimeType": "text/plain", "body": {"data": b64("the plain one")}},
            ],
        },
    }
    m = mail_adapters.GmailMail._msg(raw)
    assert m.subject == "Itinerary" and m.thread_id == "TH1"
    assert m.to == ["alex@example.com", "drew@example.com"]
    assert m.body == "the plain one", "text/plain wins over text/html"
    assert m.is_draft is False


def test_gmail_drafts_are_multipart_with_an_explicit_plain_subtype():
    """MIMEText(body) defaults to 'plain', which is how drafts shipped with
    bare unclickable URLs. Both parts, both subtypes, every time."""
    import base64
    raw = mail_adapters.GmailMail._raw_mime(
        to=["a@b.c"], subject="s", body="one\n\ntwo")
    mime = base64.urlsafe_b64decode(raw).decode()
    assert "multipart/alternative" in mime
    assert "text/plain" in mime and "text/html" in mime


# ---- a record's declaration is attacker-controlled input -----------------

def _spec(**over):
    s = {"slug": "acme_mail", "display_name": "Acme Mail", "kind": "api_key",
         "identity_mode": "personal"}
    s.update(over)
    return s


@pytest.mark.parametrize("provides,needle", [
    (["mail"], "unknown capability"),                 # no protocol
    (["mail:carrier_pigeon"], "spoken over"),         # protocol we can't speak
    (["telepathy:gmail"], "unknown capability"),
    (["mail:gmail", "mail:gmail"], "must not repeat"),
    ("mail:gmail", "must be a list"),                 # a bare string
])
def test_a_record_cannot_claim_a_capability_we_cannot_honour(provides, needle):
    from neo.domain import org_apps

    errs = org_apps.validate_spec(_spec(provides=provides))
    assert any(needle in e for e in errs), errs


def test_a_well_formed_declaration_validates():
    from neo.domain import org_apps

    errs = org_apps.validate_spec(_spec(provides=["mail:gmail"]))
    assert not [e for e in errs if "provides" in e], errs


def test_the_protocol_vocabulary_matches_the_adapters_that_exist():
    """A capability the platform advertises but cannot speak is a dead
    Connect button. Keep the closed set and the adapter table in lockstep."""
    from neo.domain import org_apps

    assert set(org_apps.PROVIDES["mail"]) == set(mail_adapters._ADAPTERS)
    assert set(mail.MAIL_PROTOCOLS) == set(mail_adapters._ADAPTERS)
