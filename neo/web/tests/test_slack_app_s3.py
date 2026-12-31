"""Slack S3 — the outbound split, pinned as ZERO behaviour change.

S3 split neo/core/slack_{transmit,gate,cards}.py and neo/domain/slack_target.py
into a GENERIC half that never names a provider (neo/core/outbound.py,
outbound_gate.py, card_view.py, app_plugins.py, neo/domain/app_targets.py) and
a Slack half registered against the slack record (neo/domain/app_plugins/
slack/). The deleted modules are frozen verbatim in ``frozen_s3/`` and every
test below drives OLD and NEW with identical inputs and identical fakes:

  1. cards: the Block Kit is byte-identical for every card kind/type,
     sent/note/base variant (and the settled form);
  2. transmit: same wire calls, same transmit() arguments, same log lines,
     same refusals — post, post_chunked (chunk boundaries) and post_probe;
  3. gate: same screen verdict inputs, same pending_approvals row, same
     approval card, same owner DMs;
  4. targets: same destination labels and body humanisation;
  5. the generic half names no provider, and plugin resolution is DERIVED
     from the slug + a SHIPPED record, never from anything editable;
  6. S2 leftovers: the credential accessor's legacy-secret order, the
     record-derived enable flag, triage's lazy token, and the ONE manifest
     source serving both the wizard and the human paste.
"""
from __future__ import annotations

