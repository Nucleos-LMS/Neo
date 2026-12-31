"""The spend collector: who paid, what it cost, and counting a response once.

The card on Home is only worth having if these three are right, and each one
has already been wrong in production:

* WHO PAID comes from the router's own per-turn ledger (seat_meter_log).
  The cache-write signature (1h = seat, 5m = key) is still recorded per
  minute, but it misattributes about half the seat's spend to
  the key, so the dollars are split as: seat = ledger, key = total - seat.
* ONE RESPONSE SPANS MANY JSONL LINES. Counting lines instead of message ids
  inflates every figure (and once reported 0% tool parallelism).
* A 1-HOUR CACHE WRITE COSTS 2x BASE, not 1.25x. Pricing seat writes at the
  5-minute rate under-reported what the seat was worth by ~35%.

Imported by path from THIS tree, never a fixed install path: the promotion gate runs
the suite in a detached worktree, and a pinned path would measure the
deployed collector instead of the candidate.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load(tmp_path, monkeypatch, **env):
    """A fresh import of tools/spendmon.py with its state pointed at tmp."""
    monkeypatch.setenv("SPENDMON_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "unused.db"))
    monkeypatch.setenv("SPENDMON_PROJECTS", str(tmp_path / "projects"))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location(
        "spendmon_under_test", ROOT / "tools" / "spendmon.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["spendmon_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def _resp(mid, *, model="claude-opus-5", w5=0, w1=0, out=100, when=None,
          session="s1", cwd="/tmp/ws"):
    usage = {"input_tokens": 10, "cache_read_input_tokens": 0,
             "output_tokens": out,
             "cache_creation": {"ephemeral_5m_input_tokens": w5,
                                "ephemeral_1h_input_tokens": w1}}
    return {"type": "assistant", "timestamp": when, "sessionId": session,
            "cwd": cwd, "message": {"id": mid, "model": model, "usage": usage}}


@pytest.fixture()
def mon(tmp_path, monkeypatch):
    return _load(tmp_path, monkeypatch, SPENDMON_APP_VIEWER="viewer@example.com")


def test_one_hour_cache_write_is_priced_at_double(mon):
    """A seat write is 2x base. At 1.25x the seat looks ~35% cheaper than it is."""
    usage = {"input_tokens": 0, "output_tokens": 0}
    base = mon.price("claude-opus-5")[0]
    assert mon.cost_of("claude-opus-5", usage, 0, 1_000_000) == pytest.approx(base * 2.0)
    assert mon.cost_of("claude-opus-5", usage, 1_000_000, 0) == pytest.approx(base * 1.25)


def test_cache_signature_is_the_meter(mon, tmp_path):
    """1h-only -> the seat; 5m-only -> the invoice. The only honest discriminator."""
    now = mon.datetime.now(mon.PT)
    ts = now.isoformat()
    p = tmp_path / "run.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in [
        _resp("m-seat", w1=5000, when=ts, session="seat-sess"),
        _resp("m-key", w5=5000, when=ts, session="key-sess"),
    ]) + "\n")
    with p.open() as fh:
        mon.ingest(str(p), fh, 0)
    slot = int(mon.datetime.fromisoformat(ts).timestamp() // 60)
    assert set(mon.minutes[slot]) == {"seat", "api"}
    assert mon.minutes[slot]["seat"][2] == 1
    assert mon.minutes[slot]["api"][2] == 1


def test_a_response_with_no_write_inherits_its_session(mon, tmp_path):
    """A session is one process with one credential; the cold first call classifies it."""
    ts = mon.datetime.now(mon.PT).isoformat()
    p = tmp_path / "run.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in [
        _resp("m1", w1=5000, when=ts, session="S"),
        _resp("m2", when=ts, session="S"),          # warm: no write at all
    ]) + "\n")
    with p.open() as fh:
        mon.ingest(str(p), fh, 0)
    slot = int(mon.datetime.fromisoformat(ts).timestamp() // 60)
    assert mon.minutes[slot]["seat"][2] == 2
    assert "api" not in mon.minutes[slot]


def test_the_same_message_id_is_counted_once(mon, tmp_path):
    """One API response spans many jsonl lines — dedupe by message id or every
    figure on the card is inflated."""
    ts = mon.datetime.now(mon.PT).isoformat()
    p = tmp_path / "run.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in [
        _resp("same", w5=1000, when=ts), _resp("same", w5=1000, when=ts),
        _resp("same", w5=1000, when=ts),
    ]) + "\n")
    with p.open() as fh:
        _, n = mon.ingest(str(p), fh, 0)
    assert n == 1


def test_scan_resumes_at_the_byte_offset(mon, tmp_path):
    """The tree is gigabytes: a tick reads only what was appended."""
    proj = tmp_path / "projects" / "a-project"
    proj.mkdir(parents=True)
    f = proj / "run.jsonl"
    ts = mon.datetime.now(mon.PT).isoformat()
    f.write_text(json.dumps(_resp("one", w5=1000, when=ts)) + "\n")
    assert mon.scan(first=True) == 1
    assert mon.scan() == 0                      # nothing appended, nothing read
    with f.open("a") as fh:
        fh.write(json.dumps(_resp("two", w5=1000, when=ts)) + "\n")
    assert mon.scan() == 1


def test_the_viewer_defaults_to_this_deployment_s_super_admin(tmp_path, monkeypatch):
    """Whose scope the thread panel lands in is deployment DATA, read from the
    users table — never a name written into the source."""
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE users (email TEXT, role TEXT, created_at INT)")
    con.executemany("INSERT INTO users VALUES (?,?,?)",
                    [("member@example.com", "member", 1),
                     ("boss@example.com", "owner", 2),
                     ("second@example.com", "super_admin", 3)])
    con.commit(); con.close()
    monkeypatch.delenv("SPENDMON_APP_VIEWER", raising=False)
    mod = _load(tmp_path, monkeypatch, NEO_STATE_DB=str(db))
    assert mod.APP_VIEWER == "boss@example.com"


def test_the_collector_rides_the_tick_and_is_not_a_second_daemon(mon):
    """Durability comes from the loop that already survives a reboot.

    A nohup process in a task workspace died the moment its turn ended and
    the card froze for three hours. The answer to that is NOT a second
    always-on process -- it is the automations loop the web app already runs with
    Restart=always behind the stall watchdog. Both halves are asserted here
    because either one alone is the bug: a mode nothing spawns never runs,
    and a spawn naming a mode that does not exist is a silent no-op.
    """
    assert hasattr(mon, "once"), "the tick needs a single-pass entry point"
    app = (ROOT / "neo" / "web" / "app.py").read_text()
    assert '"poll", "apps", "meetings", "spend"' in app
    autos = (ROOT / "neo" / "web" / "automations.py").read_text()
    assert 'if mode == "spend":' in autos
    assert not (ROOT / "tools" / "echo-spendmon.service").exists(), \
        "the unit was replaced by the tick -- two schedulers would double-write"


def test_state_lands_where_the_tick_s_user_can_write_it(tmp_path, monkeypatch):
    """Under the repo's untracked data dir, not /var/lib.

    A /var/lib path needs a root install step, and the whole point of this
    shape is that there isn't one. If this ever moves back, every tick starts
    from a cold 2.8 GB baseline instead of resuming at its byte offset
    (measured: 6.1s cold, 0.2s warm). Loaded with the override DELETED, since
    the thing under test is the default.
    """
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "unused.db"))
    monkeypatch.setenv("SPENDMON_PROJECTS", str(tmp_path / "projects"))
    monkeypatch.delenv("SPENDMON_STATE", raising=False)
    spec = importlib.util.spec_from_file_location(
        "spendmon_state_default", ROOT / "tools" / "spendmon.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["spendmon_state_default"] = mod
    spec.loader.exec_module(mod)
    from neo.core import paths
    assert mod.STATE == str(paths.web_data_dir() / "spendmon-state.json"), mod.STATE


# ---- the seat is published FROM THE ROUTER, never from spendmon's own SQL ----
@pytest.mark.parametrize("answer,state,parked,free_at", [
    (("ready", 0), "ready", False, 0),
    (("parked", 4102444800), "parked", True, 4102444800),
    (("unavailable", 0), "unavailable", False, 0),
    (RuntimeError("store down"), "unknown", False, 0),
])
def test_seat_fields_come_from_the_router(mon, monkeypatch, answer, state, parked, free_at):
    from neo.core import spawn_options as so
    calls = []

    def fake(requester, store, **kw):
        calls.append(requester)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(so, "seat_gate_state", fake)
    monkeypatch.setattr(so, "_router_store", lambda s: object())
    seat = mon.build_snapshot()[0]["seat"]
    assert calls == ["viewer@example.com"]
    assert seat["state"] == state
    assert seat["parked"] is parked
    assert seat["free_at"] == free_at
    assert seat["resets_at"] == answer[1] if not isinstance(answer, Exception) else seat["resets_at"] == 0


def test_spendmon_has_no_seat_sql_of_its_own():
    assert "user_seat_auth" not in (ROOT / "tools" / "spendmon.py").read_text()


# ---- Dollars split by the LEDGER, cap read not typed ------------
def _ledger_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE seat_meter_log (id INTEGER PRIMARY KEY, ts INT,"
                " user_email TEXT, task_number INT, source TEXT, meter TEXT,"
                " input_tokens INT, cost_usd REAL, rate_limited INT, detail TEXT)")
    con.executemany("INSERT INTO seat_meter_log (ts, user_email, meter, cost_usd)"
                    " VALUES (?,?,?,?)", rows)
    con.commit(); con.close()


def test_seat_dollars_come_from_the_ledger_and_key_is_the_rest(tmp_path, monkeypatch):
    """Transcripts give the TOTAL; the router's ledger says what the seat paid.

    The old cache heuristic disagreed with the ledger, and the ledger matched
    the provider's cost report."""
    db = tmp_path / "state.db"
    t = 1_800_000_000
    _ledger_db(db, [(t + 30, "a@x", "seat", 7.0), (t + 90, "a@x", "api", 99.0),
                    (t + 7200, "a@x", "seat", 50.0)])
    mon = _load(tmp_path, monkeypatch, NEO_STATE_DB=str(db),
                SPENDMON_APP_VIEWER="a@x")
    assert mon.load_ledger(since=0) == 2          # api rows are not seat
    # the heuristic called ALL of this minute "api"; the ledger knows better
    mon.minutes[t // 60]["api"] = [10.0, 0, 1]
    key, seat, total = mon.split(t - 60, t + 3600)
    assert (key, seat, total) == (pytest.approx(3.0), 7.0, pytest.approx(10.0))
    # a seat turn finishing in a window with less transcript spend clamps at 0
    key, seat, _ = mon.split(t + 7000, t + 7300)
    assert key == 0.0 and seat == 50.0


def test_no_cap_is_invented(mon):
    """The limit is read, never hard-coded, because it can change.
    No env -> no cap, no budget, and the card never says $1,000."""
    assert mon.CAP_MONTH is None
    snap = mon.build_snapshot()[0]
    assert snap["month"]["cap"] is None and snap["today"]["budget"] is None
    feed = json.dumps(mon.build_feed(0, 0))
    assert "1,000" not in feed and "not invoiced" not in feed
    assert "off the invoice" not in feed


def test_an_explicit_cap_is_still_honoured(tmp_path, monkeypatch):
    mod = _load(tmp_path, monkeypatch, SPENDMON_CAP_MONTH="1234",
                SPENDMON_APP_VIEWER="v@x")
    assert mod.CAP_MONTH == 1234.0
    assert mod.build_snapshot()[0]["month"]["cap_source"] == "SPENDMON_CAP_MONTH"


def test_a_parked_seat_reads_org_key_even_if_the_last_minute_looked_like_seat(mon, monkeypatch):
    """A few minutes after parking, the card still said "On your seat"."""
    from neo.core import spawn_options as so
    monkeypatch.setattr(so, "seat_gate_state", lambda r, s, **k: ("parked", 4102444800))
    monkeypatch.setattr(so, "_router_store", lambda s: object())
    now = mon.time.time()
    mon.minutes[int(now // 60)]["seat"] = [5.0, 0, 1]
    snap = mon.build_snapshot()[0]
    assert snap["meter"] == "api" and snap["seat"]["parked"] is True
    feed = mon.build_feed(now, 0)
    assert feed["headline"].startswith("SEAT PARKED")


def test_series_carries_every_window(mon):
    """90m / 1D / 7D / 30D / 1Y / custom are drawn from these three grains."""
    se = mon.build_snapshot()[0]["series"]
    assert len(se["minute"]["seat"]) == len(se["minute"]["cc"]) == 120
    assert len(se["hour"]["seat"]) == 45 * 24
    assert len(se["day"]["days"]) == len(se["day"]["seat"]) == len(se["day"]["cc"])
    assert se["minute"]["step"] == 60 and se["hour"]["step"] == 3600


def test_router_move_patches_the_card_for_its_own_viewer_only(monkeypatch):
    from neo.core import spawn_options as so
    from neo.domain import app_ui
    box = {"v": json.dumps({"meter": "seat", "seat": {"viewer": "a@x", "state": "ready"}})}
    puts = []
    monkeypatch.setattr(app_ui, "data_get", lambda *a, **k: box["v"])
    monkeypatch.setattr(app_ui, "data_put", lambda slug, key, v, **k: puts.append(json.loads(v)))
    assert so.refresh_spend_card_meter("b@x", "api", 4102444800) is False
    assert puts == []
    assert so.refresh_spend_card_meter("A@x", "api", 4102444800, now=1) is True
    assert puts[0]["meter"] == "api"
    assert puts[0]["seat"]["state"] == "parked" and puts[0]["seat"]["free_at"] == 4102444800


# ---- The card covers every connected model, not only the seat ---
def _spend_db(path, rows, tasks=()):
    """A model_spend ledger built by the real Store, so the feed reads the
    schema production writes (payer column included)."""
    sys.path.insert(0, str(ROOT))
    from neo.core.storage import Store
    st = Store(path, _system_context=True)
    with st._conn() as c:
        st._ensure_model_spend(c)
        for at, prov, model, payer, usd, task in rows:
            c.execute("INSERT INTO model_spend (at, purpose, model, provider, engine,"
                      " task_number, usd, payer) VALUES (?,?,?,?,?,?,?,?)",
                      (at, "external_turn", model, prov, "neo_loop", task, usd, payer))
        for tn, title in tasks:
            c.execute("INSERT OR REPLACE INTO tasks (task_number, thread_ts, session_uuid,"
                      " user_message, started_at, last_active_at, ai_title)"
                      " VALUES (?,?,?,?,0,0,?)", (tn, "t%d" % tn, "u%d" % tn, "hi", title))
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    return con


def test_models_feed_folds_every_provider_and_payer(mon, tmp_path):
    now = int(mon.MONTH0) + 20 * 86400
    rows = [
        (now - 600, "gemini", "gemini-x", "org", 1.50, 7),
        (now - 900, "gemini", "gemini-x", "org", None, 7),          # unpriced
        (now - 3 * 86400, "openai", "gpt-x", "byok:m@example.org", 2.00, 8),
        (now - 1200, "anthropic", "claude-x", "seat:o@example.org", 4.00, 9),
        (now - 1300, "anthropic", "claude-x", "org", 3.00, None),
        (int(mon.MONTH0) - 86400, "gemini", "gemini-x", "org", 99.0, 7),  # last month
    ]
    con = _spend_db(tmp_path / "s.db", rows, tasks=[(7, "Carbon task"), (8, "Astra task")])
    shared, mine = mon.build_models_feed(con, now, connected=["gemini", "openai"])
    mtd, d1 = shared["windows"]["mtd"], shared["windows"]["24h"]
    assert mtd["usd"] == pytest.approx(10.5)          # last month's 99 is excluded
    assert mtd["unpriced_calls"] == 1                 # never a fake $0
    assert mtd["by_provider"]["gemini"]["usd"] == pytest.approx(1.5)
    assert mtd["by_provider"]["openai"]["usd"] == pytest.approx(2.0)
    assert mtd["by_class"] == {
        "external": {"usd": 1.5, "calls": 2, "unpriced_calls": 1},
        "byok": {"usd": 2.0, "calls": 1, "unpriced_calls": 0},
        "seat": {"usd": 4.0, "calls": 1, "unpriced_calls": 0},
        "api": {"usd": 3.0, "calls": 1, "unpriced_calls": 0}}
    assert "openai" not in d1["by_provider"]         # 3 days old: 7d, not 24h
    assert shared["windows"]["7d"]["by_provider"]["openai"]["usd"] == pytest.approx(2.0)
    assert shared["providers"]["gemini"]["connected"] is True
    assert shared["providers"]["anthropic"]["connected"] is True
    assert [t["task"] for t in mine["top_tasks"]] == [9, 8, 7]
    t7 = mine["top_tasks"][2]
    assert t7["title"] == "Carbon task" and t7["providers"] == ["gemini"]
    # titles are someone's work: they never ride in the shared half
    assert "Carbon task" not in json.dumps(shared)


def test_models_feed_rides_the_same_tick(mon, monkeypatch):
    called = []
    monkeypatch.setattr(mon, "scan", lambda *a, **k: 0)
    monkeypatch.setattr(mon, "load_ledger", lambda *a, **k: 0)
    monkeypatch.setattr(mon, "build_feed", lambda *a, **k: {})
    monkeypatch.setattr(mon, "FEED", "")
    monkeypatch.setattr(mon, "build_snapshot", lambda: ({"updated": 1}, []))
    monkeypatch.setattr(mon, "push_snapshot", lambda *a: True)
    monkeypatch.setattr(mon, "save_state", lambda: None)
    monkeypatch.setattr(mon, "models_once", lambda *a: called.append(1) or True)
    assert mon.once()["models"] is True and called == [1]


def test_connected_providers_are_booleans_only(mon, monkeypatch):
    from neo.core import providers
    monkeypatch.setattr(providers, "has_key", lambda p, u=None: p in ("gemini", "openai"))
    assert mon.connected_providers("v@example.org") == ["gemini", "openai"]
