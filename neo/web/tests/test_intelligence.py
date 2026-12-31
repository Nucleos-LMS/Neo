"""The shared intelligence engine: resolution rules, failure semantics, and
the guard that keeps direct Anthropic calls from spreading again.

Lives in neo/web/tests/ because that is the suite the promotion gate runs.
Paths are relative to __file__ — the gate runs this in a DETACHED WORKTREE,
so a hardcoded install path would test the deployed tree instead of the
candidate.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.core import intelligence  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Every model/key variable unset, and no cached clients leaking across
    tests."""
    for var in (
        "ANTHROPIC_API_KEY", "ECHO_FAST_MODEL", "ECHO_STANDARD_MODEL",
        "ECHO_DEEP_MODEL", "FAST_BRAIN_MODEL", "NEO_MODEL",
        *intelligence._LEGACY_ENV.values(),
    ):
        monkeypatch.delenv(var, raising=False)
    intelligence.reset_clients()
    yield
    intelligence.reset_clients()


# --------------------------------------------------------------------------
# model_for — the precedence ladder
# --------------------------------------------------------------------------

def test_fast_default_when_nothing_set():
    assert intelligence.model_for("topic_router") == intelligence.FAST_MODEL


def test_every_registered_purpose_resolves_to_the_fast_default():
    """The whole point of the collapse: eight purposes, one model."""
    for purpose in intelligence._LEGACY_ENV:
        assert intelligence.model_for(purpose) == intelligence.FAST_MODEL


def test_legacy_per_purpose_var_wins(monkeypatch):
    """The documented knobs stay load-bearing — a deployed unit may set one."""
    monkeypatch.setenv("TOPIC_ROUTER_MODEL", "claude-from-legacy")
    monkeypatch.setenv("ECHO_FAST_MODEL", "claude-from-global")
    monkeypatch.setenv("FAST_BRAIN_MODEL", "claude-from-oldglobal")
    assert intelligence.model_for("topic_router") == "claude-from-legacy"
    # ...and only for its own purpose.
    assert intelligence.model_for("translate") == "claude-from-global"


def test_echo_fast_model_beats_fast_brain_model(monkeypatch):
    monkeypatch.setenv("ECHO_FAST_MODEL", "claude-new-global")
    monkeypatch.setenv("FAST_BRAIN_MODEL", "claude-old-global")
    assert intelligence.model_for("sensitivity") == "claude-new-global"


def test_fast_brain_model_still_honoured(monkeypatch):
    """The pre-existing global keeps working, now for every fast purpose."""
    monkeypatch.setenv("FAST_BRAIN_MODEL", "claude-old-global")
    for purpose in intelligence._LEGACY_ENV:
        assert intelligence.model_for(purpose) == "claude-old-global"


def test_unknown_purpose_falls_through_to_the_tier_default():
    assert intelligence.model_for("not-a-real-purpose") == intelligence.FAST_MODEL


def test_blank_env_var_is_ignored(monkeypatch):
    """An empty value in a unit file must not resolve to the empty model."""
    monkeypatch.setenv("TOPIC_ROUTER_MODEL", "   ")
    assert intelligence.model_for("topic_router") == intelligence.FAST_MODEL


def test_standard_and_deep_tiers(monkeypatch):
    assert intelligence.model_for("x", "standard") == intelligence.STANDARD_MODEL
    assert intelligence.model_for("x", "deep") == intelligence.DEEP_MODEL
    monkeypatch.setenv("NEO_MODEL", "claude-unit-pin")
    assert intelligence.model_for("x", "standard") == "claude-unit-pin"
    monkeypatch.setenv("ECHO_STANDARD_MODEL", "claude-explicit")
    assert intelligence.model_for("x", "standard") == "claude-explicit"


def test_tier_defaults_are_the_latest_models():
    """FAST/STANDARD/DEEP are the current Haiku/Sonnet/Opus."""
    assert intelligence.FAST_MODEL == "claude-haiku-5-5"
    assert intelligence.STANDARD_MODEL == "claude-sonnet-5-6"
    assert intelligence.DEEP_MODEL == "claude-opus-5-6"