import json
import logging
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
for _p in (str(ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import app_plugins, card_view, outbound, outbound_gate  # noqa: E402
from neo.domain import app_targets  # noqa: E402
from neo.domain.app_plugins.slack import (  # noqa: E402
    cards as new_cards, gate as new_gate, target as new_target,
    transmit as new_transmit,
)
from neo.web.tests.frozen_s3 import (  # noqa: E402
    old_slack_cards as old_cards, old_slack_gate as old_gate,
    old_slack_target as old_target, old_slack_transmit as old_transmit,
)
from neo.web.tests._modswap import modswap as _modswap  # noqa: E402

FROZEN = Path(__file__).resolve().parent / "frozen_s3"


# ---------------------------------------------------------------------------
# 1. cards
# ---------------------------------------------------------------------------

_METAS = [
    {},
    {"type": "email", "subject": "Q3 numbers", "to": ["a@x.com", "b@x.com"],
     "body": "Hi *all*,\nnumbers attached."},
    {"type": "reply", "to": "c@x.com", "preview": "short preview"},
    {"type": "draft", "recipients": "d@x.com", "body": "x" * 900},
    {"subject": "untyped but has a subject", "body": "b"},
    {"type": "slack", "channel": "#ops", "body": "<@U0EXAMPLE1> ping"},
    {"type": "linkedin", "body": "post text"},
    {"type": "SELFMOD", "title": "fix the thing", "branch": "selfmod/x",
     "commit_count": 3},
    {"type": "selfmod"},
    {"type": "selfmod", "branch": "selfmod/only-branch"},
    {"type": "schedule", "title": "Sync", "attendees": ["a@x.com", "", "b@x.com"],
     "slots": [{"start": "2026-11-25T10:00", "end": "2026-11-25T10:30"},
               {"start": "2026-11-25T11:30", "end": "2026-11-25T12:15"},
               {"start": "garbage"}, "not-a-dict"],
     "booked": {"start": "2026-11-25T10:00", "end": "2026-11-25T10:30"}},
    {"type": "schedule"},
    {"type": "email", "subject": "already gone", "sent": True, "body": "b"},
    {"display_name": "Gmail", "reason": "token expired",
     "start_route": "/auth/google/start"},
    {"slug": "o365"},
    {"title": "API key", "prompt": "paste it in the vault"},
    {"label": "Secret label", "reason": "needed for X"},
]
_KINDS = ["draft", "connect", "secret", "DRAFT ", "bogus", "", None]
#: meta index → its draft card's body section after the target fix (see below).
_F03_CHANGED = {
    5: "*To:* #ops\n&lt;@U0EXAMPLE1&gt; ping",
    3: "*To:* d@x.com\n" + "x" * 900,   # what a press sends is shown whole
}
#: No Send in the chat: the message cannot show where the press would go.
_ONLY_IN_THE_APP = {4: "It does not say here who it goes to.",
                    6: "It does more than a message here can show."}


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("mi", range(len(_METAS)))
@pytest.mark.parametrize("base", ["", "https://neo.example.org/"])
@pytest.mark.parametrize("sent,note", [(False, ""), (True, "✅ sent by Avery")])
def test_blocks_for_is_byte_identical(kind, mi, base, sent, note):
    kw = dict(kind=kind, meta=json.loads(json.dumps(_METAS[mi])),
              task_number=3051, draft_id="d-42", app_base_url=base,
              sent=sent, note=note)
    old = old_cards.blocks_for(**json.loads(json.dumps(kw)))
    new = new_cards.blocks_for(**json.loads(json.dumps(kw)), mark="f00d")
    if mi in _F03_CHANGED and (kind or "").strip().lower() == "draft":
        # The ONE intended change: a message card shows the
        # destination its Send uses, and its text is escaped DATA (the raw
        # <@U…> used to ping that user in the room the card was posted in).
        # Everything else about the card is still byte-identical.
        sec = old["blocks"][1]["text"]
        if mi == 5:
            assert sec["text"] == _METAS[mi]["body"]
        sec["text"] = _F03_CHANGED[mi]
    if (kind or "").strip().lower() == "draft":
        _show_what_a_press_sends(old, _METAS[mi])
        if mi in _ONLY_IN_THE_APP and not sent:
            for b in old["blocks"]:
                if b["type"] == "actions":
                    b["elements"] = [e for e in b["elements"]
                                     if e["action_id"] != new_cards.SEND_ACTION_ID]
            old["blocks"] = [b for b in old["blocks"] if b.get("elements") != []]
            old["blocks"].append({"type": "context", "elements": [{
                "type": "mrkdwn", "text": _ONLY_IN_THE_APP[mi]
                + " Open it in the app to read all of it and send it."}]})
    assert json.dumps(new, sort_keys=True, ensure_ascii=False) == \
        json.dumps(old, sort_keys=True, ensure_ascii=False)


def _show_what_a_press_sends(old: dict, meta: dict) -> None:
    """The second intended change: the Send button carries the mark of the
    stored card it is drawn from, and a card with nothing but a title says it."""
    for b in old["blocks"]:
        for e in b.get("elements") or []:
            if e.get("action_id") == old_cards.SEND_ACTION_ID:
                e["value"] = e["value"][:-1] + ',"h":"f00d"}'
    if meta.get("title") and not meta.get("type"):
        old["blocks"].insert(1, {"type": "section", "text": {
            "type": "mrkdwn", "text": f"*Title:* {meta['title']}"}})


def test_blocks_for_none_meta_and_settled_identical():
    for kind in ("draft", "connect", "secret"):
        old = old_cards.blocks_for(kind=kind, meta=None, task_number=1, draft_id="d")
        if kind == "draft":
            _show_what_a_press_sends(old, {})
        assert new_cards.blocks_for(kind=kind, meta=None, task_number=1,
                                    draft_id="d", mark="f00d") == old
    orig = new_cards.blocks_for(kind="draft", meta=_METAS[1], task_number=7,
                                draft_id="d", app_base_url="https://h")
    for o in (orig, None, {}, {"blocks": []}):
        assert new_cards.settled_blocks(original=o, note="done") == \
            old_cards.settled_blocks(original=o, note="done")


@pytest.mark.parametrize("raw", [
    '{"t":5,"d":"x"}', '{"t":"5","d":" x "}', '{"t":0,"d":"x"}', '{"t":5}',
    "[]", "", None, "nope", '{"t":"a","d":"x"}', '{"t":5,"d":""}',
])
def test_action_value_codec_identical(raw):
    assert new_cards.parse_action_value(raw) == old_cards.parse_action_value(raw)
    assert new_cards.action_value(12, "dd") == old_cards.action_value(12, "dd")
    assert new_cards.SEND_ACTION_ID == old_cards.SEND_ACTION_ID
    assert new_cards.PREVIEW_CHARS == old_cards.PREVIEW_CHARS


# ---------------------------------------------------------------------------
# 2. transmit
# ---------------------------------------------------------------------------

class _Api:
    def __init__(self):
        self.calls = []

    def post_message(self, channel, text, thread_ts, *, blocks=None,
                     unfurl=True):
        self.calls.append((channel, text, thread_ts, blocks, unfurl))
        return {"ok": True, "ts": f"ts-{len(self.calls)}"}


def _drive_transmit(mod, monkeypatch, caplog, fn, enforce, **kw):
    api = _Api()
    txs = []

    def fake_transmit(**tkw):
        # the real choke point's arming rule, minus its ledger write
        from neo.core.transmit import TransmitRefused, host_armed_identity
        txs.append({k: v for k, v in tkw.items() if k != "send"})
        if host_armed_identity(tkw["armed_by"]) is None:
            raise TransmitRefused(f"refused {tkw['channel']}")
        return tkw["send"]()

    monkeypatch.setattr(mod, "_slack_api", lambda: api)
    # the old module imported transmit by name; the new path calls it from
    # the generic door
    target = mod if mod is old_transmit else outbound
    monkeypatch.setattr(target, "transmit", fake_transmit)
    if enforce:
        monkeypatch.setenv("NEO_SLACK_TRANSMIT_ENFORCE", "1")
    else:
        monkeypatch.delenv("NEO_SLACK_TRANSMIT_ENFORCE", raising=False)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        try:
            res = getattr(mod, fn)(**kw)
            err = None
        except Exception as e:  # noqa: BLE001
            res, err = None, (type(e).__name__, str(e))
    logs = [(r.levelname, r.getMessage()) for r in caplog.records
            if r.name in ("neo.slack_transmit", "neo.outbound")
            or "transmit" in r.getMessage()]
    return {"res": res, "err": err, "wire": api.calls, "tx": txs,
            "logs": logs}


_ARMS = [None, "", "avery@org7.example", "  Avery@org7.example ", "not-an-email"]


@pytest.mark.parametrize("enforce", [False, True])
@pytest.mark.parametrize("armed_by", _ARMS)
@pytest.mark.parametrize("unarmed", ["refuse", "send", "other"])
def test_post_identical(monkeypatch, caplog, enforce, armed_by, unarmed):
    kw = dict(channel="C0EXAMPLE1", text="hello", thread_ts="1.2",
              armed_by=armed_by, task_number=9, payload_ref="p1",
              blocks=[{"type": "divider"}], unfurl=False, unarmed=unarmed)
    old = _drive_transmit(old_transmit, monkeypatch, caplog, "post", enforce,
                          **kw)
    new = _drive_transmit(new_transmit, monkeypatch, caplog, "post", enforce,
                          **kw)
    assert new == old


@pytest.mark.parametrize("text,limit", [
    ("", 3500), ("short", 3500), ("a" * 9000, 3500),
    ("line\n" * 2000, 3500), (("x" * 10 + "\n") * 50, 64),
    ("ab\n" + "c" * 200, 64), ("é" * 100 + "\n" + "z" * 40, 50),
])
@pytest.mark.parametrize("armed_by", [None, "avery@org7.example"])
def test_post_chunked_identical(monkeypatch, caplog, text, limit, armed_by):
    kw = dict(channel="D02333453", text=text, thread_ts=None,
              armed_by=armed_by, task_number=3, limit=limit)
    old = _drive_transmit(old_transmit, monkeypatch, caplog, "post_chunked",
                          False, **kw)
    new = _drive_transmit(new_transmit, monkeypatch, caplog, "post_chunked",
                          False, **kw)
    assert new == old
    assert "".join(c[1] for c in new["wire"]) == text


def test_post_chunked_patch_point_is_post(monkeypatch):
    """Tests patch ``slack_transmit.post`` and expect post_chunked to go
    through it (the pre-S3 module looked ``post`` up at call time too)."""
    seen = []
    monkeypatch.setattr(new_transmit, "post",
                        lambda **kw: seen.append(kw) or {"ts": "x"})
    new_transmit.post_chunked(channel="C1", text="a" * 10, armed_by=None,
                              limit=4)
    assert [s["text"] for s in seen] == ["aaaa", "aaaa", "aa"]


def test_post_probe_identical(monkeypatch, caplog):
    kw = dict(channel="D9", text=":heartbeat: hb-1", reason="watchdog")
    old = _drive_transmit(old_transmit, monkeypatch, caplog, "post_probe",
                          True, **kw)
    new = _drive_transmit(new_transmit, monkeypatch, caplog, "post_probe",
                          True, **kw)
    assert new == old and new["wire"]


def test_enforce_env_and_constants_identical(monkeypatch):
    assert new_transmit.ENFORCE_ENV == old_transmit.ENFORCE_ENV
    assert new_transmit.MAX_CHARS == old_transmit.MAX_CHARS
    for v in ("1", "true", "YES", " on ", "0", "", "no"):
        monkeypatch.setenv("NEO_SLACK_TRANSMIT_ENFORCE", v)
        assert new_transmit.enforcing() == old_transmit.enforcing()


@pytest.mark.parametrize("bad", ["", "Slack", "s", "1slack", "sl-ack", None,
                                 "a" * 42, "slack\n"])
def test_generic_door_refuses_a_malformed_slug(bad):
    with pytest.raises(ValueError):
        outbound.post(bad, send=lambda: 1, channel="c", armed_by="a@b.c")
    with pytest.raises(ValueError):
        outbound.enforce_env(bad)


# ---------------------------------------------------------------------------
# 3. gate
# ---------------------------------------------------------------------------

class _Store:
    def __init__(self, users=(), allowed=None, raise_create=False):
        self.users = {u.lower() for u in users}
        self.allowed = allowed
        self.rows = []
        self.raise_create = raise_create

    def get_user(self, email):
        if self.allowed == "boom":
            raise RuntimeError("db")
        return {"email": email} if email in self.users else None

    def email_allowed_by_db(self, email):
        if self.allowed == "boom":
            raise RuntimeError("db")
        return bool(self.allowed and email.endswith(self.allowed))

    def create_pending_approval(self, **kw):
        if self.raise_create:
            raise RuntimeError("locked")
        self.rows.append(kw)


_TASKS = [{"task_number": 5, "owner_email": "Avery@org7.example"},
          {"task_number": 6, "owner_email": ""}, {"task_number": 7}]
_REQS = [None, "", "avery@org7.example", "staff15@example.com", "mailbox1060@mail.example"]


@pytest.mark.parametrize("gate_on", ["1", "0"])
@pytest.mark.parametrize("ti", range(len(_TASKS)))
@pytest.mark.parametrize("req", _REQS)
@pytest.mark.parametrize("store_kind", ["member", "domain", "none", "boom"])
def test_screen_identical(monkeypatch, gate_on, ti, req, store_kind):
    from neo.core import gate as core_gate

    seen = []

    routed = []

    def fake_eval(**kw):
        # The new gate also hands the router WHO is asking:
        # the classifier call is paid for that requester, never a guessed
        # service job. Compared apart from the legacy snapshot's kwargs.
        if "requester" in kw:
            routed.append((kw.pop("requester"), kw.pop("store", None)))
        seen.append(kw)
        return ("verdict", kw["requester_is_member"])

    monkeypatch.setattr(core_gate, "evaluate", fake_eval)
    monkeypatch.setenv("NEO_SENSITIVITY_GATE", gate_on)
    store = {"member": _Store(users=["staff15@example.com"]),
             "domain": _Store(allowed="@org7.example"),
             "none": _Store(), "boom": _Store(allowed="boom")}[store_kind]
    wrapped = SimpleNamespace(_base=store)
    out = []
    for mod in (old_gate, new_gate):
        seen.clear()
        v = mod.screen(wrapped, dict(_TASKS[ti]), requester_email=req,
                       request_text="what's our runway?", reply="$1.2M")
        out.append((v, list(seen)))
        assert mod.enabled() == (gate_on != "0")
        assert mod.is_owner(_TASKS[ti], req) == old_gate.is_owner(_TASKS[ti], req)
        assert mod.is_org_member(wrapped, req) == \
            old_gate.is_org_member(wrapped, req)
    assert out[0] == out[1]
    assert all(r == req and st is wrapped for r, st in routed)
    assert len(routed) == len(out[1][1])


def test_screen_evaluate_raising_identical(monkeypatch):
    from neo.core import gate as core_gate

    def boom(**kw):
        raise RuntimeError("x")

    monkeypatch.setattr(core_gate, "evaluate", boom)
    monkeypatch.setenv("NEO_SENSITIVITY_GATE", "1")
    for mod in (old_gate, new_gate):
        assert mod.screen(_Store(), {"owner_email": "o@x.com"},
                          requester_email="s@y.com", request_text="q",
                          reply="r") is None


def _drive_hold(mod, monkeypatch, *, store, task, req, resolve,
                allowed_env, post_raises=False, card_raises=False):
    from neo.core import approvals

    ids = iter(uuid.UUID(int=i) for i in range(1, 100))
    monkeypatch.setattr(uuid, "uuid4", lambda: next(ids))
    monkeypatch.setattr("time.time", lambda: 1_790_000_000.0)
    monkeypatch.setattr(approvals, "mint_token", lambda rid: f"tok-{rid}")
    monkeypatch.setattr(approvals, "approval_urls",
                        lambda t: (f"https://a/{t}", f"https://d/{t}"))
    if card_raises:
        # The frozen gate calls the pre-S4 name; the live one reaches the
        # card through approvals.approval_blocks -> the plugin (Slack S4).
        from neo.domain.app_plugins.slack import approval as slack_approval

        boom = lambda **kw: (_ for _ in ()).throw(ValueError())  # noqa: E731
        monkeypatch.setattr(approvals, "slack_approval_blocks", boom)
        monkeypatch.setattr(slack_approval, "approval_blocks", boom)
    fake_api = SimpleNamespace(resolve_user=resolve)
    _modswap(monkeypatch, "slack_api", fake_api)
    if allowed_env is None:
        monkeypatch.delenv("ALLOWED_SLACK_USER_IDS", raising=False)
    else:
        monkeypatch.setenv("ALLOWED_SLACK_USER_IDS", allowed_env)
    posts = []

    def rec(**kw):
        posts.append(kw)
        if post_raises:
            raise RuntimeError("slack down")
        return {"ts": "1"}

    tmod = old_transmit if mod is old_gate else new_transmit
    monkeypatch.setattr(tmod, "post", rec)
    ok = mod.hold_and_notify_owner(
        store, task, channel="C00301342", thread_ts="1.1",
        requester_email=req, request_text="what's runway",
        held_reply="$1.2M",
    )
    return ok, store.rows, posts


def _resolver(kind):
    if kind == "hit":
        return lambda e: "UOWNER001"
    if kind == "miss":
        return lambda e: None
    def boom(e):
        raise RuntimeError("slack")
    return boom


@pytest.mark.parametrize("ti", range(len(_TASKS)))
@pytest.mark.parametrize("req", [None, "mailbox1060@mail.example"])
@pytest.mark.parametrize("resolve", ["hit", "miss", "boom"])
@pytest.mark.parametrize("allowed_env", [None, "", " UA0000001 , UB0000002"])
@pytest.mark.parametrize("variant", ["ok", "post_raises", "card_raises",
                                     "store_raises"])
def test_hold_and_notify_identical(monkeypatch, ti, req, resolve,
                                   allowed_env, variant):
    res = []
    for mod in (old_gate, new_gate):
        res.append(_drive_hold(
            mod, monkeypatch,
            store=_Store(raise_create=(variant == "store_raises")),
            task=dict(_TASKS[ti]), req=req, resolve=_resolver(resolve),
            allowed_env=allowed_env, post_raises=(variant == "post_raises"),
            card_raises=(variant == "card_raises"),
        ))
    assert res[1] == res[0]


def test_hold_surface_is_derived_from_the_slug():
    assert outbound_gate.surface("slack") == "slack_gate"


# ---------------------------------------------------------------------------
# 4. targets
# ---------------------------------------------------------------------------

class _TApi:
    def __init__(self):
        self.names = {"U0EXAMPLE1": "Avery Q", "U0EXAMPLE2": "U0EXAMPLE2",
                      "UPARTNER1": "Toby E", "W0EXAMPLE1": "Blair O"}
        self.chans = {"C0EXAMPLE1": "ops", "C0EXAMPLE2": "mpdm-echobot--owner-1",
                      "G0EXAMPLE1": None, "C0EXAMPLE3": "boom"}
        self.listed = [{"id": "c0mpdm001", "name": "Avery, Toby"}]

    def _display_name(self, uid):
        if uid == "UBOOM0001":
            raise RuntimeError("x")
        return self.names.get(uid, uid)

    def channel_name(self, cid):
        v = self.chans.get(cid)
        if v == "boom":
            raise RuntimeError("x")
        return v

    def list_channels(self):
        return self.listed

    def resolve_channel(self, name):
        if name == "boomchan":
            raise RuntimeError("x")
        return "C1" if name in ("general", "ops") else None

    def _client(self):
        api = self

        class C:
            def conversations_info(self, channel):
                if channel == "D0EXAMPLE2":
                    raise RuntimeError("x")
                return {"channel": {"user": {"D0PARTNER": "UPARTNER1",
                                             "D0EXAMPLE1": "U0EXAMPLE2"}
                                    .get(channel, "")}}
        return C()


_TARGET_METAS = [
    {}, {"channel": "#ops"}, {"channel": "C0EXAMPLE1"}, {"to": "U0EXAMPLE1"},
    {"user": "U0EXAMPLE2"}, {"to": ["U0EXAMPLE1", "x"]}, {"to": []},
    {"to": {"email": "avery@org7.example"}}, {"to": {"name": "Avery"}},
    {"channel": "C0EXAMPLE2"}, {"channel": "G0EXAMPLE1"},
    {"channel": "C0EXAMPLE3"}, {"channel": "D0PARTNER"},
    {"channel": "D0EXAMPLE1"}, {"channel": "D0EXAMPLE2"}, {"to": "general"},
    {"to": "boomchan"}, {"to": "Avery Blake"}, {"to": "UBOOM0001"},
    {"channel": "  ", "to": "U0EXAMPLE1"}, "not-a-dict",
]


@pytest.mark.parametrize("api_on", [True, False])
def test_label_for_identical(monkeypatch, api_on):
    api = _TApi() if api_on else None
    monkeypatch.setattr(old_target, "_slack_api", lambda: api)
    monkeypatch.setattr(new_target, "_slack_api", lambda: api)
    old_target.reset()
    new_target.reset()
    for m in _TARGET_METAS:
        assert new_target.target_of(m) == old_target.target_of(m)
        assert new_target.label_for(m) == old_target.label_for(m), m
        raw = old_target.target_of(m)
        assert new_target.classify(raw) == old_target.classify(raw)
    # and the generic projection tasks.py now calls
    for m in _TARGET_METAS:
        assert app_targets.label_for("slack", m) == old_target.label_for(m)


@pytest.mark.parametrize("api_on", [True, False])
def test_humanize_body_identical(monkeypatch, api_on):
    api = _TApi() if api_on else None
    monkeypatch.setattr(old_target, "_slack_api", lambda: api)
    monkeypatch.setattr(new_target, "_slack_api", lambda: api)
    old_target.reset()
    new_target.reset()
    for body in ("", None, "hi <@U0EXAMPLE1> and <@U0EXAMPLE2|self> and "
                 "<@UBOOM0001> and <@UNKNOWN99> and <#C0EXAMPLE1> and "
                 "<@W0EXAMPLE1|blair> and <@U0EXAMPLE1|owner>",
                 "no mentions", "<@U0EXAMPLE1><@U0EXAMPLE1>"):
        assert new_target.humanize_body(body) == old_target.humanize_body(body)
        assert app_targets.humanize_body("slack", body) == \
            old_target.humanize_body(body)


def test_label_memo_is_per_app(monkeypatch):
    """The memo key carries the slug: one app's label for a raw id must never
    answer for another app's."""
    api = _TApi()
    monkeypatch.setattr(new_target, "_slack_api", lambda: api)
    app_targets.reset()
    assert app_targets.label_for("slack", {"to": "U0EXAMPLE1"})["label"] == "Avery Q"
    assert ("slack", "U0EXAMPLE1") in app_targets._memo
    assert app_targets.label_for("email", {"to": "U0EXAMPLE1"}) is None
    assert not app_targets.has_labels("email")
    assert app_targets.has_labels("slack")
    assert app_targets.humanize_body("email", "<@U0EXAMPLE1>") == "<@U0EXAMPLE1>"


# ---------------------------------------------------------------------------
# 5. the generic half names no provider; plugin resolution is derived
# ---------------------------------------------------------------------------

GENERIC = ["neo/core/outbound.py", "neo/core/outbound_gate.py",
           "neo/core/card_view.py", "neo/core/app_plugins.py",
           "neo/domain/app_targets.py"]


@pytest.mark.parametrize("rel", GENERIC)
def test_generic_half_never_names_slack(rel):
    text = (ROOT / rel).read_text()
    assert "slack" not in text.lower(), rel


def test_old_modules_are_gone():
    for rel in ("neo/core/slack_transmit.py", "neo/core/slack_gate.py",
                "neo/core/slack_cards.py", "neo/domain/slack_target.py"):
        assert not (ROOT / rel).exists(), rel


def test_plugin_resolution_is_derived(monkeypatch, tmp_path):
    app_plugins.reset()
    assert app_plugins.plugin("slack").SLUG == "slack"
    for bad in (None, 3, "", "Slack", "../slack", "slack.transmit",
                "slack/target", "x" * 50, "os"):
        assert app_plugins.plugin(bad) is None, bad
    # no SHIPPED record → no plugin, even when the module exists
    monkeypatch.setattr(app_plugins, "_RECORDS", tmp_path)
    app_plugins.reset()
    assert app_plugins.plugin("slack") is None
    assert "slack" not in app_plugins._cache     # unshipped is never cached
    # a module that does not declare the slug it was asked for is refused
    (tmp_path / "slack.json").write_text("{}")
    import neo.domain.app_plugins.slack as real
    monkeypatch.setattr(real, "SLUG", "email")
    app_plugins.reset()
    assert app_plugins.plugin("slack") is None
    assert app_plugins.hook("slack", "resolve_target") is None
    monkeypatch.setattr(real, "SLUG", "slack")
    app_plugins.reset()
    assert app_plugins.hook("slack", "resolve_target") is real.resolve_target
    app_plugins.reset()


def test_malformed_slug_never_reaches_import(monkeypatch):
    """The slug guard holds on its own: even with every record "shipped", a
    malformed slug is never handed to importlib and never cached."""
    imported = []
    monkeypatch.setattr(app_plugins, "_shipped", lambda s: True)
    monkeypatch.setattr(app_plugins.importlib, "import_module",
                        lambda name: imported.append(name))
    app_plugins.reset()
    for bad in ("Slack", "../slack", "slack.transmit", "slack\n", "_x",
                "x" * 42, "a"):
        assert app_plugins.plugin(bad) is None
    assert imported == [] and app_plugins._cache == {}
    app_plugins.reset()


def test_no_plugin_for_a_shipped_record_without_one(monkeypatch, tmp_path):
    """A shipped record with no capability module is "no plugin", and the
    door's hooks answer None for it -- never an error."""
    (tmp_path / "slack.json").write_text("{}")
    (tmp_path / "email.json").write_text("{}")
    monkeypatch.setattr(app_plugins, "_RECORDS", tmp_path)
    app_plugins.reset()
    assert app_plugins.plugin("email") is None
    assert app_plugins.hook("email", "resolve_target") is None
    assert app_plugins.plugin("slack").SLUG == "slack"
    app_plugins.reset()


def test_card_view_is_provider_free():
    meta = {"type": "email", "subject": "S", "to": "a@b.c", "body": "x"}
    v = card_view.view(kind="draft", meta=meta,
                       task_number=4, draft_id="d", app_base_url="https://h/", mark="f00d")
    assert v == {"title": "✉️ S", "body": "To: a@b.c\nx",
                 "primary": {"label": "Send",
                             "value": card_view.action_value(
                                 4, "d", "f00d")},
                 "link": {"label": v["link"]["label"],
                          "url": "https://h/app/tasks/4"}}
    assert card_view.view(kind="nope", meta={}, task_number=1,
                          draft_id="d") is None


# ---------------------------------------------------------------------------
# 6. S2 leftovers
# ---------------------------------------------------------------------------

def test_org_token_legacy_secret_order(monkeypatch):
    from neo.domain import app_credentials as ac
    from neo.core import app_secrets

    vault = {}
    monkeypatch.setattr(app_secrets, "get", lambda name: vault.get(name))
    monkeypatch.setenv("S3_TEST_ENV", "xoxb-from-env")
    tok = lambda: ac.org_token("slack", "bot", env_fallback="S3_TEST_ENV",
                               legacy_secret="legacy:name")
    assert tok() == "xoxb-from-env"
    vault["legacy:name"] = "  xoxb-legacy  "
    assert tok().strip() == "xoxb-legacy"
    vault["app:slack:bot"] = "xoxb-derived"
    assert tok() == "xoxb-derived"
    # a vault value that does not match the declared prefix is not a token
    vault["app:slack:bot"] = "garbage"
    assert tok().strip() == "xoxb-legacy"
    # an UNDECLARED credential never reads the derived vault name
    vault["app:slack:nope"] = "xoxb-sneaky"
    monkeypatch.delenv("S3_TEST_ENV")
    assert not ac.org_token("slack", "nope")


@pytest.mark.parametrize("name,expect", [
    ("slack_enabled", True), ("../slack_enabled", False),
    ("/etc/passwd", False), ("", False), (None, False), ("a/b", False),
    ("slack_enabled\n", False),
])
def test_org_flag_on_reads_only_a_bare_shipped_name(monkeypatch, tmp_path,
                                                    name, expect):
    from neo.domain import app_credentials as ac, app_seed

    (tmp_path / "slack_enabled").write_text("1")
    (tmp_path.parent / "slack_enabled").write_text("1")
    seeds = {"slack": {"spec": {"slug": "slack", "flag_file": name}}}
    monkeypatch.setattr(app_seed, "seeds", lambda: seeds)
    assert ac.org_flag_on("slack", creds_dir=tmp_path) is expect
    assert ac.org_flag_on("nosuch", creds_dir=tmp_path) is False


def test_org_flag_on_follows_the_shipped_slack_record(tmp_path):
    from neo.domain import app_credentials as ac, app_seed

    name = ((app_seed.seeds().get("slack") or {}).get("spec") or {}).get("flag_file")
    assert name, "the slack record ships a flag_file"
    assert ac.org_flag_on("slack", creds_dir=tmp_path) is False
    (tmp_path / name).write_text("")
    assert ac.org_flag_on("slack", creds_dir=tmp_path) is True


def test_contacts_reads_slack_status_through_the_accessor(monkeypatch):
    for p in ("neo/web/routes/contacts.py", "neo/domain/app_plugins/slack/__init__.py",
              "neo/domain/app_plugins/slack/contacts.py"):
        assert "slack_enabled" not in (ROOT / p).read_text()
    from neo.core import app_capabilities
    from neo.domain import app_credentials
    slack = next(s for s in app_capabilities.contact_sources() if s.source == "slack")
    for on in (True, False):
        monkeypatch.setattr(app_credentials, "org_flag_on", lambda slug, on=on: on and slug == "slack")
        assert slack.connected("a@b.c") is on


def test_triage_token_is_lazy_and_record_driven(monkeypatch):
    src = (ROOT / "neo/domain/triage.py").read_text()
    assert 'os.environ["SLACK_BOT_TOKEN"]' not in src
    from neo.domain import app_credentials as ac
    from neo.domain import triage

    seen = []
    monkeypatch.setattr(ac, "org_token",
                        lambda *a, **k: seen.append((a, k)) or "xoxb-t")
    assert triage._bot_token() == "xoxb-t"
    # the record-driven accessor is asked FIRST; the shared Slack-apps door then
    # checks it still works (and falls to the org's other app if revoked)
    assert seen[0] == (("slack", "bot"), {"env_fallback": "SLACK_BOT_TOKEN"})


def test_slack_apps_tokens_have_no_direct_env_read():
    src = (ROOT / "neo/channels/slack/apps.py").read_text()
    for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"):
        assert f'os.environ.get("{name}"' not in src
        assert f'os.environ["{name}"]' not in src


# --- the manifest: ONE source, two consumers -------------------------------

def test_hand_synced_manifest_is_gone():
    stray = [p for p in (ROOT / "neo").rglob("slack_app_manifest.json")
             if p.parent != FROZEN]
    assert not stray, stray


def test_template_serves_wizard_and_human_paste_identically(capsys):
    """The setup wizard (POST /api/setup/slack/manifest → render_manifest)
    and the human paste (``python3 -m neo.domain.app_setup manifest slack``,
    docs/channels/slack_app_setup.md) render the SAME bytes from the ONE template, and
    that render still carries everything the deleted file did."""
    from neo.domain import app_setup

    origin = "https://neo.acme.org"
    for fmt, flag in (("json", ["--json"]), ("yaml", [])):
        wizard = app_setup.render_manifest("slack", origin, org_name="Acme",
                                           fmt=fmt)
        assert app_setup.main(["manifest", "slack", "--origin", origin,
                               "--org", "Acme", *flag]) == 0
        cli = capsys.readouterr().out
        assert cli.rstrip("\n") == wizard.rstrip("\n")
    assert app_setup.main(["manifest", "slack", "--origin", "ftp://x"]) == 2
    assert app_setup.main(["manifest", "no_such_app", "--origin", origin]) == 2

    new = json.loads(app_setup.render_manifest("slack", origin, fmt="json"))
    old = json.loads((FROZEN / "slack_app_manifest.json").read_text())

    def leaves(d, p=""):
        if isinstance(d, dict):
            for k, v in d.items():
                yield from leaves(v, f"{p}/{k}")
        elif isinstance(d, list) and all(not isinstance(x, (dict, list))
                                         for x in d):
            yield p, set(d)
        else:
            yield p, json.dumps(d, sort_keys=True)

    have = dict(leaves(new))
    for path, val in leaves(old):
        assert path in have, f"template dropped {path}"
        if isinstance(val, set):
            assert val <= have[path], f"{path} lost {val - have[path]}"
        else:
            assert have[path] == val, path
