#!/usr/bin/env python3
"""LIVE CLAUDE SPEND MONITOR -> the feed behind the spend dashboard card.

A current-status view, drawn as a live graph like a system monitor. Because it
sits on the Home grid, a card on Home must not be able to freeze quietly. The first copy was a nohup
process in a task workspace and died the moment its turn ended, showing a
3-hour-old figure as if it were live.

WHY THIS IS NOT AN APP SCRIPT: the runtime app sandbox has no filesystem, by
design -- probed as the apps sandbox user, the service user's .claude/projects,
the repo, state.db, .env and the credentials dir ALL read as absent. Reading
Claude Code's own transcripts is exactly what an app script cannot do.

WHY IT IS NOT A UNIT EITHER and not wholly an app
record. Most of this dashboard CAN: the invoice, the daily and
hourly series and the burn trace all come from Anthropic's own cost/usage
report, which publishes bucket_width=1m, and that pull is an app record with
a schedule on it -- no repo code at all. What is left here is only what no
API exposes: the SEAT (OAuth spend never reaches the org report -- measured,
0 ephemeral_1h tokens on a seat-heavy day) and PER-THREAD attribution (the
report groups by model/api_key/workspace, never by a Neo thread).
That residue does not need a second always-on process: it rides the
15-minute automations tick that the web app already runs (Restart=always, behind
the stall watchdog), as `python -m neo.web.automations spend`. A new unit
would have added a service to watch and a root install step to buy a cadence
nobody steers on.

WHAT IT READS (nothing new is instrumented -- these already exist):
  * <service home>/.claude/projects/*/*.jsonl  -- every Claude Code response, with
    its own usage block. Deduped by message.id (ONE response spans many lines).
  * neo.core.spawn_options.seat_gate_state -- seat state, from the router.

WHO PAID (the only honest discriminator, see NOTES.md):
    cache_creation.ephemeral_1h_input_tokens > 0 -> the SEAT (OAuth)
    cache_creation.ephemeral_5m_input_tokens > 0 -> the ORG API KEY (invoice)
A response that writes no cache inherits its SESSION's meter (a session is one
process with one credential), because the first call of a session is always a
cold write and therefore always classifies.

INCREMENTAL BY BYTE OFFSET. The tree is 2.8 GB; a full re-read every tick would
cost more than it measures. The baseline scan walks only files modified since
the start of the invoice month, then each tick reads the appended bytes only.
"""
import glob
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)
from neo.core import paths  # noqa: E402

PT = ZoneInfo("America/Los_Angeles")
PROJ = os.environ.get("SPENDMON_PROJECTS") or os.path.join(
    str(paths.service_home()), ".claude", "projects")
# ONE name for the state DB, the platform's own (NEO_STATE_DB) — the
# same variable org_apps/app_ui resolve. A second name here would let the
# collector read one database and publish into another, which is exactly
# what a smoke run did: it wrote the card into a brand-new
# empty db beside the script and reported success.
DB = os.environ.get("NEO_STATE_DB") or str(paths.state_db_path())
# Byte offsets + the per-minute rollup, so each tick resumes at the byte it
# stopped at instead of re-reading a 2.8 GB tree. Under the web data dir because
# that is already the untracked home for runtime JSON and the tick's own user
# owns it -- a path under /var/lib would need a root install step, which is
# the thing this shape exists to avoid.
STATE = os.environ.get("SPENDMON_STATE", os.path.join(
    str(paths.web_data_dir()), "spendmon-state.json"))
# Optional: a second copy of the same numbers as a task progress-card feed.
# Unset in the unit — it exists for a one-off run inside a task workspace.
FEED = os.environ.get("SPENDMON_FEED", "")

# The org key's monthly ceiling. NOT A CONSTANT: do not
# hard-code a limit, because it can change; check it. No Anthropic
# endpoint this collector can reach publishes the Console spend limit, so the
# default is None -> the card says "cap unknown" instead of gauging against a
# number somebody typed once. SPENDMON_CAP_MONTH remains as an explicit,
# deliberate deployment override; it is never defaulted.
_cap_env = (os.environ.get("SPENDMON_CAP_MONTH") or "").strip()
CAP_MONTH = float(_cap_env) if _cap_env else None
SEAT_WINDOW_SECS = 5 * 3600  # the rolling allowance window
# NO published 5h limit, and volume does not predict the park: it has
# parked at one volume and carried several times that volume unparked.
# So the seat is reported as COVERAGE (share kept off the invoice), not as a
# gauge against an invented ceiling.
POLL = int(os.environ.get("SPENDMON_POLL", "15"))

# ONE price table for the whole repo. tools/backfill_task_cost.py already
# carries it, reconciled against the Console to within 3%, and keyed on the
# family ("opus-5") rather than a full model id — two tables would drift and
# the second one would be the wrong one. This also keeps model ids out of
# this file, which is what neo/web/tests/test_intelligence.py enforces.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from backfill_task_cost import _price as price  # noqa: E402


def split_usage(u):
    """-> (cost_usd, total_input_equivalent_tokens, w5, w1)."""
    cc = u.get("cache_creation") or {}
    w5 = cc.get("ephemeral_5m_input_tokens", 0) or 0
    w1 = cc.get("ephemeral_1h_input_tokens", 0) or 0
    if not (w5 or w1):
        w5 = u.get("cache_creation_input_tokens", 0) or 0
        w1 = 0
        unknown = True
    else:
        unknown = False
    return w5, w1, unknown