# --------------------------------------------------------------------------
# decision — intelligence ASKS the router; it never picks a key
# --------------------------------------------------------------------------

def _service_env(monkeypatch, tmp_path, text=None):
    """Point THE router's instance env file (paths.env_file()) at a temp file."""
    from neo.core import spawn_options
    env = tmp_path / "neo.env"
    monkeypatch.setenv("NEO_ENV_FILE", str(env))
    if text is not None:
        env.write_text(text)
    # Never let the lookup fall through to a real tree.
    monkeypatch.setattr(spawn_options, "_service_root", lambda: tmp_path,
                        raising=False)
    monkeypatch.setattr(spawn_options, "org_card_api_key", lambda: "")
    # The router needs a store for identity + the ledger (no store => refused).
    from neo.core import storage
    st = storage.Store(tmp_path / "state.db")
    monkeypatch.setattr(storage, "open_default_store", lambda: st)
    return st


def test_no_key_picker_left_in_intelligence():
    """intelligence asks spawn_options; it keeps no reader, injector or
    key accessor of its own."""
    for gone in ("api_key", "inject_api_key", "claude_code_oauth_token", "_ENV_FILE"):
        assert not hasattr(intelligence, gone), gone


J = {"system_job": "service_helper"}   # a caller that DECLARED a system job


def _key(d):
    """The org key a Decision would send (x-api-key), never printed."""
    return d.messages_headers().get("x-api-key")


def test_no_requester_and_no_job_is_refused(monkeypatch, tmp_path):
    """Missing requester is NOT silently a system job (round-2 review, C):
    nothing pays, the caller takes its fallback."""
    _service_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-from-env")
    d = intelligence.decision()
    assert not d.authorized and d.reason == "unknown_principal"
    assert intelligence.configured() is False
    assert intelligence.complete("hi", purpose="topic_router", max_tokens=5) is None


def test_a_declared_system_job_pays_the_org(monkeypatch, tmp_path):
    _service_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-from-env")
    d = intelligence.decision(**J)
    assert d.authorized and d.system_job == "service_helper"
    assert d.reason == "system_job" and d.payer == "org"
    assert _key(d) == "sk-ant-api-from-env"
    assert intelligence.configured(**J) is True


class _Seat:
    def get_user(self, email):
        return {"email": email}

    def get_user_settings(self, who):
        return {"seat_first": True}

    def get_seat_token(self, who):
        return "sk-ant-oat01-seat"

    def seat_status(self, who):
        return {"connected": True}


def test_a_ready_seat_pays_on_the_messages_api(monkeypatch, tmp_path):
    """Decision A (probe: a seat bearer got HTTP 200 on
    /v1/messages): a healthy seat PAYS here — bearer + the oauth beta
    header, never the org key."""
    from neo.core import spawn_options as so
    _service_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-from-env")
    monkeypatch.setattr(so, "_base_store", lambda store: _Seat())
    d = intelligence.decision("pat@example.com")
    assert d.reason == so.REASON_SEAT_READY and d.payer == "seat:pat@example.com"
    h = d.messages_headers()
    assert h["authorization"] == "Bearer sk-ant-oat01-seat"
    assert h["anthropic-beta"] == so.OAUTH_BETA and "x-api-key" not in h
    assert "sk-ant-oat01-seat" not in repr(d)


