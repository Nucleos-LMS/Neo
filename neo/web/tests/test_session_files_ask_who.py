"""A saved browser sign-in belongs to a person: the modules that open one ask
who it is for, like every other connection."""
import importlib
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import connections  # noqa: E402

OWNER, MEMBER = "alex@example.com", "sam.member@example.com"
MODULES = [("app_plugins.facebook_marketplace.client", "FacebookMarketplace"),
           ("hotels_browser", "HotelsBrowser"), ("booking_browser", "BookingBrowser")]


@pytest.fixture(params=MODULES, ids=lambda m: m[0])
def app(request, monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setattr(connections, "_primary", lambda: OWNER)
    monkeypatch.setattr(connections, "_known_principal", lambda who: who in (OWNER, MEMBER))
    for name in ("NEO_REQUESTER", "ECHO_REQUESTER", "NEO_TURN_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    slug, name = request.param
    mod = importlib.import_module(f"neo.domain.{slug}")
    save(tmp_path, mod)
    return mod, getattr(mod, name + "Config"), getattr(mod, name + "Disabled"), tmp_path


def save(folder, mod):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / mod.SESSION_FILENAME).write_text("{}")
    (folder / mod.FLAG_FILENAME).write_text("")
    if mod.SESSION_FILENAME != "facebook_marketplace_session.json":
        (folder / mod.SESSION_FILENAME.replace("_session", "_cookies")).write_text("{}")


def test_a_member_never_gets_the_owners_session(app, monkeypatch):
    _, config, disabled, _ = app
    monkeypatch.setenv("NEO_REQUESTER", MEMBER)
    with pytest.raises(disabled):
        config.load()


def test_a_task_with_nobody_named_is_refused(app, monkeypatch):
    _, config, disabled, _ = app
    monkeypatch.setenv("NEO_TURN_TOKEN", "made-up")
    with pytest.raises(disabled):
        config.load()


def test_a_member_gets_their_own(app, monkeypatch):
    mod, config, _, base = app
    mine = connections.user_creds_dir(MEMBER)
    save(mine, mod)
    monkeypatch.setenv("NEO_REQUESTER", MEMBER)
    assert config.load().session_file == str(mine / mod.SESSION_FILENAME)


def test_the_owner_and_the_servers_own_jobs_keep_theirs(app, monkeypatch):
    mod, config, disabled, base = app
    job = connections.AUTOMATION_PRINCIPAL()
    assert config.load(job).session_file == str(base / mod.SESSION_FILENAME)
    with pytest.raises(disabled):       # a job says that it is one
        config.load()
    monkeypatch.setenv("NEO_REQUESTER", OWNER)
    assert config.load().session_file == str(base / mod.SESSION_FILENAME)