def cost_of(model, u, w5, w1):
    pin, pout = price(model)
    return (u.get("input_tokens", 0) * pin
            + u.get("cache_read_input_tokens", 0) * pin * 0.10
            + w5 * pin * 1.25
            + w1 * pin * 2.0
            + u.get("output_tokens", 0) * pout) / 1_000_000


# ---- workspace -> task, for "what is spending right now" -------------------
def load_ws2task():
    ws2task, titles = {}, {}
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        for tn, ts, path, title, summ in con.execute(
                "SELECT task_number, thread_ts, result_jsonl_path, ai_title,"
                " summary FROM tasks"):
            titles[tn] = (title or (summ or ""))[:46]
            if ts:
                ws2task.setdefault("thread-" + ts.replace(".", "_"), tn)
                ws2task.setdefault(ts.replace(".", "_"), tn)
            if path:
                ws2task.setdefault(os.path.basename(os.path.dirname(path)), tn)
        con.close()
    except Exception:
        pass
    for mark in glob.glob(os.path.join(str(paths.workspace_base()),
                                       "*", "task_*.jsonl")):
        try:
            tn = int(os.path.basename(mark)[5:-6])
        except ValueError:
            continue
        ws2task.setdefault(os.path.basename(os.path.dirname(mark)), tn)
    return ws2task, titles


WS2TASK, TITLES = load_ws2task()


def resolve(cwd):
    parts = cwd.rstrip("/").split("/")
    for i in range(len(parts), 1, -1):
        if parts[i - 1] in WS2TASK:
            return "#%d" % WS2TASK[parts[i - 1]]
    if "pytest-" in cwd:
        return "pytest (real SDK)"
    if "/triage" in cwd:
        return "triage"
    if "/workspaces/" in cwd:
        return cwd.split("/workspaces/")[-1].split("/")[0][:24]
    return parts[-1][:24]


# ---- state -----------------------------------------------------------------
def month_floor_epoch():
    now = datetime.now(PT)
    return datetime(now.year, now.month, 1, tzinfo=PT).timestamp()


state = {"offsets": {}, "minutes": {}}
if os.path.exists(STATE):
    try:
        state = json.load(open(STATE))
    except Exception:
        pass
offsets = state.get("offsets", {})
# minutes: {"<epoch_minute>": {"<meter>": [cost, tokens, calls]}}
minutes = defaultdict(lambda: defaultdict(lambda: [0.0, 0, 0]))
for k, v in (state.get("minutes") or {}).items():
    for meter, triple in v.items():
        minutes[int(k)][meter] = [float(triple[0]), int(triple[1]), int(triple[2])]
# per-minute, per-thread cost, for the "what is spending" lines
thread_min = defaultdict(lambda: defaultdict(float))
for k, v in (state.get("threads") or {}).items():
    for th, c in v.items():
        thread_min[int(k)][th] = float(c)

seen = set()
sess_meter = {}
MONTH0 = month_floor_epoch()