def test_key_falls_back_to_the_service_env_via_the_router(monkeypatch, tmp_path):
    _service_env(monkeypatch, tmp_path, 'OTHER=1\nANTHROPIC_API_KEY="sk-ant-api-from-file"\n')
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert _key(intelligence.decision(**J)) == "sk-ant-api-from-file"
    # The router never writes the key into this process's environment.
    import os
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_no_key_anywhere_is_refused_not_an_error(monkeypatch, tmp_path):
    _service_env(monkeypatch, tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    d = intelligence.decision(**J)
    assert not d.authorized and d.reason == "no_org_key"
    assert intelligence.configured(**J) is False
    assert intelligence._cached("sync", None, None, **J)[0] is None


def test_oauth_token_is_treated_as_no_key(monkeypatch, tmp_path):
    """A Claude Code OAuth token in the KEY slot is not an org key: it
    reads as absent (a seat token reaches Messages only as a seat)."""
    _service_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-oat01-abcdef")
    assert intelligence.configured(**J) is False


def test_unusable_first_value_does_not_mask_a_usable_one(monkeypatch, tmp_path):
    _service_env(monkeypatch, tmp_path,
                 "ANTHROPIC_API_KEY=sk-ant-oat01-wrong\nANTHROPIC_API_KEY=sk-ant-api-good\n")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert _key(intelligence.decision(**J)) == "sk-ant-api-good"


def test_no_bare_client_or_raw_key_export():
    """Callers go through the routed functions (round-2 review, F)."""
    assert not hasattr(intelligence, "client")
    assert not hasattr(intelligence, "async_client")
    from neo.core import spawn_options as so
    assert not hasattr(so.Decision, "api_key")


# --------------------------------------------------------------------------
# client caching + complete() failure semantics
# --------------------------------------------------------------------------

class _FakeMessages:
    def __init__(self, outer):
        self.outer = outer

    def create(self, **kwargs):
        self.outer.calls.append(kwargs)
        if self.outer.boom:
            raise RuntimeError("boom")
        return {"content": [{"type": "text", "text": "hello"}],
                "usage": {"input_tokens": 3, "output_tokens": 1}}


class _FakeClient:
    def __init__(self, boom=False):
        self.calls: list[dict] = []
        self.boom = boom
        self.messages = _FakeMessages(self)


@pytest.fixture()
def built(monkeypatch, tmp_path):
    """Clients come ONLY from spawn_options.new_anthropic_client(decision);
    record what it was handed."""
    from neo.core import spawn_options as so
    _service_env(monkeypatch, tmp_path)
    seen: list = []

    def _build(decision, timeout=None, *, kind="sync"):
        assert isinstance(decision, so.Decision)
        seen.append((_key(decision), timeout, kind))
        return _FakeClient()
    monkeypatch.setattr(so, "new_anthropic_client", _build)
    return seen


def _client(timeout=None, kind="sync"):
    return intelligence._cached(kind, timeout, None, **J)[0]


def test_client_is_cached(monkeypatch, built):
    """The voice fast layer has 1-3 seconds; a fresh client per call redoes
    TLS setup inside that budget."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-x")
    first = _client()
    assert _client() is first
    assert [k for k, _, _ in built] == ["sk-ant-api-x"], "client was built more than once"


def test_cache_is_keyed_by_timeout_and_kind(monkeypatch, built):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-x")
    assert _client(1.0) is not _client(2.0)
    assert _client(1.0) is not _client(1.0, "async")


def test_cache_follows_a_key_rotation(monkeypatch, built):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-one")
    first = _client()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-two")
    assert _client() is not first


def test_complete_returns_none_without_a_key(monkeypatch, tmp_path):
    _service_env(monkeypatch, tmp_path)
    assert intelligence.complete("hi", **J, purpose="topic_router", max_tokens=10) is None


@pytest.fixture()
def fake(monkeypatch, tmp_path):
    from neo.core import spawn_options as so
    _service_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-x")
    client = _FakeClient()
    monkeypatch.setattr(so, "new_anthropic_client", lambda d, t=None, kind="sync": client)
    spent: list = []
    monkeypatch.setattr(so, "record_api_spend", lambda **kw: spent.append(kw))
    client.spent = spent
    return client


def test_complete_returns_none_on_api_failure(fake):
    fake.boom = True
    assert intelligence.complete("hi", **J, purpose="topic_router", max_tokens=10) is None


def test_every_direct_call_lands_on_the_ledger_with_its_decision(fake):
    """No direct call goes unrecorded: one record per call, keyed by the
    router's attempt id and naming the payer."""
    intelligence.complete("hi", **J, purpose="topic_router", max_tokens=5)
    assert len(fake.spent) == 1
    rec = fake.spent[0]
    assert rec["purpose"] == "topic_router"
    assert rec["decision"].payer == "org" and rec["decision"].attempt_id


def test_complete_passes_model_system_and_tokens(monkeypatch, fake):
    monkeypatch.setenv("TOPIC_ROUTER_MODEL", "claude-pinned")
    out = intelligence.complete("hi", **J,
        purpose="topic_router", max_tokens=42, system="be terse",
    )
    assert out == "hello"
    sent = fake.calls[0]
    assert sent["model"] == "claude-pinned"
    assert sent["max_tokens"] == 42
    assert sent["system"] == "be terse"
    assert sent["messages"] == [{"role": "user", "content": "hi"}]


def test_complete_omits_system_when_not_given(fake):
    intelligence.complete("hi", **J, purpose="topic_router", max_tokens=5)
    assert "system" not in fake.calls[0]


def test_explicit_model_overrides_resolution(monkeypatch, fake):
    monkeypatch.setenv("TOPIC_ROUTER_MODEL", "claude-pinned")
    intelligence.complete("hi", **J, purpose="topic_router", max_tokens=5,
                          model="claude-caller-choice")
    assert fake.calls[0]["model"] == "claude-caller-choice"


def test_text_extraction_handles_objects_and_dicts():
    class _Block:
        def __init__(self, t, text):
            self.type, self.text = t, text

    resp = type("R", (), {"content": [
        _Block("thinking", "ignore me"), _Block("text", "a"), _Block("text", "b"),
    ]})()
    assert intelligence._text(resp) == "ab"
    assert intelligence._text({"content": [{"type": "text", "text": "x"}]}) == "x"
    assert intelligence._text({"content": []}) == ""
    assert intelligence._text(type("R", (), {"content": None})()) == ""


# --------------------------------------------------------------------------
# THE GUARD — this is what stops the sprawl coming back
# --------------------------------------------------------------------------

# Only the router may construct an Anthropic client or read the raw key
# (ONE place chooses a Claude credential). intelligence.py builds
# its clients through spawn_options.new_anthropic_client(); runner, detach and
# neo_promote no longer read or inject the key at all. The full static guard
# (env injection, card/login files, spawns) is
# test_claude_credential_routing_invariant.py.
_ALLOWED_CLIENT = {"neo/core/spawn_options.py"}
_ALLOWED_RAW_KEY = {"neo/core/spawn_options.py"}
# intelligence.py is still where model ids live (tier constants).
_MODEL_HOME = {"neo/core/intelligence.py"}

# The canonical tree only: .venv is vendored third-party code.
_DEAD = re.compile(r"^(?:.*/)?\.venv[^/]*/")
# Top-level directories that hold this repo's own Python.
_OWNED_TOP = ("neo", "tools", "bin")


def _tracked_py() -> list[str] | None:
    """Every .py git tracks, repo-relative. None if git can't answer."""
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO), "ls-files", "-z", "--", "*.py"],
            capture_output=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return [p for p in out.stdout.decode("utf-8", "replace").split("\0") if p]


