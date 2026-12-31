"""Tests for the encrypted credential vault (neo/core/vault.py).

These double as the security contract: the redacted read path must NEVER
leak a password / full PAN / CVV, the store must be opaque on disk, and a
missing flag/key must hard-fail instead of silently returning plaintext.
"""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import pytest

from neo.core import vault


@pytest.fixture()
def provisioned(tmp_path, monkeypatch):
    """A fully provisioned vault rooted in a tmp creds dir."""
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    assert vault._cli_init() == 0
    assert vault.is_provisioned()
    return tmp_path


def test_disabled_without_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    assert not vault.is_provisioned()
    with pytest.raises(vault.VaultDisabled):
        vault.list_entries()


def test_login_roundtrip_and_reveal(provisioned):
    safe = vault.add_entry(
        "Acme Vendor", vault.KIND_LOGIN,
        url="https://vendor.example", username="marketing@example.com",
        password="s3cr3t-p@ss",
    )
    # add_entry echoes only the redacted view.
    assert safe["has_password"] is True
    assert "password" not in safe

    listed = vault.list_entries()
    assert len(listed) == 1
    assert listed[0]["username"] == "marketing@example.com"
    assert "password" not in listed[0]

    # reveal (automation-only) returns the real secret.
    full = vault.reveal(safe["id"])
    assert full["password"] == "s3cr3t-p@ss"


def _model_visible_blob():
    """The redacted view as the model sees it, minus machine-generated
    numeric metadata.

    ``created_at``/``updated_at`` are raw epoch integers, and a short
    numeric secret collides with them by pure chance: EVERY epoch second
    from 1792987000 to 1792987999 contains the digit run "987", which is
    this test's CVV. That is a 1000-second window (Sun Oct 25 2026,
    8:56:40-9:13:19 PM PDT) in which the scan below failed on every
    branch regardless of its contents — it refused an unrelated
    promotion, because the candidate suite happened to run
    inside the window and the baseline suite did not.

    A timestamp cannot carry a secret, so it is excluded from the scan;
    every field that could actually leak one is still checked, exactly
    as before. See test_redaction_scan_is_not_clock_dependent.
    """
    entries = vault.list_entries()          # _redacted() builds fresh dicts
    for e in entries:
        e.pop("created_at", None)
        e.pop("updated_at", None)
    return json.dumps(entries)

def test_redaction_never_leaks_secrets(provisioned):
    vault.add_entry(
        "Card", vault.KIND_CARD, cardholder="Alex Example",
        card_number="4111 1111 1111 1234", brand="visa",
        exp_month="04", exp_year="2029", cvv="987", billing_zip="94105",
    )
    vault.add_entry("Login", vault.KIND_LOGIN, username="u", password="pw-DO-NOT-LEAK")
    vault.add_entry("Note", vault.KIND_NOTE, note="secret-note-body")

    blob = _model_visible_blob()
    # None of the raw secrets appear anywhere in the model-visible view.
    for leaked in ("4111111111111234", "4111 1111 1111 1234", "987",
                   "pw-DO-NOT-LEAK", "secret-note-body"):
        assert leaked not in blob
    # But the safe summaries ARE present.
    card = next(e for e in vault.list_entries() if e["kind"] == vault.KIND_CARD)
    assert card["last4"] == "1234"
    assert card["brand"] == "visa"


def test_redaction_scan_is_not_clock_dependent(provisioned, monkeypatch):
    """The leak scan must not depend on what time it is run.

    Pins the clock INSIDE the 1792987xxx window — every timestamp the
    vault writes then contains the CVV's digits — and asserts the scan
    still passes. Before _model_visible_blob() this failed, and it
    failed identically on the deploy branch: a promotion gate running in
    those 1000 seconds refused whatever branch it was measuring.
    """
    # Scoped to the vault module's own reference — patching the global
    # time module would move the clock for pytest itself.
    monkeypatch.setattr(
        vault, "time", SimpleNamespace(time=lambda: 1792987500.0), raising=True)
    vault.add_entry(
        "Card", vault.KIND_CARD, cardholder="Alex Example",
        card_number="4111 1111 1111 1234", brand="visa",
        exp_month="04", exp_year="2029", cvv="987", billing_zip="94105",
    )
    entry = vault.list_entries()[0]
    assert entry["created_at"] == 1792987500   # the collision is really present
    assert "987" in json.dumps(entry)          # ...in the timestamp
    assert "987" not in _model_visible_blob()  # ...and not in the scanned view
    assert entry["last4"] == "1234"