def ingest(path, fh, start):
    """Read from `start` to EOF; return the new offset."""
    fh.seek(start)
    n = 0
    for line in fh:
        if '"assistant"' not in line:
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        if e.get("type") != "assistant":
            continue
        m = e.get("message") or {}
        u = m.get("usage") or {}
        if not u:
            continue
        mid = m.get("id") or e.get("requestId") or e.get("uuid")
        if not mid or mid in seen:
            continue
        seen.add(mid)
        ts = e.get("timestamp") or ""
        try:
            when = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        if when < MONTH0:
            continue
        w5, w1, unknown = split_usage(u)
        sid = e.get("sessionId")
        if w1 and not w5:
            meter = "seat"
        elif w5 and not w1:
            meter = "api"
        elif w1 and w5:
            meter = "seat" if w1 >= w5 else "api"
        else:
            meter = sess_meter.get(sid, "api")
        if not unknown and (w1 or w5) and sid:
            sess_meter[sid] = meter
        cost = cost_of(m.get("model"), u, w5, w1)
        toks = (u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                + w5 + w1)
        slot = int(when // 60)
        row = minutes[slot][meter]
        row[0] += cost
        row[1] += toks
        row[2] += 1
        thread_min[slot][resolve((e.get("cwd") or ""))] += cost
        n += 1
    return fh.tell(), n


def scan(first=False):
    total_new = 0
    floor = MONTH0 - 86400
    for f in glob.glob(PROJ + "/*/*.jsonl"):
        try:
            st = os.stat(f)
        except OSError:
            continue
        if st.st_mtime < floor:
            continue
        off = offsets.get(f, 0)
        if st.st_size == off:
            continue
        if st.st_size < off:      # truncated/rotated
            off = 0
        try:
            with open(f, errors="replace") as fh:
                new_off, n = ingest(f, fh, off)
        except OSError:
            continue
        offsets[f] = new_off
        total_new += n
    return total_new


def save_state():
    d = os.path.dirname(STATE)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    cutoff = int((time.time() - 45 * 86400) // 60)
    out_min = {str(k): {m: v for m, v in d.items()}
               for k, d in minutes.items() if k >= cutoff}
    # thread lines only matter for the last day
    tcut = int((time.time() - 86400) // 60)
    out_th = {str(k): d for k, d in thread_min.items() if k >= tcut}
    tmp = STATE + ".tmp"
    json.dump({"offsets": offsets, "minutes": out_min, "threads": out_th},
              open(tmp, "w"))
    os.replace(tmp, STATE)


# ---- rendering -------------------------------------------------------------
BLOCKS = " ▁▂▃▄▅▆▇█"


def bar(frac, width=18):
    frac = max(0.0, min(1.0, frac))
    full = int(frac * width)
    rem = (frac * width) - full
    s = "█" * full
    if full < width:
        s += BLOCKS[int(rem * 8)]
    return (s + " " * width)[:width]


def seat_state(now=None):
    """-> (state, resets_at, parked). The monitored seat as THE ROUTER reads it.

    state is ready|parked|unavailable straight from
    spawn_options.seat_gate_state(APP_VIEWER, store); "unknown" when the router
    raises (a broken lookup is not evidence the seat is ready). No SQL here:
    a second seat lookup is how two answers to "who pays" came to disagree.
    """
    now = time.time() if now is None else now
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if root not in sys.path:
            sys.path.insert(0, root)
        from neo.core import spawn_options as so  # noqa: WPS433 — lazy
        state, resets = so.seat_gate_state(APP_VIEWER, so._router_store(None))
        state, resets = str(state), int(resets or 0)
    except Exception:  # noqa: BLE001
        return "unknown", 0, False
    return state, resets, state == "parked" and (resets > now or resets == 0)


def sum_range(t0, t1, meter=None):
    """-> (cost, tokens, calls) over [t0,t1) epoch secs."""
    c = tk = n = 0.0
    for slot in range(int(t0 // 60), int(t1 // 60) + 1):
        d = minutes.get(slot)
        if not d:
            continue
        for mt, row in d.items():
            if meter and mt != meter:
                continue
            c += row[0]
            tk += row[1]
            n += row[2]
    return c, int(tk), int(n)


# ---- WHO PAID, from the router's own per-turn ledger ------------------------
#
# The cache-TTL heuristic above stopped telling the meters apart
# (the bundled CLI now writes 5-minute cache entries on the seat too).
# The old split disagreed with the router's ledger and with Anthropic's own cost
# report, while the transcripts' TOTAL matched ledger seat + invoice closely.
# So the SPLIT now comes from seat_meter_log (neo.core.spawn_options
# note_turn_meter writes one row per finished turn naming the meter that
# paid), and the transcripts supply only the TOTAL:
#     seat    = SUM(cost_usd) of meter='seat' rows (list-price equivalent)
#     org key = transcript total - seat, never below 0
# A ledger row lands when its turn FINISHES, so at minute scale the seat line
# is lumpy by construction; hour and day buckets are where it is exact.
LEDGER_DAYS = 400
ledger = []          # [(ts, cost_usd)] for meter='seat', ascending
_ledger_ts = []


def load_ledger(since=None):
    """Read the seat rows of seat_meter_log (read-only). [] if absent."""
    global ledger, _ledger_ts
    since = int(since if since is not None else time.time() - LEDGER_DAYS * 86400)
    rows = []
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT ts, cost_usd FROM seat_meter_log WHERE meter = 'seat'"
            " AND ts >= ? ORDER BY ts", (since,)).fetchall()
        con.close()
    except Exception:  # noqa: BLE001 -- no ledger yet: the seat reads $0
        rows = []
    ledger = [(int(t), float(c or 0.0)) for t, c in rows]
    _ledger_ts = [t for t, _ in ledger]
    return len(ledger)


def seat_sum(t0, t1):
    """Seat dollars (list-price equivalent) for turns finished in [t0, t1)."""
    import bisect
    i = bisect.bisect_left(_ledger_ts, t0)
    j = bisect.bisect_left(_ledger_ts, t1)
    return sum(c for _, c in ledger[i:j])


def split(t0, t1):
    """-> (org_key, seat, total) dollars over [t0, t1)."""
    total = sum_range(t0, t1 - 1)[0]   # sum_range includes t1's minute
    seat = seat_sum(t0, t1)
    return max(0.0, total - seat), seat, total


def _metered(t0, t1, meter):
    """sum_range's shape, but the DOLLARS come from the ledger split.
    Tokens/calls stay the transcript's (volume, not payer)."""
    _, tok, calls = sum_range(t0, t1, meter)
    key, seat, _ = split(t0, t1)
    return (seat if meter == "seat" else key), tok, calls


def series(now=None):
    """The chart's raw material for every window the card offers.

    minute: last 120 minutes (the 90-minute view + slack)
    hour:   last 45 days -- as far back as the per-minute state is kept
    day:    PT days, back to the ledger's floor; `cc` (transcript total) is
            null for days older than the minute state, i.e. NOT RECORDED.
    Each bucket carries `seat` (ledger) and `cc` (transcript total); the org
    key is derived on the page as max(0, cc - seat) unless Anthropic's own
    report covers that bucket, which then wins.
    """
    now = time.time() if now is None else now
    out = {"v": 2, "seat_basis": "seat_meter_log (router ledger, list-price equivalent)",
           "cc_basis": "Claude Code transcripts, all meters"}
    m_end = int(now // 60)
    m0 = m_end - 119
    out["minute"] = {"t0": m0 * 60, "step": 60,
                     "seat": [round(seat_sum(k * 60, k * 60 + 60), 4) for k in range(m0, m_end + 1)],
                     "cc": [round(sum_range(k * 60, k * 60 + 59)[0], 4) for k in range(m0, m_end + 1)]}
    h_end = int(now // 3600)
    h0 = h_end - 45 * 24 + 1
    oldest_min = min(minutes) if minutes else m_end
    hs, hc = [], []
    for k in range(h0, h_end + 1):
        hs.append(round(seat_sum(k * 3600, k * 3600 + 3600), 3))
        hc.append(round(sum_range(k * 3600, k * 3600 + 3599)[0], 3)
                  if (k * 60 + 59) >= oldest_min else None)
    out["hour"] = {"t0": h0 * 3600, "step": 3600, "seat": hs, "cc": hc}
    floor = (ledger[0][0] if ledger else now - 30 * 86400)
    d = datetime.fromtimestamp(floor, PT).replace(hour=0, minute=0, second=0, microsecond=0)
    days, ds, dc = [], [], []
    while d.timestamp() < now:
        nd = (d + timedelta(days=1)).replace(hour=0, minute=0, second=0)
        a, b = d.timestamp(), nd.timestamp()
        days.append(d.strftime("%Y-%m-%d"))
        ds.append(round(seat_sum(a, b), 2))
        dc.append(round(sum_range(a, b - 1)[0], 2) if (b // 60) > oldest_min else None)
        d = nd
    out["day"] = {"days": days, "seat": ds, "cc": dc}
    return out


def build_feed(started, last_new):
    now = time.time()
    nowpt = datetime.now(PT)
    day0 = datetime(nowpt.year, nowpt.month, nowpt.day, tzinfo=PT).timestamp()
    mtd_api, _, _ = _metered(MONTH0, now, "api")
    mtd_seat, _, _ = _metered(MONTH0, now, "seat")
    today_api, _, today_calls = _metered(day0, now, "api")
    today_seat, _, _ = _metered(day0, now, "seat")
    h1_api, _, _ = _metered(now - 3600, now, "api")
    h1_seat, _, _ = _metered(now - 3600, now, "seat")
    _, seat_tok_5h, seat_calls_5h = _metered(now - SEAT_WINDOW_SECS, now, "seat")

    days_elapsed = (now - MONTH0) / 86400.0 or 1 / 24
    nxt = (nowpt.replace(day=28) + timedelta(days=5)).replace(day=1)
    days_in_month = (datetime(nxt.year, nxt.month, 1, tzinfo=PT).timestamp()
                     - MONTH0) / 86400.0
    pace = mtd_api / days_elapsed * days_in_month
    # The month-so-far pace can be dominated by an early
    # spike. The trailing-7-day pace is what the CURRENT configuration
    # actually costs, and is the number worth steering on.
    last7, _, _ = _metered(now - 7 * 86400, now, "api")
    pace7 = last7 / 7.0 * days_in_month
    day_budget = (CAP_MONTH / days_in_month) if CAP_MONTH else None

    seat_st, exh, parked = seat_state(now)
    last_err = last_meter = ""
    # which meter paid most recently (last 20 min of real traffic)
    recent_meter = "idle"
    for slot in range(int(now // 60), int((now - 2400) // 60), -1):
        d = minutes.get(slot)
        if d:
            recent_meter = max(d.items(), key=lambda kv: kv[1][0])[0]
            break

    # ---- hourly graph, last 12h ------------------------------------------
    hours = []
    for i in range(11, -1, -1):
        hs = (int(now // 3600) - i) * 3600
        a, _, _ = _metered(hs, hs + 3600, "api")
        s, _, _ = _metered(hs, hs + 3600, "seat")
        hours.append((hs, a, s))
    hmax = max([a + s for _, a, s in hours] + [0.01])
    hour_lines = ["  hh:mm   key$   seat$  (█ org key  ▓ seat)"]
    for hs, a, s in hours:
        lbl = datetime.fromtimestamp(hs, PT).strftime("%H:%M")
        wa = int(round(a / hmax * 22))
        wsq = int(round(s / hmax * 22))
        hour_lines.append("  %s %6.2f %7.2f  %s%s" % (
            lbl, a, s, "█" * wa, "▓" * wsq))

    # ---- daily graph, invoice month --------------------------------------
    dmax, days = 0.01, []
    d = datetime.fromtimestamp(MONTH0, PT)
    while d.timestamp() < now:
        nxtd = (d + timedelta(days=1)).replace(hour=0, minute=0, second=0)
        a, _, _ = _metered(d.timestamp(), min(nxtd.timestamp(), now), "api")
        days.append((d, a))
        dmax = max(dmax, a)
        d = nxtd
    day_lines = ["  day     org key $   (bars scale to the worst day; %s)"
                 % ("budget is $%.0f/day" % day_budget if day_budget else "cap unknown")]
    for dd, a in days:
        day_lines.append("  %s %8.2f  %s" % (
            dd.strftime("%m/%d"), a, bar(a / max(dmax, day_budget or 0), 20)))

    # ---- who is spending, last 6h ----------------------------------------
    tagg = defaultdict(float)
    for slot in range(int((now - 6 * 3600) // 60), int(now // 60) + 1):
        for th, c in (thread_min.get(slot) or {}).items():
            tagg[th] += c
    top = sorted(tagg.items(), key=lambda kv: -kv[1])[:8]
    tmax = max([c for _, c in top] + [0.01])
    top_lines = ["  thread           $ last 6h"]
    for th, c in top:
        tn = th[1:] if th.startswith("#") else None
        name = TITLES.get(int(tn), "") if (tn and tn.isdigit()) else ""
        top_lines.append("  %-14s %7.2f %s" % (th[:14], c, bar(c / tmax, 12)))
        if name:
            top_lines.append("                 %s" % name[:40])

    h6_api, _, _ = _metered(now - 6 * 3600, now, "api")
    h6_seat, _, _ = _metered(now - 6 * 3600, now, "seat")
    cover = int(round(h6_seat / max(h6_api + h6_seat, 1e-9) * 100))
    seat_lines = [
        "  last 6h     seat $%.2f  vs  org key $%.2f" % (h6_seat, h6_api),
        "  seat volume %.1fM tok in the trailing 5h" % (seat_tok_5h / 1e6),
        "  reference   has parked at one volume in-window",
        "              but carried several times that unparked",
        "              -> volume does NOT predict the park; there is no",
        "                 published limit. Treat this as a volume read-out.",
        ("  cooldown    free at %s" % datetime.fromtimestamp(exh, PT)
         .strftime("%-I:%M %p")) if parked else
        "  cooldown    none — seat is live",
    ]

    gauge = lambda x, cap: (int(round(min(1.0, max(0.0, x / cap)) * 100)) if cap else 0)
    cap_txt = ("$%.0f" % CAP_MONTH) if CAP_MONTH else "cap unknown"
    over = lambda x, cap: bool(cap) and x > cap

    stages = [
        {"key": "mtd",
         "label": "Org key month to date — $%.0f (%s) · seat $%.0f · total $%.0f"
                  % (mtd_api, cap_txt, mtd_seat, mtd_api + mtd_seat),
         "done": gauge(mtd_api, CAP_MONTH), "total": 100,
         "state": "failed" if over(mtd_api, CAP_MONTH) else "running",
         "eta": "7d pace $%.0f/mo" % pace7,
         "note": "Org key = transcripts minus the router's seat ledger; the seat "
                 "is billed separately against its own claude.ai spend limit. "
                 "Org key month-so-far pace $%.0f/mo; trailing 7 days $%.2f, "
                 "a $%.0f/mo run rate."
                 % (pace, last7, pace7),
         "detail": day_lines},
        {"key": "today",
         "label": "Today (PT) — org key $%.2f · seat $%.2f" % (today_api, today_seat),
         "done": gauge(today_api, day_budget), "total": 100,
         "state": "failed" if over(today_api, day_budget) else "running",
         "eta": "%d calls" % today_calls,
         "note": "Seat $%.2f today (router ledger, list-price equivalent), "
                 "billed against the seat's own spend limit." % today_seat,
         "detail": hour_lines},
        {"key": "seat",
         "label": ("Seat PARKED until %s — everything bills the org key"
                   % datetime.fromtimestamp(exh, PT).strftime("%-I:%M %p"))
                  if parked else
                  "Seat share, last 6h — %d%% of spend ran on the seat"
                  % cover,
         "done": 0 if parked else cover, "total": 100,
         "state": "paused" if parked else ("running" if seat_tok_5h else "queued"),
         "note": (("Rate-limited until %s" % datetime.fromtimestamp(exh, PT).strftime("%-I:%M %p")) if parked and exh else
                  "Higher is better: the share of the last 6 hours of Claude "
                  "work that ran on your seat rather than the org API key."),
         "detail": seat_lines},
        {"key": "burn",
         "label": "Burn, last 60m — $%.2f/h key · $%.2f/h seat" % (h1_api, h1_seat),
         "done": gauge(h1_api, day_budget / 24 * 3 if day_budget else None), "total": 100,
         "state": "running",
         "note": ("Gauge is full at 3x the hourly budget ($%.2f/h)." % (day_budget / 24))
                 if day_budget else "No org key cap is known, so there is no budget gauge.",
         "detail": [("  budget pace   $%.2f/h" % (day_budget / 24)) if day_budget
                    else "  budget pace   unknown (no cap)",
                    "  now, org key  $%.2f/h" % h1_api,
                    "  now, seat     $%.2f/h  (seat meter)" % h1_seat,
                    "  month to date $%.0f key + $%.0f seat = $%.0f"
                    % (mtd_api, mtd_seat, mtd_api + mtd_seat),
                    ""] + top_lines},
    ]

    headline = ("%s · org key $%.2f today · month $%.0f key + $%.0f seat · 7d run rate $%.0f/mo"
                % ("SEAT PARKED" if parked else
                   ("ON THE SEAT" if seat_st == "ready" else "ON THE ORG KEY"),
                   today_api, mtd_api, mtd_seat, pace7))

    return {
        "updated": int(now),
        "headline": headline,
        "done": False,
        "stats": [
            {"label": "Paying now", "value": "org key (seat parked)" if parked
                      else ("seat" if seat_st == "ready" else "org key")},
            {"label": "Today", "value": "$%.2f" % today_api},
            {"label": "Month", "value": "$%.0f key + $%.0f seat" % (mtd_api, mtd_seat)},
            {"label": "7d run rate", "value": "$%.0f/mo" % pace7},
            {"label": "Month-so-far pace", "value": "$%.0f/mo" % pace},
            {"label": "Seat today", "value": "$%.2f" % today_seat},
            {"label": "Seat 5h", "value": "%.1fM tok" % (seat_tok_5h / 1e6)},
        ],
    } | {"stages": stages}


def once(started=None):
    """ONE pass: read the bytes appended since last time, publish, persist.

    This is the whole contract with the tick. It is deliberately a function
    and not a loop, because the thing that decides *when* must be the thing
    that already survives a reboot -- the web app's automations loop -- and not a
    second always-on process with its own liveness problem.
    """
    started = started or time.time()
    new = scan()
    load_ledger()
    feed = build_feed(started, new)
    if FEED:
        tmp = FEED + ".tmp"
        json.dump(feed, open(tmp, "w"))
        os.replace(tmp, FEED)
    snap, threads = build_snapshot()
    pushed = push_snapshot(snap, threads)
    models = models_once()
    save_state()
    return {"responses": new, "pushed": bool(pushed), "models": bool(models),
            "updated": snap.get("updated")}


def main():
    """`spendmon.py` does one pass and exits -- the tick's shape.

    `--loop` keeps the old polling behaviour for a terminal, where watching
    the trace move at POLL seconds is the point. Nothing in production runs
    it: a loop here would be the unit this change removed, wearing a flag.
    """
    t0 = time.time()
    n = scan(first=True)
    sys.stderr.write("spendmon: baseline %d responses in %.1fs\n"
                     % (n, time.time() - t0))
    save_state()
    if "--loop" not in sys.argv:
        out = once(started=t0)
        sys.stderr.write("spendmon: %s\n" % json.dumps(out))
        return
    started = time.time()
    while True:
        once(started=started)
        time.sleep(POLL)




# ---- the dashboard app's feed ---------------------------------------------
#
# Same numbers as the progress card, but STRUCTURED instead of pre-rendered
# ASCII: the card had to ship bars as text because a progress card renders
# text, while the app page draws its own. One producer, two surfaces -- if
# these ever disagree it is a bug, so both are built from the same aggregates.
APP_SLUG = os.environ.get("SPENDMON_APP", "anthropic_spend")
APP_KEY = os.environ.get("SPENDMON_APP_KEY", "monitor")


def default_viewer():
    """Whose scope the per-thread panel lands in.

    Deployment data, so it is READ, never typed here: the env var if set, else
    this deployment's first super admin. The money half of the feed is written
    to the app's SHARED scope and this does not affect it; what is viewer-keyed
    is the thread list, which is one person's working day, not the org's bill.
    """
    v = (os.environ.get("SPENDMON_APP_VIEWER") or "").strip().lower()
    if v:
        return v
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        row = con.execute(
            "SELECT email FROM users WHERE role IN ('super_admin','owner')"
            " ORDER BY created_at LIMIT 1").fetchone()
        con.close()
        return (row[0] or "").strip().lower() if row else ""
    except Exception:  # noqa: BLE001
        return ""


APP_VIEWER = default_viewer()


def build_snapshot():
    now = time.time()
    nowpt = datetime.now(PT)
    day0 = datetime(nowpt.year, nowpt.month, nowpt.day, tzinfo=PT).timestamp()

    mtd_api, _, _ = _metered(MONTH0, now, "api")
    mtd_seat, _, _ = _metered(MONTH0, now, "seat")
    today_api, _, today_calls = _metered(day0, now, "api")
    today_seat, _, _ = _metered(day0, now, "seat")
    h1_api, _, _ = _metered(now - 3600, now, "api")
    h1_seat, _, _ = _metered(now - 3600, now, "seat")
    h6_api, _, _ = _metered(now - 6 * 3600, now, "api")
    h6_seat, _, _ = _metered(now - 6 * 3600, now, "seat")
    _, seat_tok_5h, seat_calls_5h = _metered(now - SEAT_WINDOW_SECS, now, "seat")

    days_elapsed = (now - MONTH0) / 86400.0 or 1 / 24
    nxt = (nowpt.replace(day=28) + timedelta(days=5)).replace(day=1)
    days_in_month = (datetime(nxt.year, nxt.month, 1, tzinfo=PT).timestamp()
                     - MONTH0) / 86400.0
    last7, _, _ = _metered(now - 7 * 86400, now, "api")
    day_budget = (CAP_MONTH / days_in_month) if CAP_MONTH else None

    seat_st, exh, parked = seat_state(now)
    recent_meter = "idle"
    for slot in range(int(now // 60), int((now - 2400) // 60), -1):
        d = minutes.get(slot)
        if d:
            recent_meter = max(d.items(), key=lambda kv: kv[1][0])[0]
            break

    days = []
    d = datetime.fromtimestamp(MONTH0, PT)
    while d.timestamp() < now:
        nd = (d + timedelta(days=1)).replace(hour=0, minute=0, second=0)
        end = min(nd.timestamp(), now)
        a, _, _ = _metered(d.timestamp(), end, "api")
        s, _, _ = _metered(d.timestamp(), end, "seat")
        days.append({"label": d.strftime("%-m/%-d"), "key": round(a, 2),
                     "seat": round(s, 2), "today": nd.timestamp() > now})
        d = nd

    hours = []
    for i in range(23, -1, -1):
        hs = (int(now // 3600) - i) * 3600
        a, _, _ = _metered(hs, hs + 3600, "api")
        s, _, _ = _metered(hs, hs + 3600, "seat")
        hours.append({"label": datetime.fromtimestamp(hs, PT).strftime("%-I%p")
                      .lower(), "t": hs, "key": round(a, 2), "seat": round(s, 2)})

    # Per-minute, last 90 -- the actual "system monitor" trace. Cost per minute
    # is spiky by nature (one response lands in one minute), so the page smooths
    # it; the raw minute is kept here because a smoothed feed cannot be un-smoothed.
    mins = []
    for slot in range(int((now - 90 * 60) // 60), int(now // 60) + 1):
        k_, s_, _ = split(slot * 60, slot * 60 + 60)
        mins.append({"t": slot * 60, "key": round(k_, 4), "seat": round(s_, 4)})

    tagg = defaultdict(lambda: [0.0, 0.0])
    for slot in range(int((now - 6 * 3600) // 60), int(now // 60) + 1):
        for th, c in (thread_min.get(slot) or {}).items():
            tagg[th][0] += c
    # Split each thread by meter is not tracked per-thread; report the total and
    # let the meter rows above carry the split. Saying more than we measured is
    # how a dashboard starts lying.
    threads = []
    for th, (c, _) in sorted(tagg.items(), key=lambda kv: -kv[1][0])[:10]:
        if c < 0.01:
            continue
        tn = th[1:] if th.startswith("#") else ""
        threads.append({"id": th, "cost": round(c, 2),
                        "title": TITLES.get(int(tn), "") if tn.isdigit() else "",
                        "task": int(tn) if tn.isdigit() else None})

    return {
        "updated": int(now), "poll": POLL,
        # THE ROUTER'S ANSWER, not the transcript heuristic: a parked seat
        # means every turn bills the org key, whatever the last minute's cache
        # TTL looked like (the card said "On your seat" an hour
        # into a park).
        "meter": ("api" if parked or seat_st in ("unavailable", "parked") else
                  ("seat" if seat_st == "ready" else
                   ("idle" if recent_meter == "idle" else "api"))),
        "active": recent_meter != "idle",
        "seat": {
            "viewer": APP_VIEWER, "state": seat_st, "resets_at": exh,
            "basis": "seat_meter_log (router ledger, list-price equivalent)",
            "parked": parked, "free_at": exh if parked else 0,
            "last_error": "", "tok_5h": seat_tok_5h,
            "calls_5h": seat_calls_5h,
            "coverage_6h": round(h6_seat / max(h6_api + h6_seat, 1e-9), 4),
            "seat_6h": round(h6_seat, 2), "key_6h": round(h6_api, 2),
            "today": round(today_seat, 2), "month": round(mtd_seat, 2),
            # older names, kept so an older page still renders
            "saved_today": round(today_seat, 2), "saved_month": round(mtd_seat, 2),
        },
        "month": {"key": round(mtd_api, 2), "seat": round(mtd_seat, 2),
                  "total": round(mtd_api + mtd_seat, 2),
                  "key_basis": "transcripts minus seat ledger (estimate; the "
                               "Anthropic Cost API figure in `mtd` is authoritative)",
                  "cap": CAP_MONTH,
                  "cap_source": "SPENDMON_CAP_MONTH" if CAP_MONTH else None, "pace": round(mtd_api / days_elapsed * days_in_month),
                  "pace7": round(last7 / 7.0 * days_in_month), "last7": round(last7, 2),
                  "label": nowpt.strftime("%B %Y"), "days": days},
        "today": {"key": round(today_api, 2), "seat": round(today_seat, 2),
                  "budget": round(day_budget, 2) if day_budget else None,
                  "calls": today_calls,
                  "hours": hours},
        "burn": {"key_h": round(h1_api, 2), "seat_h": round(h1_seat, 2),
                 "budget_h": round(day_budget / 24, 2) if day_budget else None,
                 "minutes": mins},
        "series": series(now),
        # THREADS ARE NOT IN THE SHARED FEED. The record is shared, and shared scope means anyone
        # who can open the app reads it. Dollar totals are the org's bill;
        # thread titles are private to their owner. The list goes to the
        # USER scope, which is keyed to the viewer, so the panel simply does
        # not exist for anybody else.
        "threads_scope": "user",
    }, threads


# ---- every model, not just the seat -----------------------------------------
#
# The transcript half above only ever sees Claude Code. Calls Neo makes to
# Gemini / OpenAI / OpenRouter / Groq land in the model_spend LEDGER instead
# (one row per priced call, provider + payer + task on the row), so the card's
# "all connected systems" view is read from there. Read-only, like the rest.
MODELS_KEY = APP_KEY.replace("monitor", "models") if "monitor" in APP_KEY \
    else APP_KEY + "_models"
MODEL_PROVIDERS = ("anthropic", "gemini", "openai", "openrouter", "groq")


def payer_class(provider, payer):
    """seat (a person's subscription), byok (a member's own key), api (the
    org's Anthropic key) or external (the org's key at another vendor)."""
    payer = payer or ""
    if payer.startswith("seat:"):
        return "seat"
    if payer.startswith("byok:"):
        return "byok"
    return "api" if (provider or "anthropic") == "anthropic" else "external"


def connected_providers(viewer=None):
    """Which vendors this deployment can call: booleans, never the keys."""
    try:
        from neo.core import providers as _p  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return []
    out = []
    for prov in MODEL_PROVIDERS:
        try:
            ok = bool(_p.has_key(prov, viewer or None))
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            out.append(prov)
    return out


def build_models_feed(con, now=None, *, connected=None, top=8):
    """-> (shared, per_viewer). ``shared`` carries money only (provider,
    payer class, model, window totals); ``per_viewer`` carries the top TASKS
    with their titles, which are somebody's work and so go to user scope."""
    now = int(now or time.time())
    windows = {"mtd": int(MONTH0), "7d": now - 7 * 86400, "24h": now - 86400}
    shared = {"updated": now, "connected": list(connected or []),
              "providers": {}, "windows": {}}

    def zero():
        return {"usd": 0.0, "calls": 0, "unpriced_calls": 0}

    def add(d, usd, calls, unpriced):
        d["usd"] = round(d["usd"] + float(usd or 0), 6)
        d["calls"] += int(calls or 0)
        d["unpriced_calls"] += int(unpriced or 0)

    for name, since in windows.items():
        w = {**zero(), "by_provider": {}, "by_class": {}}
        for prov, payer, calls, usd, unpriced in con.execute(
                "SELECT provider, payer, COUNT(*), COALESCE(SUM(usd), 0),"
                " SUM(CASE WHEN usd IS NULL THEN 1 ELSE 0 END)"
                " FROM model_spend WHERE at >= ? GROUP BY 1, 2", (since,)):
            prov = prov or "anthropic"
            add(w, usd, calls, unpriced)
            add(w["by_provider"].setdefault(prov, zero()), usd, calls, unpriced)
            add(w["by_class"].setdefault(payer_class(prov, payer), zero()),
                usd, calls, unpriced)
        shared["windows"][name] = w
    for prov in set(shared["connected"]) | set(shared["windows"]["mtd"]["by_provider"]):
        shared["providers"][prov] = {
            "connected": prov in shared["connected"] or prov == "anthropic",
            **{k: shared["windows"][k]["by_provider"].get(prov, zero())
               for k in windows}}
    shared["by_model"] = [
        {"model": m, "provider": p or "anthropic", "usd": round(float(u or 0), 6),
         "calls": int(n), "unpriced_calls": int(x or 0)}
        for m, p, n, u, x in con.execute(
            "SELECT model, provider, COUNT(*), COALESCE(SUM(usd), 0),"
            " SUM(CASE WHEN usd IS NULL THEN 1 ELSE 0 END) FROM model_spend"
            " WHERE at >= ? GROUP BY 1, 2 ORDER BY 4 DESC LIMIT ?",
            (windows["mtd"], top))]
    rows = con.execute(
        "SELECT s.task_number, COALESCE(SUM(s.usd), 0), COUNT(*),"
        " GROUP_CONCAT(DISTINCT s.provider), GROUP_CONCAT(DISTINCT s.model)"
        " FROM model_spend s WHERE s.at >= ? AND s.task_number IS NOT NULL"
        " GROUP BY 1 ORDER BY 2 DESC LIMIT ?", (windows["mtd"], top)).fetchall()
    titles = {}
    try:
        nums = [r[0] for r in rows]
        if nums:
            q = ",".join("?" * len(nums))
            for tn, t, sm in con.execute(
                    "SELECT task_number, ai_title, summary FROM tasks"
                    f" WHERE task_number IN ({q})", nums):
                titles[tn] = ((t or sm or "")[:60])
    except sqlite3.Error:
        pass
    per_viewer = {"updated": now, "top_tasks": [
        {"task": int(tn), "title": titles.get(tn, ""), "usd": round(float(u), 6),
         "calls": int(n), "providers": sorted(set((pv or "").split(",")) - {""}),
         "models": sorted(set((md or "").split(",")) - {""})}
        for tn, u, n, pv, md in rows]}
    return shared, per_viewer


def push_models(shared, per_viewer):
    """Best effort, like push_snapshot: a stale multi-model panel must never
    take the seat half of the card down with it."""
    try:
        from neo.domain import app_ui  # noqa: PLC0415 -- imported late so the card runs without it
        app_ui.data_put(APP_SLUG, MODELS_KEY, json.dumps(shared, separators=(",", ":")),
                        scope="shared", viewer=APP_VIEWER)
        app_ui.data_put(APP_SLUG, MODELS_KEY + "_tasks",
                        json.dumps(per_viewer, separators=(",", ":")),
                        scope="user", viewer=APP_VIEWER)
        return True
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("spendmon: models push failed: %s\n" % e)
        return False


def models_once(now=None):
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        try:
            shared, per_viewer = build_models_feed(
                con, now, connected=connected_providers(APP_VIEWER))
        finally:
            con.close()
    except Exception as e:  # noqa: BLE001 -- no ledger yet: skip the panel
        sys.stderr.write("spendmon: models feed skipped: %s\n" % e)
        return False
    return push_models(shared, per_viewer)


def push_snapshot(snap, threads):
    """Write the feed into the app's own store. Best effort: the dashboard
    going stale must never take the progress card down with it."""
    try:
        from neo.domain import app_ui  # noqa: PLC0415 -- imported late so the card runs without it
        app_ui.data_put(APP_SLUG, APP_KEY, json.dumps(snap, separators=(",", ":")),
                        scope="shared", viewer=APP_VIEWER)
        app_ui.data_put(APP_SLUG, APP_KEY + "_threads",
                        json.dumps({"updated": snap["updated"], "threads": threads},
                                   separators=(",", ":")),
                        scope="user", viewer=APP_VIEWER)
        return True
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("spendmon: app push failed: %s\n" % e)
        return False

if __name__ == "__main__":
    main()