def _canonical_sources() -> list[tuple[str, str]]:
    """Source files this repo OWNS.

    Ask git, not the filesystem. A deployed box carries directories that are
    not this codebase and must never be scanned: workspaces/*/ holds
    whatever a task downloaded or copied, and a hand-made venv
    (.venv-cuda-2026-09-18/) vendors the whole Anthropic SDK. Both are full of
    "claude-..." strings, so an rglob made this guard fail on the live box
    while passing in the gate's clean worktree — i.e. loud where nobody was
    looking and silent where the decision gets made.
    """
    tracked = _tracked_py()
    out = []
    for rel in tracked if tracked is not None else _rglob_py():
        if _DEAD.match(rel) or "/tests/" in rel or rel.endswith("conftest.py"):
            continue
        if rel.split("/", 1)[0] not in _OWNED_TOP:
            continue
        f = REPO / rel
        if not f.is_file():      # tracked but deleted in the working tree
            continue
        out.append((rel, f.read_text(errors="replace")))
    return out


def _rglob_py() -> list[str]:
    """Fallback for a tree git cannot read (e.g. an exported tarball)."""
    out = []
    for d in _OWNED_TOP:
        root = REPO / d
        if root.is_dir():
            out += [f.relative_to(REPO).as_posix() for f in root.rglob("*.py")]
    return out


