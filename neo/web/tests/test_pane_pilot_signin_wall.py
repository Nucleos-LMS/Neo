"""Pane Pilot at a sign-in wall, in the background.

Origin: a background ``pane_pilot`` reached Google's "Verify it's
you" password page (accounts.google.com/v3/signin/challenge/pwd), its
checker model failed, and the thread woke to "Needs the human: The pilot
model is unavailable" — the agent wrote prose, no card, no link to the live
pane, and nothing resumed once the password was typed.

Proves, on the real ``_start_bg_pilot`` with a fake driver and store:
  * a wall posts a "pane" card server-side (task, tab, device, url, ask),
    pushes + bells the REQUESTER, wakes the thread with the same marker;
  * the watcher only READS the pane URL and resumes once it leaves the wall
    — not on the wall itself, not on the next wall (2FA) page;
  * the resumed run asks for the wheel (wait_for_control), never takes it;
  * status goes waiting_on_you → resumed → done, the card follows;
  * a second run while one waits on a wall is refused (pilot_running);
  * a watch that times out says so and marks the card expired;
  * a model outage is retried here and its wake never asks the human;
  * auto-vault picks only the requester's own single Neo-vault login.
"""
import asyncio
import json
import pathlib
import sys
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.core import claude_tools as ct  # noqa: E402
from neo.core import pane_pilot as pp  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402

TASK = 4180
REQ = "owner@example.com"
WALL_URL = "https://accounts.google.com/v3/signin/challenge/pwd?TL=abc"


class Store:
    def __init__(self):
        self.rows: list[dict] = []

    def append_vulcan_message(self, **kw):
        self.rows.append(kw)
        return len(self.rows)

    def get_task(self, tn):
        return {"task_number": tn, "title": "Sign in to Google", "owner_email": REQ}

    def cards(self):
        return [json.loads(r["draft_meta_json"]) for r in self.rows if r.get("kind") == "draft"]


@pytest.fixture
def env(monkeypatch):
    bs._BG_PILOTS.clear()
    store = Store()
    app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
    page = {"url": WALL_URL}
    wakes: list[str] = []
    notes: list[tuple] = []
    statuses: list[tuple] = []
    calls: list[dict] = []
    script: list[dict] = []

    async def pilot(req):
        calls.append(dict(req))
        out = script.pop(0) if script else {"ok": True, "summary": "Inbox open.",
                                             "final_url": "https://mail.google.com/"}
        return (200 if out.get("ok") else 422), out

    async def pilot_status(stage, msg):
        statuses.append((stage, msg))

    drv = {"requester": REQ, "pilot": pilot, "tab": lambda: "TAB-7",
           "url": lambda: page["url"], "pilot_status": pilot_status,
           "runtime": "desktop", "device_id": "dev-1", "device": "Owners-MacBook-Air.local",
           "platform": "web"}
    monkeypatch.setitem(bs._PANE_DRIVERS, TASK, drv)
    monkeypatch.setattr(bs, "_pane_browser", lambda tn, who: {
        "runtime": "desktop", "device_id": "dev-1", "device": "Owners-MacBook-Air.local"})
    monkeypatch.setattr(bs, "_wake_thread",
                        lambda app, tn, who, text: wakes.append(text) or True)
    monkeypatch.setattr(bs, "_notify_wall",
                        lambda app, tn, who, card: notes.append((tn, who, card["draft_id"]))
                        or {"push": 1, "bell": True})
    monkeypatch.setattr(bs, "_WALL_POLL_SECS", 0.01)
    monkeypatch.setattr(bs, "_WALL_WATCH_SECS", 5.0)
    monkeypatch.setattr(bs, "_MODEL_RETRY_DELAYS", (0.0, 0.0))
    return types.SimpleNamespace(app=app, store=store, page=page, wakes=wakes, notes=notes,
                                 statuses=statuses, calls=calls, script=script, drv=drv)


def _wall_out(url=WALL_URL):
    wall = pp.wall_from_url(url)
    assert wall is not None
    return {"ok": False, "needs_human": wall["ask"], "summary": wall["ask"], "wall": wall,
            "final_url": url}


async def _settle(pred, n=500):
    for _ in range(n):
        if pred():
            return True
        await asyncio.sleep(0.01)
    return False