def test_store_is_opaque_on_disk(provisioned):
    vault.add_entry("Login", vault.KIND_LOGIN, username="u", password="on-disk-secret")
    raw = (provisioned / vault.STORE_FILENAME).read_bytes()
    assert b"on-disk-secret" not in raw
    assert b"password" not in raw  # even field names are encrypted


def test_tamper_detection(provisioned):
    vault.add_entry("Login", vault.KIND_LOGIN, username="u", password="p")
    store = provisioned / vault.STORE_FILENAME
    store.write_bytes(store.read_bytes()[:-4] + b"XXXX")
    with pytest.raises(vault.VaultError):
        vault.list_entries()


def test_update_and_delete(provisioned):
    safe = vault.add_entry("Login", vault.KIND_LOGIN, username="old", password="p")
    updated = vault.update_entry(safe["id"], username="new@example.com")
    assert updated["username"] == "new@example.com"
    assert vault.reveal(safe["id"])["password"] == "p"  # untouched field preserved
    assert vault.delete_entry(safe["id"]) is True
    assert vault.list_entries() == []
    assert vault.delete_entry(safe["id"]) is False


def test_fill_login_types_without_returning_secret(provisioned):
    safe = vault.add_entry(
        "Login", vault.KIND_LOGIN, username="u@x.com", password="typed-pw")

    class FakePage:
        def __init__(self):
            self.filled = {}
            self.clicked = []

        def fill(self, sel, val):
            self.filled[sel] = val

        def click(self, sel):
            self.clicked.append(sel)

    page = FakePage()
    ret = vault.fill_login(
        page, safe["id"], user_selector="#u", pass_selector="#p",
        submit_selector="#go")
    assert ret is None  # nothing sensitive handed back
    assert page.filled["#u"] == "u@x.com"
    assert page.filled["#p"] == "typed-pw"
    assert page.clicked == ["#go"]


# --- TOTP (RFC 6238): Neo as a stored-seed authenticator ------------------

# RFC 6238 Appendix B seed is the ASCII string "12345678901234567890".
_RFC_SEED = base64.b32encode(b"12345678901234567890").decode()


@pytest.mark.parametrize("at,want", [
    (59, "287082"),           # last 6 of the RFC's 8-digit 94287082
    (1111111109, "081804"),
    (1234567890, "005924"),
    (2000000000, "279037"),
])
def test_totp_code_matches_rfc6238_vectors(at, want):
    assert vault.totp_code(_RFC_SEED, at=at) == want


def test_totp_code_normalizes_spacing_case_and_padding():
    pretty = "  " + _RFC_SEED.lower().rstrip("=") + "  "  # as a user might paste
    assert vault.totp_code(pretty, at=59) == vault.totp_code(_RFC_SEED, at=59)


def test_totp_code_rejects_non_base32():
    with pytest.raises(vault.VaultError):
        vault.totp_code("not base32!!!")
    with pytest.raises(vault.VaultError):
        vault.totp_code("")


def test_totp_now_reads_entry_seed_and_never_leaks_it(provisioned):
    safe = vault.add_entry(
        "Azure sandbox MFA", vault.KIND_LOGIN,
        username="avery@org7.example", totp_secret=_RFC_SEED)
    # redacted view flags the seed's presence but never carries it
    assert safe["has_totp"] is True
    assert "totp_secret" not in safe
    # the live code is a 6-digit ephemeral OTP, not the seed
    code = vault.totp_now(safe["id"])
    assert code.isdigit() and len(code) == 6
    assert _RFC_SEED not in code


def test_totp_now_without_a_seed_raises(provisioned):
    safe = vault.add_entry("No MFA", vault.KIND_LOGIN, password="p")
    with pytest.raises(vault.VaultError):
        vault.totp_now(safe["id"])


def test_fill_totp_types_code_without_returning_it(provisioned):
    safe = vault.add_entry(
        "MFA", vault.KIND_LOGIN, totp_secret=_RFC_SEED)

    class FakePage:
        def __init__(self):
            self.filled = {}
            self.clicked = []

        def fill(self, sel, val):
            self.filled[sel] = val

        def click(self, sel):
            self.clicked.append(sel)

    page = FakePage()
    ret = vault.fill_totp(page, safe["id"], code_selector="#otp",
                          submit_selector="#verify")
    assert ret is None
    assert page.filled["#otp"].isdigit() and len(page.filled["#otp"]) == 6
    assert page.clicked == ["#verify"]