def test_sources_were_actually_found():
    """A guard that scans nothing passes forever."""
    found = _canonical_sources()
    assert len(found) > 50, f"only found {len(found)} source files — scan is broken"
    assert any(rel == "neo/core/intelligence.py" for rel, _ in found)


def test_scan_covers_only_code_this_repo_owns():
    """Untracked junk on a deployed box is not this codebase.

    A live install carries workspaces/<task>/sandbox/** (whatever a task
    copied in) and hand-made .venv-cuda-*/ dirs (a vendored Anthropic SDK). Scanning those made the guard fail on the live box and pass in the
    gate's clean worktree.
    """
    scanned = [rel for rel, _ in _canonical_sources()]
    assert not [r for r in scanned if "workspaces/" in r]
    assert not [r for r in scanned if "/.venv" in r or r.startswith(".venv")]


def test_scan_asks_git_not_the_filesystem():
    """The fallback exists for an exported tree, but git is the normal path."""
    tracked = _tracked_py()
    assert tracked, "git ls-files returned nothing — the guard is back on rglob"
    assert "neo/core/intelligence.py" in tracked


def test_no_module_builds_its_own_anthropic_client():
    offenders = [
        rel for rel, src in _canonical_sources()
        if rel not in _ALLOWED_CLIENT
        and re.search(r"\b(Async)?Anthropic\s*\(", src)
    ]
    assert not offenders, (
        "These construct an Anthropic client directly. Use "
        "neo/core/intelligence.py (client() / complete()), which builds it via "
        f"spawn_options — route through spawn_options: {offenders}"
    )


def test_no_module_reimplements_key_resolution():
    offenders = [
        rel for rel, src in _canonical_sources()
        if rel not in _ALLOWED_RAW_KEY and "ANTHROPIC_API_KEY" in src
        # a prose mention in a docstring/comment is fine; a lookup is not
        and re.search(r"""ANTHROPIC_API_KEY["']?\s*[,)\]]|\[["']ANTHROPIC_API_KEY""", src)
    ]
    assert not offenders, (
        "These read ANTHROPIC_API_KEY directly. Call "
        f"spawn_options.auth_env() (a Decision) instead — route through spawn_options: {offenders}"
    )


# The agent/slow tier picks its model through spawn_options, not through this
# engine, so these legitimately name model ids. neo/web/routes/api.py is the
# server-side allowlist for the per-task model picker — a deliberate whitelist
# so the client cannot pin an arbitrary model string.
# E4.1: the price table and the routing catalogue are the two places model
# ids are DATA — a rate card and a picker list — not a call-site choice.
_MODEL_CATALOGS = {
    "neo/core/model_prices.py",
    "neo/domain/model_routing.py",
}

_AGENT_TIER = {
    "neo/core/runner.py",
    "neo/core/spawn_options.py",
    "tools/swarm_review.py",
    "neo/web/routes/api.py",
}


def test_agent_tier_allowlist_is_not_stale():
    """An allowlist entry for a file that no longer exists hides a real
    offender behind a name nobody will think to remove."""
    missing = [rel for rel in _AGENT_TIER | _ALLOWED_CLIENT | _ALLOWED_RAW_KEY | _MODEL_CATALOGS | _MODEL_HOME
               if not (REPO / rel).exists()]
    assert not missing, f"allowlist names files that do not exist: {missing}"


def test_no_module_hardcodes_a_claude_model_id():
    """Model ids belong to the engine's tier constants, not to call sites."""
    offenders = [
        rel for rel, src in _canonical_sources()
        if rel not in _MODEL_HOME and re.search(r'["\']claude-(haiku|sonnet|opus|fable)', src)
        # the slow/agent layer picks its own model via spawn options
        and rel not in _AGENT_TIER
        and rel not in _MODEL_CATALOGS
    ]
    assert not offenders, (
        "These hardcode a Claude model id. Add a purpose to "
        f"intelligence._LEGACY_ENV and use model_for(): {offenders}"
    )