def test_wall_posts_card_notifies_watches_and_resumes_by_itself(env):
    env.script.append(_wall_out())

    async def go():
        resp = bs._start_bg_pilot(env.app, TASK, REQ, env.drv,
                                  {"goal": "Open Gmail", "wait_for_control": 0})
        assert resp.status_code == 202
        assert await _settle(lambda: bs._BG_PILOTS[(TASK, REQ)]["state"] == "waiting_on_you"
                             and env.wakes)
        run = bs._BG_PILOTS[(TASK, REQ)]
        # The card is in the thread SERVER-SIDE: that exact live tab.
        card = env.store.cards()[-1]
        assert card["type"] == "pane" and card["draft_id"] == f"pane-{run['id']}"
        assert card["task"] == TASK and card["tab"] == "TAB-7"
        assert card["runtime"] == "desktop" and card["device"] == "Owners-MacBook-Air.local"
        assert card["kind"] == "password" and card["site"] == "accounts.google.com"
        assert card["url"] == WALL_URL and card["state"] == "waiting_on_you"
        # The requester is pushed.
        assert env.notes == [(TASK, REQ, card["draft_id"])]
        # The wake carries the SAME card as a parseable marker, says Neo resumes.
        wake = env.wakes[0]
        _clean, drafts = ct.parse_draft_cards(wake)
        assert drafts and drafts[0]["draft_id"] == card["draft_id"]
        assert drafts[0]["type"] == "pane"
        assert "continues" in wake and "do NOT ask them to reply 'signed in'" in wake
        assert "Needs the human" not in wake
        # A second run while one waits on the wall is refused.
        again = bs._start_bg_pilot(env.app, TASK, REQ, env.drv, {"goal": "x"})
        assert again.status_code == 409
        # Still on the wall: no resume. A 2FA page is still a wall: no resume.
        await asyncio.sleep(0.08)
        env.page["url"] = "https://accounts.google.com/v3/signin/challenge/totp?TL=abc"
        await asyncio.sleep(0.08)
        assert len(env.calls) == 1 and run["state"] == "waiting_on_you"
        # The human gets past it: Neo continues on its own.
        env.page["url"] = "https://mail.google.com/mail/u/0/"
        assert await _settle(lambda: run["state"] == "done")
        await run["_task"]
        return run

    run = asyncio.run(go())
    assert len(env.calls) == 2
    # The resumed run ASKS for the wheel; it never takes it.
    assert env.calls[1]["wait_for_control"] >= 120
    assert env.calls[0]["wait_for_control"] == 0
    assert [s for s, _m in env.statuses] == ["waiting_on_you", "resumed", "done"]
    assert run["transitions"] == ["waiting_on_you", "resumed", "done"]
    states = [c["state"] for c in env.store.cards()]
    assert states == ["waiting_on_you", "resumed", "done"]
    final = env.wakes[-1]
    assert "Pane Pilot finished" in final and "resumed by itself" in final
    assert run["result"]["ok"] is True


def test_watch_times_out_and_says_so(env, monkeypatch):
    monkeypatch.setattr(bs, "_WALL_WATCH_SECS", 0.1)
    env.script.append(_wall_out())

    async def go():
        bs._start_bg_pilot(env.app, TASK, REQ, env.drv, {"goal": "Open Gmail"})
        run = bs._BG_PILOTS[(TASK, REQ)]
        await run["_task"]
        return run

    run = asyncio.run(go())
    assert run["state"] == "failed" and run["result"]["error"] == "wall_timeout"
    assert len(env.calls) == 1  # never drove past the wall itself
    assert env.store.cards()[-1]["state"] == "expired"
    assert [s for s, _m in env.statuses] == ["waiting_on_you", "expired", "stopped"]
    assert "stopped watching" in env.wakes[-1].lower()


def test_model_outage_is_retried_and_never_asks_the_human(env):
    down = {"ok": False, "error": pp.MODEL_DOWN, "needs_human": None,
            "summary": "The pilot's model didn't answer (timeout). Neo will retry."}
    env.script.extend([dict(down), dict(down), dict(down)])

    async def go():
        bs._start_bg_pilot(env.app, TASK, REQ, env.drv, {"goal": "Open Gmail"})
        run = bs._BG_PILOTS[(TASK, REQ)]
        await run["_task"]
        return run

    run = asyncio.run(go())
    assert len(env.calls) == 1 + len(bs._MODEL_RETRY_DELAYS)
    assert run["bg_retries"] == len(bs._MODEL_RETRY_DELAYS)
    assert env.store.cards() == [] and env.notes == []  # no card, no push
    wake = env.wakes[-1]
    assert "model was unavailable" in wake and "Do NOT ask the user" in wake
    assert "Needs the human" not in wake
    assert "retrying" in [s for s, _m in env.statuses]


def test_model_outage_then_recovery_finishes(env):
    env.script.extend([{"ok": False, "error": pp.MODEL_DOWN, "needs_human": None}])

    async def go():
        bs._start_bg_pilot(env.app, TASK, REQ, env.drv, {"goal": "Open Gmail"})
        run = bs._BG_PILOTS[(TASK, REQ)]
        await run["_task"]
        return run

    run = asyncio.run(go())
    assert run["state"] == "done" and len(env.calls) == 2
    assert "Pane Pilot finished" in env.wakes[-1]


def test_left_wall():
    wall = pp.wall_from_url(WALL_URL)
    assert not bs._left_wall(None, wall)
    assert not bs._left_wall(WALL_URL, wall)
    assert not bs._left_wall("https://accounts.google.com/v3/signin/challenge/ipp", wall)
    assert not bs._left_wall("https://login.microsoftonline.com/common/oauth2", wall)
    assert bs._left_wall("https://myaccount.google.com/", wall)
    # A wall read off the PAGE (a password form at a URL that isn't wall-
    # shaped): the same page is still the wall; another page is past it.
    page_wall = {"kind": "password", "site": "app.example.com",
                 "url": "https://app.example.com/settings/security"}
    assert not bs._left_wall("https://app.example.com/settings/security", page_wall)
    assert not bs._left_wall("https://app.example.com/settings/security#pw", page_wall)
    assert bs._left_wall("https://app.example.com/dashboard", page_wall)


