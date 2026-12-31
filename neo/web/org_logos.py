"""Federated org-logo pipeline + cache.

Given an org domain (e.g. ``example.com``), resolve its REAL logo and return a
same-origin ``data:`` URI (the app's CSP blocks external image hosts, so we
fetch server-side and inline). Results — hits AND misses — are cached in the
``org_logos`` table so each domain is fetched at most once per refresh window.

Source order (first that returns a real image wins):
  1. icon.horse        — real brand logos, keyless
  2. Google favicons   — reliable fallback (lower-res site icon)
  3. (optional) logo.dev / Brandfetch if a token env is set — best quality

Callers: the meeting automation resolves a meeting's client domain; the task
API serves the cached data URI; the card renders it, falling back to the emoji.
"""
from __future__ import annotations

import base64
import json
import functools
import os
import re as _re
import threading
import time
import urllib.request

from neo.core import net_reach

# Domains that are us — never treated as the "client" org. The instance's own
# staff domains (org settings), resolved per call so a settings change applies.
class _InternalDomains:
    def _now(self) -> set[str]:
        try:
            from .org_settings import internal_domains
            return {d.lower() for d in internal_domains()}
        except Exception:  # noqa: BLE001
            return set()

    def __contains__(self, d) -> bool:
        return bool(d) and str(d).lower() in self._now()

    def snapshot(self) -> set[str]:
        """The set as of now, for a caller that checks MANY domains in one
        go. ``in _INTERNAL`` re-reads the org setting on every check; the
        task list (200 tasks x ~120 logo rows) spent 4.4 s of
        its 4.9 s doing exactly that. One read per call keeps the
        settings-change-applies-next-call promise and drops the cost."""
        return self._now()


_INTERNAL = _InternalDomains()


def _own_logo_domain() -> str | None:
    """The domain whose logo stands for the org itself (internal meetings):
    org setting brand_org_logo_domain, else none."""
    try:
        from .org_settings import get
        return (get("brand_org_logo_domain", "") or "").strip().lower() or None
    except Exception:  # noqa: BLE001
        return None
_PERSONAL = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "yahoo.com", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com",
}

_OK_TTL = 30 * 86400    # re-verify a found logo monthly
_MISS_TTL = 86400       # retry a missing one daily (was weekly: one bad fetch hid a logo for 7 days)
_MIN_BYTES = 200        # smaller than this isn't a real image
_MAX_BYTES = 200_000    # don't inline anything huge

_LOGO_DEV_TOKEN = os.environ.get("LOGO_DEV_TOKEN", "")



# Tool/infrastructure domains that never represent WHAT a task is about.
GENERIC_TOOL_DOMAINS = {
    "google.com", "gmail.com", "docs.google.com", "sheets.google.com",
    "drive.google.com", "calendar.google.com", "meet.google.com",
    "microsoft.com", "outlook.com", "office.com", "live.com",
    "sharepoint.com", "teams.microsoft.com", "apple.com", "icloud.com",
    "slack.com", "zoom.us", "notion.so", "clickup.com",
    "github.com", "dropbox.com", "calendly.com",
    "hubspot.com", "salesforce.com", "twilio.com",
}


def _own_host() -> str:
    """This instance's own public host — never a customer's logo domain."""
    try:
        from neo.core import public_urls
        return public_urls.host()
    except Exception:  # noqa: BLE001
        return ""

# One list call ran the same `SELECT domain FROM org_logos WHERE
# ok=1` and the same CREATE TABLE IF NOT EXISTS ~180 times, once per task,
# each on a fresh connection: 0.8 s of a 1.2 s page. The rows change only
# when THIS module writes them (cache_put / resolve) or a sibling process
# warms a logo, so a 2 s memo keyed by the database path, cleared on every
# local write, is as fresh as any reader can tell.
_OK_DOMAINS_TTL = 2.0
_OK_DOMAINS_CACHE: dict[str, tuple[float, list[str]]] = {}
_TABLE_READY: set[str] = set()