def test_a_missing_requester_is_never_promoted_to_a_system_job(monkeypatch):
    """C: no requester and no declared job = refused, and the
    helpers return None without calling anything."""
    d = intelligence.decision(None)
    assert not d.authorized and d.reason == "unknown_principal" and d.system_job is None
    assert intelligence.configured(None) is False
    calls = []
    monkeypatch.setattr(intelligence, "_create", lambda *a, **k: calls.append(a))
    assert intelligence.complete("hi", purpose="t", max_tokens=8) is None
    assert calls == []


def _sent_headers(client) -> dict:
    """The auth/version headers the REAL SDK would put on a Messages request
    (built, never sent). Works on anthropic 0.x, 1.x and 2.x."""
    from anthropic._models import FinalRequestOptions
    req = client._build_request(FinalRequestOptions.construct(
        method="post", url="/v1/messages", json_data={}))
    return {k.lower(): v for k, v in req.headers.items()}


def test_seat_client_builds_on_every_sdk_major_and_sends_only_the_bearer(
        monkeypatch, tmp_path):
    """anthropic 2.x raises ValueError on a client given api_key AND
    auth_token (the SDK 2.x upgrade). The seat client must build on
    0.x and 2.x alike and send the seat bearer + oauth beta ONLY, even with an
    org key in the process env."""
    pytest.importorskip("anthropic")
    from neo.core import spawn_options as so
    _service_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-from-env")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(so, "_base_store", lambda store: _Seat())
    d = intelligence.decision("pat@example.com")
    assert d.reason == so.REASON_SEAT_READY
    for kind in ("sync", "async"):
        h = _sent_headers(so.new_anthropic_client(d, 5.0, kind=kind))
        assert h["authorization"] == "Bearer sk-ant-oat01-seat", kind
        assert so.OAUTH_BETA in h["anthropic-beta"], kind
        assert "x-api-key" not in h, kind
        assert "sk-ant-api-from-env" not in repr(h), kind


def test_org_client_sends_the_org_key_and_no_bearer_from_env(monkeypatch, tmp_path):
    """The org path: the org key goes out (x-api-key on 0.x/1.x, Bearer on
    2.x), never a seat token."""
    pytest.importorskip("anthropic")
    from neo.core import spawn_options as so
    _service_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-from-env")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    d = intelligence.decision(**J)
    h = _sent_headers(so.new_anthropic_client(d, 5.0))
    sent = h.get("x-api-key") or h.get("authorization", "").removeprefix("Bearer ")
    assert sent == "sk-ant-api-from-env"
    assert "sk-ant-oat01" not in repr(h)


# --------------------------------------------------------------------------
# a seat refused on the Messages API falls back to the org once
# --------------------------------------------------------------------------

class _Refused(Exception):
    """Shaped like anthropic.APIStatusError: status_code + request_id."""

    def __init__(self, status=429):
        super().__init__(f"Error code: {status}")
        self.status_code = status
        self.request_id = "req_test123"