def test_notify_wall_pushes_and_bells_the_requester(monkeypatch):
    from neo.core import notify_user as nu
    from neo.web.routes import push
    sent, bells = [], []
    monkeypatch.setattr(push, "notify_user",
                        lambda store, who, title, body, url="/": sent.append((who, url)) or 1)
    monkeypatch.setattr(nu, "notify_blocked", lambda store, **kw: bells.append(kw) or True)
    app = types.SimpleNamespace(state=types.SimpleNamespace(store=Store()))
    out = bs._notify_wall(app, TASK, "someone@example.com",
                          {"title": "Sign in to accounts.google.com", "ask": "Enter it."})
    assert out == {"push": 1, "bell": True}
    assert sent == [("someone@example.com", f"/app/tasks/{TASK}")]
    assert bells[0]["to_email"] == "someone@example.com" and bells[0]["task_number"] == TASK


# --- auto-vault policy ------------------------------------------------------

def _meta(meta):
    if isinstance(meta, Exception):
        raise meta
    return meta


def _fake_vault(monkeypatch, entries, meta):
    from neo.core import vault as real
    from neo.web.routes import vault as vr
    fake = types.SimpleNamespace(
        is_provisioned=lambda: True,
        list_entries=lambda kind=None, owner=None, owner_is_primary=False: [
            e for e in entries
            if (owner is None or e.get("owner") == owner) and e.get("kind") == kind],
        import_meta=lambda owner, owner_is_primary=False: _meta(meta),
        _host_of=real._host_of)
    monkeypatch.setattr(vr, "_vault_module", lambda: fake)
    monkeypatch.setattr(vr, "_is_primary", lambda email: False)


def _login(i, url, owner=REQ, pw=True):
    return {"id": i, "kind": "login", "owner": owner, "url": url, "urls": [],
            "label": f"L{i}", "has_password": pw, "has_totp": False}


def test_auto_vault_uses_the_one_own_neo_entry(monkeypatch):
    _fake_vault(monkeypatch, [_login("a", "https://accounts.google.com"),
                              _login("z", "https://github.com")],
                {"a": {"source": ""}, "z": {"source": ""}})
    got = bs._vault_entry_for_site(REQ, "accounts.google.com")
    assert got == {"entry_id": "a", "has_totp": False, "label": "La"}


def test_auto_vault_matches_the_registrable_domain(monkeypatch):
    _fake_vault(monkeypatch, [_login("a", "https://mail.google.com")], {"a": {"source": ""}})
    assert bs._vault_entry_for_site(REQ, "accounts.google.com")["entry_id"] == "a"


def test_bitwarden_entry_is_ask_first(monkeypatch):
    _fake_vault(monkeypatch, [_login("a", "https://accounts.google.com")],
                {"a": {"source": "bitwarden"}})
    got = bs._vault_entry_for_site(REQ, "accounts.google.com")
    assert "entry_id" not in got and got["hint"]["reason"] == "ask_first"


def test_unknown_source_is_ask_first(monkeypatch):
    _fake_vault(monkeypatch, [_login("a", "https://accounts.google.com")], OSError("x"))
    got = bs._vault_entry_for_site(REQ, "accounts.google.com")
    assert "entry_id" not in got and got["hint"]["reason"] == "ask_first"


def test_two_matches_is_a_hint_not_a_guess(monkeypatch):
    _fake_vault(monkeypatch, [_login("a", "https://accounts.google.com"),
                              _login("b", "https://accounts.google.com")],
                {"a": {"source": ""}, "b": {"source": ""}})
    got = bs._vault_entry_for_site(REQ, "accounts.google.com")
    assert "entry_id" not in got and got["hint"]["count"] == 2


def test_someone_elses_entry_is_never_used(monkeypatch):
    _fake_vault(monkeypatch, [_login("a", "https://accounts.google.com", owner="x@example.com")],
                {})
    assert bs._vault_entry_for_site(REQ, "accounts.google.com") is None


def test_no_match_or_no_password_is_none(monkeypatch):
    _fake_vault(monkeypatch, [_login("a", "https://github.com"),
                              _login("b", "https://accounts.google.com", pw=False)],
                {"a": {"source": ""}, "b": {"source": ""}})
    assert bs._vault_entry_for_site(REQ, "login.microsoftonline.com") is None
    assert bs._vault_entry_for_site(REQ, "accounts.google.com") is None


def test_pane_card_policy_file_exists_and_names_the_marker():
    from neo.core import shared_prompts as sp
    text = sp.card_policy("pane")
    assert '"type":"pane"' in text and "verbatim" in text.lower()
    assert "pilot_model_unavailable" in text


def test_pane_is_never_a_pending_card():
    from neo.core import context_compact as cc
    assert "pane" in cc._NEVER_PENDING_TYPES
