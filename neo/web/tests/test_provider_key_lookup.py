"""neo/core/providers.py — where a non-Claude provider's API key comes from.

the super admin: "fix the key-lookup seam so has_key("openai") reads the key
the connections flow actually wrote".

THE BUG THIS PINS. ``_api_key`` read exactly one file, ``provider_keys.json``.
Nothing in the codebase has ever written that file — the connections flow
writes through ``integrations_registry.rotate_api_key`` (the registry path
rule) and a SECRET_CARD writes ``<slug>_api_key.json``. So a verified, working
OpenAI key sat on disk while ``has_key("openai")`` returned False, which in
turn is why the model picker could never offer a non-Claude model.

The resolution ORDER is the contract, so each rung is pinned separately:
env > registry path rule > card-written file > provider_keys.json.
"""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import providers  # noqa: E402


@pytest.fixture
def creds(tmp_path, monkeypatch):
    """An isolated credentials dir, with every provider env var cleared so a
    test can only be satisfied from disk."""
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    for spec in providers.PROVIDERS.values():
        monkeypatch.delenv(spec["key"], raising=False)
    # No registry row for these slugs by default (the state in prod today).
    monkeypatch.setattr(providers, "_registry_key_path", lambda p, u=None: None)
    return tmp_path


def _write(path: Path, blob: dict) -> None:
    path.write_text(json.dumps(blob))


# --- the actual bug -------------------------------------------------------

def test_card_written_key_file_is_found(creds):
    """The regression. A SECRET_CARD wrote openai_api_key.json; has_key must
    see it. Before this fix it looked only at provider_keys.json and said no."""
    _write(creds / "openai_api_key.json", {"api_key": "sk-from-the-card"})

    assert providers.has_key("openai") is True
    assert providers._api_key("openai") == "sk-from-the-card"


def test_absent_key_is_still_absent(creds):
    """The fix must not invent a key — an unkeyed provider stays unkeyed, which
    is what keeps it out of the picker."""
    assert providers.has_key("groq") is False
    assert providers._api_key("groq") == ""


# --- resolution order -----------------------------------------------------

def test_env_outranks_every_file(creds, monkeypatch):
    _write(creds / "openai_api_key.json", {"api_key": "sk-from-the-card"})
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-the-env")

    assert providers._api_key("openai") == "sk-from-the-env"


def test_registry_path_outranks_the_card_file(creds, monkeypatch):
    """Once a row owns the slug, the connections flow writes through the
    registry path and THAT is the live key — the card file is the older orphan."""
    row_file = creds / "openai_token.json"
    _write(row_file, {"api_key": "sk-from-the-registry-row"})
    _write(creds / "openai_api_key.json", {"api_key": "sk-from-the-card"})
    monkeypatch.setattr(providers, "_registry_key_path", lambda p, u=None: row_file)

    assert providers._api_key("openai") == "sk-from-the-registry-row"


def test_provider_keys_json_still_works(creds):
    """Kept only for an operator who hand-rolled one; it is last, not gone."""
    _write(creds / "provider_keys.json", {"openai": "sk-hand-rolled"})

    assert providers._api_key("openai") == "sk-hand-rolled"


def test_card_file_outranks_provider_keys_json(creds):
    _write(creds / "provider_keys.json", {"openai": "sk-hand-rolled"})
    _write(creds / "openai_api_key.json", {"api_key": "sk-from-the-card"})

    assert providers._api_key("openai") == "sk-from-the-card"


# --- read conventions -----------------------------------------------------

def test_access_token_is_accepted_like_app_client_does(creds):
    """app_client reads `api_key` or `access_token`; so must this, or a key
    that VALIDATES in the UI is not the bytes that get SENT."""
    _write(creds / "openai_api_key.json", {"access_token": "sk-as-access-token"})

    assert providers._api_key("openai") == "sk-as-access-token"


@pytest.mark.parametrize("blob", [
    {"api_key": ""},            # present but empty
    {"api_key": "   "},         # whitespace only
    {"something_else": "x"},    # wrong field
    [],                         # not even a dict
])
def test_unusable_blobs_read_as_absent(creds, blob):
    (creds / "openai_api_key.json").write_text(json.dumps(blob))

    assert providers.has_key("openai") is False


def test_corrupt_json_does_not_raise(creds):
    (creds / "openai_api_key.json").write_text("{not json at all")

    assert providers.has_key("openai") is False


def test_keys_are_stripped(creds):
    _write(creds / "openai_api_key.json", {"api_key": "  sk-padded  \n"})

    assert providers._api_key("openai") == "sk-padded"


# --- the registry seam ----------------------------------------------------

def test_no_registry_row_means_no_registry_path(monkeypatch, tmp_path):
    """With no row owning the slug we must NOT ask token_path for one: it would
    invent a <slug>.json no writer creates and log a principal_failopen for the
    absent user on every lookup, poisoning the telemetry."""
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))

    assert providers._registry_key_path("openai", None) is None


def test_every_provider_declares_the_fields_the_resolver_reads(creds):
    """A new provider row that forgets `slug` or `card_keyfile` would KeyError
    at lookup time, i.e. in the picker, not here."""
    for name, spec in providers.PROVIDERS.items():
        assert spec["slug"], name
        assert spec["card_keyfile"].endswith(".json"), name
        assert "/" not in spec["card_keyfile"], name
        # every declared provider must resolve without raising
        assert isinstance(providers._api_key(name), str)


# --- the picker rows (MODEL_CATALOG -> selectable_models) -------------------
# the super admin: "how come I don't have Gemini option or others yet in task
# model choice?" — the key was present and verified, but the provider's
# MODEL_CATALOG tuple was empty, so selectable_models skipped it before ever
# asking has_key. These pin the certified rows and the offer/hide contract.

def test_certified_providers_have_catalog_rows():
    ids = {r["id"] for rows in providers.MODEL_CATALOG.values() for r in rows}
    assert "gemini-4-carbon" in ids and "gemini-3.8-flash" in ids
    assert "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free" in ids


def test_every_catalog_id_maps_back_to_its_own_provider():
    # A row whose id provider_for() can't attribute would be dispatched to the
    # Claude SDK and rejected on its first turn — the openrouter/ prefix is
    # load-bearing.
    for provider, rows in providers.MODEL_CATALOG.items():
        for r in rows:
            assert providers.provider_for(r["id"]) == provider, r["id"]


def test_gemini_offered_only_when_its_key_resolves(creds):
    assert not any(
        r["id"].startswith("gemini") for r in providers.selectable_models())
    _write(creds / "gemini_api_key.json", {"api_key": "g-key"})
    offered = providers.selectable_models()
    assert any(r["id"] == "gemini-4-carbon" for r in offered)
    # the key's presence must not leak other providers' rows
    assert not any(r["id"].startswith("openrouter/") for r in offered)


def test_openrouter_offered_only_when_its_key_resolves(creds):
    _write(creds / "openrouter_api_key.json", {"api_key": "or-key"})
    offered = providers.selectable_models()
    assert any(r["id"].startswith("openrouter/") for r in offered)
    assert not any(r["id"].startswith("gemini") for r in offered)


def test_uncertified_external_models_are_labelled_experimental():
    # Certification = scorecard AND historical replays.
    # Gemini (3/6 replays: restates history as checked fact) and Nemotron
    # (1/6) failed the replay half, so their picker rows must say so — a row
    # that drops the label without a fresh certification is the regression
    # this test exists to catch.
    for provider in ("gemini", "openrouter"):
        for r in providers.MODEL_CATALOG[provider]:
            assert "experimental" in r["sub"].lower(), (provider, r["id"])