@pytest.fixture()
def seat_world(monkeypatch, tmp_path):
    """A seat-first requester whose seat bearer is refused on direct calls,
    and a usable org key. Clients are built per payer."""
    from neo.core import spawn_options as so
    _service_env(monkeypatch, tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-org")
    monkeypatch.setattr(so, "_base_store", lambda store: _Seat())
    monkeypatch.setattr(so, "_MESSAGES_SEAT_PARK", {})
    world = SimpleNamespace(seat=_FakeClient(), org=_FakeClient(), built=[],
                            spent=[], seat_status=429)

    def _seat_create(**kwargs):
        world.seat.calls.append(kwargs)
        raise _Refused(world.seat_status)
    world.seat.messages.create = _seat_create

    def _build(d, timeout=None, *, kind="sync"):
        world.built.append(d.meter)
        return world.seat if d.meter == so.SEAT_METER else world.org
    monkeypatch.setattr(so, "new_anthropic_client", _build)
    monkeypatch.setattr(so, "record_api_spend", lambda **kw: world.spent.append(kw))
    return world


SEATED = "pat@example.com"


@pytest.mark.parametrize("status", [429, 401, 403])
def test_a_refused_seat_retries_once_on_the_org(seat_world, status, caplog):
    seat_world.seat_status = status
    with caplog.at_level("WARNING", logger=intelligence.log.name):
        out = intelligence.complete("hi", purpose="topic_router", max_tokens=5,
                                    requester=SEATED)
    assert out == "hello"
    assert len(seat_world.seat.calls) == 1 and len(seat_world.org.calls) == 1
    assert [r["decision"].payer for r in seat_world.spent] == ["org"]
    assert seat_world.spent[0]["decision"].reason == "seat_parked"
    assert "req_test123" in caplog.text


def test_within_the_cooldown_the_next_call_goes_straight_to_the_org(seat_world):
    intelligence.complete("hi", purpose="topic_router", max_tokens=5, requester=SEATED)
    intelligence.complete("again", purpose="topic_router", max_tokens=5, requester=SEATED)
    assert len(seat_world.seat.calls) == 1, "the parked seat was tried again"
    assert len(seat_world.org.calls) == 2


def test_the_cooldown_expires(seat_world, monkeypatch):
    from neo.core import spawn_options as so
    intelligence.complete("hi", purpose="topic_router", max_tokens=5, requester=SEATED)
    for k in list(so._MESSAGES_SEAT_PARK):
        so._MESSAGES_SEAT_PARK[k] = 1.0          # long past
    assert intelligence.decision(SEATED).meter == so.SEAT_METER


def test_the_park_is_for_the_messages_api_only(seat_world):
    """CLI/agent turns keep the seat: the park never reaches that transport."""
    from neo.core import spawn_options as so
    intelligence.complete("hi", purpose="topic_router", max_tokens=5, requester=SEATED)
    assert intelligence.decision(SEATED).payer == "org"
    cli = so.auth_env({}, SEATED, None, transport=so.TRANSPORT_CLI)
    assert cli.meter == so.SEAT_METER and cli.reason == so.REASON_SEAT_READY


def test_an_org_paid_429_re_raises_unchanged(fake):
    """No fallback for a non-seat payer: the same error reaches the caller."""
    err = _Refused(429)
    tries: list = []

    def _boom(**kwargs):
        tries.append(kwargs)
        raise err
    fake.messages.create = _boom
    cli, dec = intelligence._cached("sync", None, None, **J)
    with pytest.raises(_Refused) as got:
        intelligence._create(cli, dec, "topic_router", "m", {"model": "m"})
    assert got.value is err and len(tries) == 1, "an org-paid 429 was retried"
    from neo.core import spawn_options as so
    assert not so._MESSAGES_SEAT_PARK


def test_a_seat_error_that_is_not_a_refusal_is_not_retried(seat_world):
    seat_world.seat_status = 500
    assert intelligence.complete("hi", purpose="topic_router", max_tokens=5,
                                 requester=SEATED) is None
    assert seat_world.org.calls == []


def test_the_async_twin_falls_back_too(seat_world):
    import asyncio

    async def _seat_acreate(**kwargs):
        seat_world.seat.calls.append(kwargs)
        raise _Refused(429)

    async def _org_acreate(**kwargs):
        seat_world.org.calls.append(kwargs)
        return {"content": [{"type": "text", "text": "async hello"}],
                "usage": {"input_tokens": 1, "output_tokens": 1}}
    seat_world.seat.messages.create = _seat_acreate
    seat_world.org.messages.create = _org_acreate
    out = asyncio.run(intelligence.acomplete("hi", purpose="topic_router",
                                             max_tokens=5, requester=SEATED))
    assert out == "async hello"
    assert [r["decision"].payer for r in seat_world.spent] == ["org"]


def test_a_refused_retry_is_not_retried_again(seat_world):
    """One retry, ever: the org's own 429 reaches the caller."""
    def _org_refused(**kwargs):
        seat_world.org.calls.append(kwargs)
        raise _Refused(429)
    seat_world.org.messages.create = _org_refused
    assert intelligence.complete("hi", purpose="topic_router", max_tokens=5,
                                 requester=SEATED) is None
    assert len(seat_world.seat.calls) == 1 and len(seat_world.org.calls) == 1