def _store_key(store) -> str:
    return str(getattr(store, "db_path", None) or id(store))


def _ok_domains(store) -> list[str]:
    key = _store_key(store)
    hit = _OK_DOMAINS_CACHE.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < _OK_DOMAINS_TTL:
        return hit[1]
    _ensure_table(store)
    with store._conn() as c:
        rows = [d for (d,) in c.execute("SELECT domain FROM org_logos WHERE ok=1").fetchall()]
    _OK_DOMAINS_CACHE[key] = (now, rows)
    return rows


def _forget_ok_domains() -> None:
    _OK_DOMAINS_CACHE.clear()


def _ensure_table(store) -> None:
    key = _store_key(store)
    if key in _TABLE_READY:
        return
    with store._conn() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS org_logos (
                 domain TEXT PRIMARY KEY,
                 data_uri TEXT,
                 source TEXT,
                 ok INTEGER NOT NULL DEFAULT 0,
                 fetched_at INTEGER NOT NULL
               )"""
        )
    _TABLE_READY.add(key)


def normalize_domain(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip().lower()
    if "@" in v:
        v = v.split("@", 1)[1]
    v = v.split("/")[0].strip()
    if v.startswith("www."):
        v = v[4:]
    return v or None


def domain_for_meeting(participants_json: str | None, owner_email: str | None = None) -> str | None:
    """Pick the dominant CLIENT domain from a meeting's participants — i.e. the
    most common external (non-internal, non-personal) email domain."""
    try:
        parts = json.loads(participants_json) if participants_json else []
    except Exception:  # noqa: BLE001
        parts = []
    counts: dict[str, int] = {}
    for p in parts if isinstance(parts, list) else []:
        email = ""
        if isinstance(p, dict):
            email = p.get("email") or p.get("email_address") or ""
        elif isinstance(p, str):
            email = p
        d = normalize_domain(email)
        if d and d not in _INTERNAL and d not in _PERSONAL:
            counts[d] = counts.get(d, 0) + 1
    if not counts:
        return None
    best = max(counts, key=counts.get)
    # A single external attendee (e.g. one contractor on an internal standup)
    # shouldn't brand the whole meeting — require a real presence.
    if counts[best] < 2:
        return None
    return best


# --- Quality gate -----------------------------------------------
# "Got an image" is not "got the logo". Before this gate the first 200 OK
# image/* won, which cached: icon.horse's grey letter placeholder for unknown
# domains (it says so in X-Icon-Fallback), 250x54 wordmarks (microsoft.com,
# hubspot.com, booking.com) that shrink to a blank strip on a square tile, and
# 16x16 favicons that render as a speck. Every candidate is now
# measured, every source is tried, and the best one that passes wins. Cached
# entries are re-judged on read, so a logo cached before the gate existed is
# refetched instead of trusted.
_MIN_SIDE = 32           # px; a 16px favicon renders as a speck on a 64px tile
_MAX_ASPECT = 1.45       # wider/taller than this is a wordmark, not a mark
_GOOD_ENOUGH = 128       # stop searching once a square mark this big is found
LOGO_REV = "2"           # bump to make browsers drop logos cached by an older gate


def image_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from the file header: PNG, GIF, JPEG, WebP, ICO (its
    largest entry). Pure Python; the service venv has no PIL."""
    import struct
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
            return struct.unpack(">II", data[16:24])
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return struct.unpack("<HH", data[6:10])
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            kind = data[12:16]
            if kind == b"VP8X":
                return (int.from_bytes(data[24:27], "little") + 1,
                        int.from_bytes(data[27:30], "little") + 1)
            if kind == b"VP8 ":
                w, h = struct.unpack("<HH", data[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if kind == b"VP8L":
                b = data[21:25]
                return (1 + (((b[1] & 0x3F) << 8) | b[0]),
                        1 + (((b[3] & 0xF) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6)))
            return None
        if data[:4] == b"\x00\x00\x01\x00":  # ICO: the biggest entry
            n = struct.unpack("<H", data[4:6])[0]
            best = None
            for i in range(min(n, 64)):
                e = data[6 + 16 * i: 22 + 16 * i]
                if len(e) < 16:
                    break
                w, h = e[0] or 256, e[1] or 256
                off = struct.unpack("<I", e[12:16])[0]
                emb = data[off:off + 24]
                if emb[:8] == b"\x89PNG\r\n\x1a\n":  # PNG-in-ICO carries its real size
                    w, h = struct.unpack(">II", emb[16:24])
                if best is None or w * h > best[0] * best[1]:
                    best = (w, h)
            return best
        if data[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xD8, 0x01, 0xFF) or 0xD0 <= marker <= 0xD7:
                    i += 1 if marker == 0xFF else 2
                    continue
                seg = struct.unpack(">H", data[i + 2:i + 4])[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return w, h
                i += 2 + seg
    except Exception:  # noqa: BLE001
        return None
    return None


def judge(data: bytes, ctype: str = "", headers: dict | None = None) -> tuple[bool, int, str]:
    """(ok, score, reason) for one candidate logo. The score ranks passing
    candidates: a bigger square mark wins."""
    hdr = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    if hdr.get("x-icon-fallback", "").lower() == "true":
        return False, 0, "placeholder (source found no icon)"
    if not data or len(data) < _MIN_BYTES:
        return False, 0, "too few bytes"
    if len(data) > _MAX_BYTES:
        return False, 0, "too big"
    if "svg" in (ctype or "") or data.lstrip()[:5] in (b"<svg ", b"<?xml"):
        # /api/logo serves same-origin: an SVG opened directly would run its
        # script on Neo's origin. Raster only.
        return False, 0, "svg refused"
    size = image_size(data)
    if not size:
        return False, 0, "unreadable image"
    w, h = size
    if min(w, h) < _MIN_SIDE:
        return False, 0, f"too small ({w}x{h})"
    if max(w, h) / max(1, min(w, h)) > _MAX_ASPECT:
        return False, 0, f"wordmark shape ({w}x{h})"
    return True, min(w, h, 512), f"ok ({w}x{h})"


def _fetch(url: str, *, headers: dict | None = None) -> tuple[bytes, str] | None:
    got = _fetch_full(url, headers=headers)
    return (got[0], got[1]) if got else None


def _fetch_full(url: str, *, headers: dict | None = None, want_image: bool = True,
                limit: int = _MAX_BYTES) -> tuple[bytes, str, dict] | None:
    req = urllib.request.Request(url, headers=headers or {
        "User-Agent": "Mozilla/5.0 (compatible; EchoBot/1.0)"})
    try:
        with net_reach.urlopen(req, timeout=8) as resp:
            if resp.status != 200:
                return None
            ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
            data = resp.read(limit + 1)
            if want_image and not (ctype.startswith("image/") or ctype in (
                    "application/octet-stream", "")):
                return None
            if len(data) > limit:
                return None
            return data, ctype, dict(resp.headers.items())
    except Exception:  # noqa: BLE001
        return None


def _site_icon_urls(domain: str) -> list[str]:
    """The site's OWN declared icons (apple-touch-icon first, a big square
    mark by design, then <link rel=icon> by declared size) plus the
    conventional /apple-touch-icon.png. The site knows its brand best; the
    aggregators are fallbacks."""
    import re
    from urllib.parse import urljoin
    base = f"https://{domain}/"
    found: list[tuple[int, str]] = []
    page = _fetch_full(base, want_image=False, limit=800_000)
    if page:
        html = page[0].decode("utf-8", "ignore")
        for tag in re.findall(r"<link\b[^>]*>", html, re.I):
            rel = re.search(r"rel=[\"']([^\"']+)", tag, re.I)
            href = re.search(r"href=[\"']([^\"']+)", tag, re.I)
            if not rel or not href:
                continue
            r = rel.group(1).lower()
            if "icon" not in r or "mask-icon" in r:
                continue
            sz = re.search(r"sizes=[\"'](\d+)x\d+", tag, re.I)
            px = int(sz.group(1)) if sz else (180 if "apple" in r else 32)
            found.append((px, urljoin(base, href.group(1).replace("&amp;", "&"))))
    found.sort(key=lambda t: -t[0])
    urls = [u for _, u in found if u.startswith("https://")]
    urls.append(urljoin(base, "/apple-touch-icon.png"))
    out: list[str] = []
    for u in urls:
        if u not in out:
            out.append(u)
    return out[:6]


def _sources(domain: str):
    if _LOGO_DEV_TOKEN:
        yield "logo.dev", f"https://img.logo.dev/{domain}?size=256&format=png&token={_LOGO_DEV_TOKEN}"
    for u in _site_icon_urls(domain):
        yield "site", u
    yield "icon.horse", f"https://icon.horse/icon/{domain}"
    yield "duckduckgo", f"https://icons.duckduckgo.com/ip3/{domain}.ico"
    yield "favicon", f"https://www.google.com/s2/favicons?domain={domain}&sz=256"


def search(domain: str) -> tuple[str | None, str | None, list[tuple[str, str]]]:
    """Try EVERY source, judge every candidate, keep the best that passes
    (stopping early only once a big square mark is in hand). Returns
    (data_uri, source, trail); trail is (source, verdict) per try, so a miss
    can say exactly why each source was refused."""
    best: tuple[int, str, str] | None = None
    trail: list[tuple[str, str]] = []
    for src, url in _sources(domain):
        got = _fetch_full(url)
        if not got:
            trail.append((src, "no image"))
            continue
        data, ctype, hdrs = got
        ok, score, why = judge(data, ctype, hdrs)
        trail.append((src, why))
        if not ok:
            continue
        if not ctype.startswith("image/"):
            ctype = "image/x-icon" if data[:4] == b"\x00\x00\x01\x00" else "image/png"
        uri = f"data:{ctype};base64," + base64.b64encode(data).decode()
        if best is None or score > best[0]:
            best = (score, uri, src)
        if score >= _GOOD_ENOUGH:
            break
    return (best[1], best[2], trail) if best else (None, None, trail)


_JUDGED: dict[tuple[str, int, int], bool] = {}


def _cached_passes(domain: str, data_uri: str | None, fetched_at) -> bool:
    """Re-judge a cached logo against the CURRENT gate (memoized per fetch)."""
    # Keyed on the bytes too: a refetch can land in the same second as the
    # entry it replaces, and must not inherit that entry's verdict.
    key = (domain, int(fetched_at or 0), hash(data_uri or ""))
    if key not in _JUDGED:
        ok = False
        if data_uri and "," in data_uri:
            head, b64 = data_uri.split(",", 1)
            try:
                ok = judge(base64.b64decode(b64), head[5:].split(";", 1)[0])[0]
            except Exception:  # noqa: BLE001
                ok = False
        _JUDGED[key] = ok
    return _JUDGED[key]


def resolve(store, domain: str | None, *, now: int | None = None, fetch: bool = True) -> str | None:
    """Return a ``data:`` URI logo for ``domain`` (cached), or None.

    ``fetch=False`` is cache-only (never hits the network) — used on the
    request path so the task list stays fast; a background pass warms the cache
    with ``fetch=True``.
    """
    domain = normalize_domain(domain)
    if not domain:
        return None
    now = now or int(time.time())
    _ensure_table(store)

    with store._conn() as c:
        row = c.execute(
            "SELECT data_uri, ok, fetched_at FROM org_logos WHERE domain=?", (domain,)
        ).fetchone()
    if row:
        data_uri, ok, fetched_at = row
        age = now - int(fetched_at or 0)
        if ok and age < _OK_TTL and _cached_passes(domain, data_uri, fetched_at):
            return data_uri
        if not ok and age < _MISS_TTL:
            return None  # negative-cached; don't refetch yet
    if not fetch:
        # Cache-only. A cached logo that fails today's gate is NOT served;
        # the fetch=True pass replaces it.
        if row and row[1] and _cached_passes(domain, row[0], row[2]):
            return row[0]
        return None

    found_uri, found_src, _trail = search(domain)

    with store._conn() as c:
        c.execute(
            """INSERT INTO org_logos (domain, data_uri, source, ok, fetched_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(domain) DO UPDATE SET
                 data_uri=excluded.data_uri, source=excluded.source,
                 ok=excluded.ok, fetched_at=excluded.fetched_at""",
            (domain, found_uri, found_src, 1 if found_uri else 0, now),
        )
    _forget_ok_domains()
    return found_uri


# Single-flight logo fetches. A miss is negative-
# cached for _MISS_TTL, but only AFTER search() finishes, and search() can
# take 8 s+ (one slow source is an 8 s urlopen timeout). Before this, every
# /api/logo request in that window started its OWN search on the event loop's
# default executor; the route's wait_for gave up at 8 s but the thread kept
# running. A Home load showing N expired-miss domains therefore parked N
# shared executor workers (12 on an 8-core box) for seconds each, starving
# every other asyncio.to_thread in the app. Now one fetch per domain runs at
# a time, on a small private pool, and concurrent callers join it.
_FETCH_WORKERS = 3
_FETCH_POOL = None
_INFLIGHT: dict = {}
_INFLIGHT_LOCK = threading.Lock()


def _fetch_pool():
    global _FETCH_POOL
    with _INFLIGHT_LOCK:
        if _FETCH_POOL is None:
            from concurrent.futures import ThreadPoolExecutor
            _FETCH_POOL = ThreadPoolExecutor(
                max_workers=_FETCH_WORKERS, thread_name_prefix="logo-fetch")
        return _FETCH_POOL


def fetch_single_flight(store, domain):
    """Start (or join) THE network resolve for ``domain``; returns a
    concurrent.futures.Future of the data URI, or None for no domain.
    At most one fetch per domain is in flight; the worker keeps running if
    a caller stops waiting, and writes the hit/miss row when it lands."""
    d = normalize_domain(domain)
    if not d:
        return None
    pool = _fetch_pool()
    with _INFLIGHT_LOCK:
        fut = _INFLIGHT.get(d)
        if fut is not None and not fut.done():
            return fut
        fut = pool.submit(resolve, store, d, fetch=True)
        _INFLIGHT[d] = fut

    def _done(f, d=d):
        with _INFLIGHT_LOCK:
            if _INFLIGHT.get(d) is f:
                del _INFLIGHT[d]
    fut.add_done_callback(_done)
    return fut


_WARMING: dict[str, float] = {}


def warm_async(store, domains) -> None:
    """Resolve domains in the background so the NEXT paint has a real logo;
    nothing waits on this. Debounced per domain (10 min)."""
    import threading
    t0 = time.time()
    todo = []
    for d in {normalize_domain(x) for x in (domains or []) if x}:
        if d and t0 - _WARMING.get(d, 0) > 600:
            _WARMING[d] = t0
            todo.append(d)
    if not todo:
        return

    def run():
        for d in sorted(todo):
            try:
                resolve(store, d, fetch=True)
            except Exception:  # noqa: BLE001
                pass
    threading.Thread(target=run, name="logo-warm", daemon=True).start()


def audit(store, domains, *, fetch: bool = True) -> list[dict]:
    """Verify each domain ends with a logo that passes the gate: one row per
    domain {domain, ok, source, why}. With fetch=True a missing or failing
    entry is searched again (ignoring the negative cache) before it is
    reported, so "missing" means every source was tried and refused."""
    out = []
    for d in sorted({normalize_domain(x) for x in (domains or []) if x}):
        uri = resolve(store, d, fetch=False)
        src = cached_source(store, d) if uri else None
        why = "cached"
        if not uri and fetch:
            uri, src, trail = search(d)
            cache_put(store, d, uri, src or "", now=int(time.time()))
            why = "; ".join(f"{s}: {v}" for s, v in trail)
        out.append({"domain": d, "ok": bool(uri), "source": src, "why": why})
    return out


def cache_put(store, domain: str | None, data_uri: str | None, source: str, *, now: int | None = None) -> None:
    """Write a resolved (or known-missing) logo into the cache."""
    domain = normalize_domain(domain)
    if not domain:
        return
    now = now or int(time.time())
    _ensure_table(store)
    with store._conn() as c:
        c.execute(
            """INSERT INTO org_logos (domain, data_uri, source, ok, fetched_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(domain) DO UPDATE SET
                 data_uri=excluded.data_uri, source=excluded.source,
                 ok=excluded.ok, fetched_at=excluded.fetched_at""",
            (domain, data_uri, source, 1 if data_uri else 0, now),
        )
    _forget_ok_domains()


_BRAIN_MISS_PREFIX = "brain-miss:"
BRAIN_MISS_TTL = 7 * 86400  # a Claude logo lookup that found nothing: retry weekly


def brain_miss_fresh(store, domain: str | None, *, now: int | None = None) -> bool:
    """True if a Claude (brain) logo lookup for ``domain`` recently found nothing.

    Stored as an ok=0 row keyed ``brain-miss:<domain>`` in the same cache, so
    the favicon path's own row for ``domain`` can't overwrite it."""
    domain = normalize_domain(domain)
    if not domain:
        return False
    _ensure_table(store)
    with store._conn() as c:
        row = c.execute("SELECT fetched_at FROM org_logos WHERE domain=?",
                        (_BRAIN_MISS_PREFIX + domain,)).fetchone()
    return bool(row) and (now or int(time.time())) - int(row[0] or 0) < BRAIN_MISS_TTL


def brain_miss_put(store, domain: str | None, *, now: int | None = None) -> None:
    domain = normalize_domain(domain)
    if not domain:
        return
    _ensure_table(store)
    with store._conn() as c:
        c.execute(
            """INSERT INTO org_logos (domain, data_uri, source, ok, fetched_at)
               VALUES (?,NULL,'brain-miss',0,?)
               ON CONFLICT(domain) DO UPDATE SET fetched_at=excluded.fetched_at""",
            (_BRAIN_MISS_PREFIX + domain, now or int(time.time())),
        )


def cached_source(store, domain: str | None) -> str | None:
    domain = normalize_domain(domain)
    if not domain:
        return None
    _ensure_table(store)
    with store._conn() as c:
        row = c.execute("SELECT source, ok FROM org_logos WHERE domain=?", (domain,)).fetchone()
    return row[0] if (row and row[1]) else None


def known_org_domain(store, text: str | None) -> str | None:
    """Match an org NAME in the text against logos we've already resolved —
    e.g. a title "Acme <> Globex" → globex.com (we have its logo) even
    when the meeting carries no participant emails. Skips the org's own internal domains so
    a client always wins over our own name."""
    if not text:
        return None
    # WHOLE-WORD match on the real text — the old squash-and-substring
    # approach matched a tool's stem 'read' inside 'already'/'ready'
    # (an unrelated thread then wore that tool's logo). An org name
    # must appear as its own word to count.
    # Whole words of the text, as a set. ``\bstem\b`` matches exactly when
    # stem (only [a-z0-9]) is one complete \w+ run of the text, so set
    # membership is the same test as the old per-domain regex search. The
    # task list runs this for ~240 tasks x ~100 logo domains per load; the
    # re.escape/compile-cache/search per pair was ~0.3s of every GET
    # /api/tasks.
    words = set(_WORD.findall(text.lower()))
    if not words:
        return None
    internal = _INTERNAL.snapshot()
    tools = GENERIC_TOOL_DOMAINS.union(_recorder_hosts())
    for d in _ok_domains(store):
        if (d or "").lower() in internal or d in tools:
            continue
        stem = _domain_stem(d)
        if len(stem) >= 4 and stem in words:
            return d
    return None


_WORD = _re.compile(r"\w+")


@functools.lru_cache(maxsize=4096)
def _domain_stem(d: str | None) -> str:
    return _re.sub(r"[^a-z0-9]", "", (d or "").split(".")[0])


def _use(store, conn):
    """The caller's open connection (left open: its owner closes it), else a
    fresh ``store._conn()`` as before. Lets the task list read every row's
    meeting facts on its one connection."""
    if conn is None:
        return store._conn()
    import contextlib
    return contextlib.nullcontext(conn)


def _meeting_id(thread_ts: str | None) -> str | None:
    """The cached meeting a task's thread stands for, or None."""
    from neo.core import app_capabilities

    src = app_capabilities.meeting_source()
    if src is None or not (thread_ts or "").startswith(src.thread_prefix):
        return None
    return thread_ts[len(src.thread_prefix):]


def _recorder_hosts() -> tuple[str, ...]:
    from neo.core import app_capabilities

    src = app_capabilities.meeting_source()
    return src.hosts if src else ()


def _is_tool_domain(domain: str) -> bool:
    return domain in GENERIC_TOOL_DOMAINS or domain in _recorder_hosts()


def is_blank_meeting(store, task: dict, *, conn=None) -> bool:
    """A meeting the recorder never actually captured — no summary, no real
    transcript, no participants. These get a blank icon (not a logo/emoji)."""
    mid = _meeting_id(task.get("thread_ts"))
    if mid is None:
        return False
    with _use(store, conn) as c:
        row = c.execute(
            "SELECT summary, transcript, participants_json FROM readai_meetings WHERE id=?",
            (mid,),
        ).fetchone()
    if not row:
        return False
    summary = (row[0] or "").strip()
    transcript = (row[1] or "").strip()
    try:
        parts = json.loads(row[2]) if row[2] else []
    except Exception:  # noqa: BLE001
        parts = []
    return not summary and len(transcript) < 80 and not parts


def task_domain(store, task: dict, *, conn=None) -> str | None:
    """The org domain whose logo best represents a task. Tiers:
      1. Recorded meeting → external client from participants (>=2 attendees).
      2. An email/URL domain mentioned in the title/summary.
      3. A known org name in the title (matches a logo we already have).
      4. Internal MEETING with no client → the org's own logo domain
         (org setting brand_org_logo_domain), if set.
      5. Otherwise None (the UI uses the themed emoji)."""
    mid = _meeting_id(task.get("thread_ts"))
    is_meeting = mid is not None
    text = f"{task.get('user_message') or ''} {task.get('summary') or ''}"
    if is_meeting:
        with _use(store, conn) as c:
            row = c.execute(
                "SELECT participants_json, owner_email FROM readai_meetings WHERE id=?",
                (mid,),
            ).fetchone()
        if row:
            d = domain_for_meeting(row[0], row[1])
            if d:
                return d
    # GENERIC-INFRASTRUCTURE DENYLIST (an unrelated thread once
    # wore a Google logo because the deliverable was a Google Sheet). A tool
    # logo is the LEAST distinctive thing about a task — logos are for
    # counterparties (clients, partners), never for the plumbing. Filtered
    # domains fall through to the themed emoji, which reads the topic.
    d = domain_from_text(text)
    if d and not _is_tool_domain(d):
        return d
    d = known_org_domain(store, text)
    if d and not _is_tool_domain(d):
        return d
    # Internal meeting → the org's own logo (option 1), UNLESS it's a
    # blank/uncaptured meeting, which should read as empty (no logo, no emoji).
    if is_meeting and not (is_blank_meeting(store, task) if conn is None
                           else is_blank_meeting(store, task, conn=conn)):
        return _own_logo_domain()
    return None


def logo_for_meeting_task(store, thread_ts: str, *, fetch: bool = True) -> str | None:
    """For a recorded meeting's task, resolve the client logo from the
    meeting's participants. Returns a cached data URI or None."""
    mid = _meeting_id(thread_ts)
    if mid is None:
        return None
    with store._conn() as c:
        row = c.execute(
            "SELECT participants_json, owner_email FROM readai_meetings WHERE id=?",
            (mid,),
        ).fetchone()
    if not row:
        return None
    domain = domain_for_meeting(row[0], row[1])
    return resolve(store, domain, fetch=fetch) if domain else None


import re as _re

_EMAIL_RE = _re.compile(r"[\w.+-]+@([\w-]+\.[\w.-]+)")
_URL_RE = _re.compile(r"https?://([\w-]+\.[\w.-]+)")


def domain_from_text(text: str | None) -> str | None:
    """Best-effort CLIENT domain from free text — the first external email or
    URL domain mentioned (skips internal/personal). Used for non-meeting tasks."""
    if not text:
        return None
    for m in _EMAIL_RE.finditer(text):
        d = normalize_domain(m.group(1))
        if d and d not in _INTERNAL and d not in _PERSONAL:
            return d
    for m in _URL_RE.finditer(text):
        d = normalize_domain(m.group(1))
        if d and d not in _INTERNAL and d not in _PERSONAL and (
            d != _own_host() and d not in _recorder_hosts()
        ):
            return d
    return None


def logo_ref(domain: str | None) -> str | None:
    """Same-origin URL of the cacheable logo endpoint for ``domain``, or None.

    Use this in API payloads INSTEAD of embedding ``resolve()``'s data URI. The
    task list embeds one logo per row and the same brand logo repeats across
    dozens of rows — that's hundreds of KB of duplicated base64 refetched on
    every navigation. A URL ref keeps the JSON tiny and lets the browser fetch +
    cache each logo exactly once from ``/api/logo/{domain}``."""
    if not domain:
        return None
    domain = normalize_domain(domain)
    return f"/api/logo/{domain}?v={LOGO_REV}" if domain else None


def app_icon_ref(store, app_slug: str | None, viewer: str | None) -> str | None:
    """The org app tile icon ref (``/api/org/apps/<slug>/icon?v=...``) for a
    task linked to ``app_slug`` — ONLY when ``viewer`` can see that app.

    The thread an
    app is built in wears the app's tile icon. The ref names the slug, so it
    must never reach a viewer who cannot see the app: no viewer, no access,
    no icon, or any error → None, and the caller falls through to the
    domain-logo tiers as if the task had no app."""
    slug = (app_slug or "").strip()
    v = (viewer or "").strip().lower()
    if not slug or not v:
        return None
    try:
        from neo.domain import org_apps
        if not org_apps.can_view(slug, v):
            return None
        spec = org_apps.get_spec(slug)
        if not spec:
            return None
        spec = {**spec, "slug": slug}
        from neo.web import app_icons
        return app_icons.icon_ref(store, spec)
    except Exception:  # noqa: BLE001 — an icon never breaks a task payload
        return None


def task_icon_ref(store, task: dict, viewer: str | None = None, *,
                  conn=None) -> str | None:
    """URL-ref form of :func:`task_icon_url` for API payloads (no embedded data
    URI). Tier 0: a task linked to an org app (``app_slug``) wears that app's
    tile icon for a ``viewer`` who can see the app (:func:`app_icon_ref`).
    Otherwise the domain logic; the endpoint resolves + caches the bytes."""
    ref = app_icon_ref(store, task.get("app_slug"), viewer)
    if ref:
        return ref
    if conn is None:
        return logo_ref(task_domain(store, task))
    return logo_ref(task_domain(store, task, conn=conn))


def task_icon_url(store, task: dict, *, fetch: bool = False) -> str | None:
    """The federated per-task icon pipeline. Returns a same-origin logo data
    URI when a real org logo is resolvable, else None (the UI then falls back
    to the themed emoji). Tiers, in order:

      1. Recorded meeting → client logo from participants.
      2. Any task         → client domain found in title/summary → logo.
      (Meeting thumbnails / recording first-frame are not available,
       so that tier is currently a no-op.)
    """
    domain = task_domain(store, task)
    if domain:
        return resolve(store, domain, fetch=fetch)
    return None
