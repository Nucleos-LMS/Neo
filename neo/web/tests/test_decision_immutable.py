"""F: a Decision is issued by the router only and cannot be
changed, copied or forged afterwards."""
from __future__ import annotations

import copy
import pickle

import pytest

from neo.core import spawn_options as so, storage


@pytest.fixture
def d(tmp_path, monkeypatch):
    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_THEN_KEY)
    return so.auth_env({"PATH": "/usr/bin"}, None, storage.Store(tmp_path / "s.db"),
                       system_job="service_helper")


def test_only_the_router_can_build_one():
    with pytest.raises(TypeError):
        so.Decision(object(), {}, so.API_METER, "x", requester=None,
                    system_job=None, transport=so.TRANSPORT_CLI)


@pytest.mark.parametrize("field,value", [
    ("meter", so.API_METER), ("reason", "forged"), ("requester", "x@y"),
    ("attempt_id", "same"), ("_env", {"ANTHROPIC_API_KEY": "k"})])
def test_fields_cannot_be_changed(d, field, value):
    with pytest.raises(AttributeError):
        setattr(d, field, value)
    with pytest.raises(AttributeError):
        delattr(d, field)


def test_the_env_is_a_copy_and_the_store_cannot_be_mutated(d):
    e = d.env
    e["ANTHROPIC_API_KEY"] = "sk-ant-api03-swapped"
    assert d.env.get("ANTHROPIC_API_KEY") != "sk-ant-api03-swapped"
    with pytest.raises(TypeError):
        d._env["ANTHROPIC_API_KEY"] = "sk-ant-api03-swapped"


def test_no_copy_or_pickle_round_trip(d):
    for f in (copy.copy, copy.deepcopy, pickle.dumps):
        with pytest.raises(TypeError):
            f(d)


def test_repr_never_shows_the_credential(d, monkeypatch):
    assert "sk-ant" not in repr(d)
