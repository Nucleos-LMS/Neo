"""Logos for Neo's own (internal) apps — the Apps grid tile art.

An internal app shows its own icon: one it ships, or by default a generated
graphic logo of its own.

Resolution, first hit wins:
  1. The app's OWN icon, shipped in its UI files: ``icon_file`` on the record,
     then what its entry HTML declares (apple-touch-icon / rel=icon), then the
     conventional names (icon.svg, logo.png, ...). An app may ship icon.svg.
  2. A GENERATED logo: one model call draws a square SVG mark from the app's
     name, category and description, stored in ``app_icon_gen`` so it is drawn
     once per name, not per paint.
  3. Nothing — the tile falls back to its glyph while (2) warms in the
     background, and the next paint has the logo.

SVG SAFETY. Icons are served from Neo's own origin, so an SVG opened directly
could run script there. Two independent locks: every SVG is rebuilt through an
element/attribute ALLOWLIST (no script, no foreignObject, no on*, no external
href), and the route serves it under ``CSP: sandbox`` + nosniff, which kills
script even if the allowlist ever missed something.
"""
from __future__ import annotations

import hashlib
import os
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET

log = logging.getLogger("neo.web.app_icons")

# Bump when generation or the serving gate changes, so browsers drop old art.
ICON_REV = "1"

# Kinds that are Neo's own apps. browser_session / api_key / service_account
# records are EXTERNAL services and get the brand logo by domain instead.
INTERNAL_KINDS = ("app", "service")

_MAX_SVG_BYTES = 200_000
_MAX_RASTER_BYTES = 1_000_000

_CONVENTIONAL = (
    "icon.svg", "icon.png", "app-icon.svg", "app-icon.png",
    "logo.svg", "logo.png", "apple-touch-icon.png",
    "img/icon.svg", "img/icon.png", "img/logo.svg", "img/logo.png",
    "assets/icon.svg", "assets/icon.png", "assets/logo.svg", "assets/logo.png",
    "favicon.svg", "favicon.png",
)

_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_NS = "http://www.w3.org/1999/xlink"

_ALLOWED_TAGS = {
    "svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline",
    "polygon", "defs", "linearGradient", "radialGradient", "stop", "clipPath",
    "mask", "title", "desc", "use", "symbol", "pattern", "text", "tspan",
    "filter", "feGaussianBlur", "feOffset", "feBlend", "feColorMatrix",
    "feMerge", "feMergeNode", "feFlood", "feComposite", "feDropShadow",
}
_ATTR_OK = re.compile(r"^[a-zA-Z][a-zA-Z0-9_:\-]*$")
_BAD_VALUE = re.compile(r"javascript:|data:|expression\s*\(|@import|url\(\s*['\"]?(?!#)", re.I)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def sanitize_svg(data: bytes | str) -> bytes | None:
    """The SVG rebuilt from an allowlist, or None if it isn't a usable SVG.

    Rebuilt rather than filtered: anything not named here does not survive,
    so a construct nobody thought of is dropped, not passed through."""
    if isinstance(data, str):
        data = data.encode("utf-8", "replace")
    if not data or len(data) > _MAX_SVG_BYTES:
        return None
    head = data[:2000].lower()
    if b"<!doctype" in head or b"<!entity" in data.lower():
        return None
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return None
    if _local(root.tag) != "svg":
        return None

    def rebuild(el, parent):
        name = _local(el.tag)
        if name not in _ALLOWED_TAGS:
            return
        out = ET.Element(f"{{{_SVG_NS}}}{name}") if parent is None else ET.SubElement(parent, f"{{{_SVG_NS}}}{name}")
        for k, v in el.attrib.items():
            if k.startswith(f"{{{_XLINK_NS}}}"):
                lk = "xlink:" + _local(k)
            else:
                lk = _local(k) if k.startswith("{") else k
            if not _ATTR_OK.match(lk) or lk.lower().startswith("on"):
                continue
            val = str(v)
            if lk in ("href", "xlink:href"):
                if not val.startswith("#"):
                    continue
                out.set(f"{{{_XLINK_NS}}}href" if lk == "xlink:href" else "href", val)
                continue
            if _BAD_VALUE.search(val):
                continue
            out.set(lk, val)
        if el.text and name in ("text", "tspan", "title", "desc", "style"):
            out.text = el.text
        for child in el:
            rebuild(child, out)
            # keep tails only inside text runs
        return out

    clean = rebuild(root, None)
    if clean is None or not len(clean):
        return None
    ET.register_namespace("", _SVG_NS)
    ET.register_namespace("xlink", _XLINK_NS)
    return ET.tostring(clean, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. The app's own icon
# ---------------------------------------------------------------------------

_LINK_RE = re.compile(r"<link\b[^>]*>", re.I)
_ATTR_RE = re.compile(r'([a-zA-Z\-]+)\s*=\s*("([^"]*)"|\'([^\']*)\'|([^\s>]+))')


def _declared_icons(html: str) -> list[str]:
    """Relative icon paths the entry page declares, apple-touch-icon first
    (a big square mark by design), then rel=icon by declared size."""
    found: list[tuple[int, str]] = []
    for tag in _LINK_RE.findall(html or ""):
        attrs = {m.group(1).lower(): (m.group(3) or m.group(4) or m.group(5) or "")
                 for m in _ATTR_RE.finditer(tag)}
        rel = attrs.get("rel", "").lower()
        href = attrs.get("href", "").strip()
        if "icon" not in rel or not href or href.startswith(("http:", "https:", "//", "data:")):
            continue
        size = 0
        m = re.search(r"(\d+)x\d+", attrs.get("sizes", ""))
        if m:
            size = int(m.group(1))
        if href.lower().endswith(".svg"):
            size = max(size, 512)
        if "apple-touch-icon" in rel:
            size += 10_000
        found.append((size, href.split("?")[0].split("#")[0].lstrip("./").lstrip("/")))
    return [h for _s, h in sorted(found, key=lambda t: -t[0])]


def _accept(data: bytes, ctype: str) -> tuple[bytes, str] | None:
    if not data:
        return None
    if "svg" in (ctype or "") or data.lstrip()[:5] in (b"<svg ", b"<?xml"):
        clean = sanitize_svg(data)
        return (clean, "image/svg+xml") if clean else None
    if len(data) > _MAX_RASTER_BYTES:
        return None
    try:
        from . import org_logos
        ok, _score, _why = org_logos.judge(data, ctype)
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        return None
    ct = ctype if (ctype or "").startswith("image/") else "image/png"
    return data, ct


_OWN_CACHE: dict[str, tuple[tuple, tuple[bytes, str] | None]] = {}


def own_icon(slug: str, spec: dict | None = None) -> tuple[bytes, str] | None:
    """(bytes, content_type) of the icon the app ships itself, or None.
    Memoised on the file manifest's hashes, so a new upload is seen at once
    and an unchanged app costs one metadata query per list."""
    from neo.domain import app_ui
    try:
        rows = app_ui.list_files(slug)
    except Exception:  # noqa: BLE001
        return None
    if not rows:
        return None
    explicit = str((spec or {}).get("icon_file") or "").strip().lstrip("/")
    sig = (explicit,) + tuple(sorted((r["path"], r.get("sha256") or "") for r in rows))
    hit = _OWN_CACHE.get(slug)
    if hit and hit[0] == sig:
        return hit[1]
    got = _own_icon_uncached(app_ui, slug, {r["path"] for r in rows}, explicit)
    _OWN_CACHE[slug] = (sig, got)
    forget_ref(slug)  # new art on disk: the next list must carry its hash
    return got


_UNSET = object()


def _own_icon_uncached(app_ui, slug: str, paths: set, explicit: str, *,
                       entry=_UNSET, conn=None) -> tuple[bytes, str] | None:
    """``entry`` (already known from the manifest) and ``conn`` (one open
    app_ui connection for every BLOB read) let the batched list path resolve
    without a connection per file; the defaults are the original reads."""
    def get(path):
        if conn is None:
            return app_ui.get_file(slug, path)
        return app_ui.get_file(slug, path, conn=conn)

    order: list[str] = []
    if explicit:
        order.append(explicit)
    if entry is _UNSET:
        entry = app_ui.entry_for(slug)
    if entry:
        f = get(entry)
        if f and f.get("content"):
            body = f["content"]
            html = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
            order += _declared_icons(html)
    order += list(_CONVENTIONAL)
    seen = set()
    for p in order:
        if p in seen or p not in paths:
            continue
        seen.add(p)
        f = get(p)
        if not f:
            continue
        body = f.get("content")
        if isinstance(body, str):
            body = body.encode("utf-8")
        got = _accept(body or b"", str(f.get("content_type") or ""))
        if got:
            return got
    return None


# ---------------------------------------------------------------------------
# 2. Generated logos
# ---------------------------------------------------------------------------

# Stores whose app_icon_gen table is known to exist, keyed by the db file's
# identity (path, device, inode) so a recreated file is created again. Every
# icon read used to run CREATE TABLE IF NOT EXISTS on its own connection
# first: 41 extra connections per Apps list.
_TABLE_READY: set = set()


def _table_key(store):
    path = getattr(store, "db_path", None)
    if not path or str(path) == ":memory:":
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (os.path.realpath(str(path)), st.st_dev, st.st_ino)


def _ensure_table(store) -> None:
    key = _table_key(store)
    if key is not None and key in _TABLE_READY:
        return
    _create_table(store)
    if key is not None:
        _TABLE_READY.add(key)


def _create_table(store) -> None:
    with store._conn() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS app_icon_gen (
                 slug TEXT PRIMARY KEY,
                 name_key TEXT NOT NULL,
                 svg BLOB,
                 ok INTEGER NOT NULL DEFAULT 0,
                 error TEXT,
                 created_at INTEGER NOT NULL
               )"""
        )


def _name_key(spec: dict) -> str:
    """What the art is drawn FROM. Renaming the app redraws it."""
    raw = "|".join(str(spec.get(k) or "") for k in ("display_name", "category", "description"))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


_GEN_RETRY_SECS = 6 * 3600   # a failed draw is retried, but not every paint


def generated_icon(store, spec: dict) -> bytes | None:
    """The stored generated logo for this app, if it is current."""
    _ensure_table(store)
    with store._conn() as c:
        row = c.execute("SELECT name_key, svg, ok FROM app_icon_gen WHERE slug=?",
                        (spec.get("slug"),)).fetchone()
    if row and row[2] and row[1] and row[0] == _name_key(spec):
        return bytes(row[1])
    return None


def _needs_generation(store, spec: dict, now: float) -> bool:
    _ensure_table(store)
    with store._conn() as c:
        row = c.execute("SELECT name_key, ok, created_at FROM app_icon_gen WHERE slug=?",
                        (spec.get("slug"),)).fetchone()
    if not row:
        return True
    if row[0] != _name_key(spec):
        return True
    if row[1]:
        return False
    return now - int(row[2] or 0) > _GEN_RETRY_SECS


_SYSTEM = (
    "You are a brand designer drawing an app icon as hand-written SVG. "
    "Reply with ONE <svg> element and nothing else: no prose, no markdown fence."
)

_PROMPT = """Design the app-icon LOGO for an internal business app.

App name: {name}
Category: {category}
What it does: {description}

Requirements:
- <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">, square, FULL-BLEED:
  the first shape is a background filling all 512x512 (no rounded corners, no
  margin: the launcher clips the corners itself).
- A bold, simple, memorable graphic MARK centred on that background — a
  symbol that says what the app does, like a real product logo (think iOS
  app icons). Not a generic stock glyph, not clip art.
- NO text, NO letters, NO numbers, NO initials.
- Rich colour: a gradient background is welcome; 2-4 colours total; the mark
  must read clearly at 48px.
- Allowed elements only: g, path, rect, circle, ellipse, line, polyline,
  polygon, defs, linearGradient, radialGradient, stop, clipPath, mask.
  No <script>, <style>, <image>, <text>, <foreignObject>, filters, external
  references or event attributes.
- Under 6000 characters."""


def _extract_svg(text: str | None) -> str | None:
    if not text:
        return None
    m = re.search(r"<svg\b.*?</svg>", text, re.S | re.I)
    return m.group(0) if m else None


def generate(store, spec: dict, *, complete=None) -> bytes | None:
    """Draw and store a logo for ``spec``. Returns the clean SVG or None.
    ``complete`` is injectable for tests; defaults to neo.core.intelligence."""
    if complete is None:
        from neo.core import intelligence

        def complete(prompt, **kw):
            # A logo is one cached org-wide artifact drawn in the background on
            # a list paint, not anyone's request: no requester to charge.
            return intelligence.complete(prompt, system_job="service_helper", **kw)
    name = str(spec.get("display_name") or spec.get("slug") or "").strip()
    prompt = _PROMPT.format(
        name=name or "(unnamed)",
        category=str(spec.get("category") or "General"),
        description=(str(spec.get("description") or "").strip()[:600] or "(no description)"),
    )
    clean = None
    error = "model returned nothing"
    for _attempt in range(2):
        text = complete(prompt, purpose="app_logo", tier="standard",
                        system=_SYSTEM, max_tokens=4000, timeout=90)
        svg = _extract_svg(text)
        if not svg:
            error = "no svg in reply"
            continue
        clean = sanitize_svg(svg)
        if clean:
            break
        error = "svg failed the allowlist"
    _ensure_table(store)
    with store._conn() as c:
        c.execute(
            """INSERT INTO app_icon_gen (slug, name_key, svg, ok, error, created_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(slug) DO UPDATE SET name_key=excluded.name_key,
                 svg=excluded.svg, ok=excluded.ok, error=excluded.error,
                 created_at=excluded.created_at""",
            (spec.get("slug"), _name_key(spec), clean, 1 if clean else 0,
             None if clean else error, int(time.time())),
        )
    if not clean:
        log.warning("app logo for %s not generated: %s", spec.get("slug"), error)
    forget_ref(str(spec.get("slug") or ""))  # a finished draw: the next list carries its hash
    return clean


# ---------------------------------------------------------------------------
# What the list hands out, and the background warmer
# ---------------------------------------------------------------------------

def resolve(store, spec: dict) -> tuple[bytes, str, str] | None:
    """(bytes, content_type, source) — own icon beats generated."""
    slug = str(spec.get("slug") or "")
    if not slug or spec.get("kind") not in INTERNAL_KINDS:
        return None
    own = own_icon(slug, spec)
    if own:
        return own[0], own[1], "own"
    gen = generated_icon(store, spec)
    if gen:
        return gen, "image/svg+xml", "generated"
    return None


_GLASS_BG = re.compile(
    r'^(\s*<rect\b)((?:(?!/?>)[^>])*?\bwidth="(?:512|100%)"(?:(?!/?>)[^>])*?\bheight="(?:512|100%)"(?:(?!/?>)[^>])*?)(\s*/?>)')
GLASS_BG_OPACITY = "0.3"


def glassify(data: bytes, ctype: str) -> bytes:
    """The tile's GLASS variant. Generated logos are drawn as a solid
    full-bleed background rect + a mark; this turns that leading background
    see-through so the frosted tile shows behind the mark, which stays
    solid. Anything that isn't that shape (a raster, an SVG whose first
    shape is not full-bleed) comes back unchanged."""
    if ctype != "image/svg+xml":
        return data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    head, sep, body = text.partition("</defs>")
    if not sep:
        m = re.match(r"(\s*<svg\b[^>]*>)(.*)", text, re.S)
        if not m:
            return data
        head, sep, body = m.group(1), "", m.group(2)
    m = _GLASS_BG.match(body)
    if not m or "opacity=" in m.group(2):
        return data
    body = f'{m.group(1)}{m.group(2)} opacity="{GLASS_BG_OPACITY}"{m.group(3)}' + body[m.end():]
    return (head + sep + body).encode("utf-8")


# The tile URL per slug, for a short while. Resolving one is a files query
# plus a generated-icon lookup — 83 sqlite opens and a quarter second across
# 72 apps, paid by EVERY apps-list call, after the list itself
# had been made free. The URL carries the content hash, so a stale entry
# names the previous art for at most the window; new art (an upload, a
# finished draw) forgets the entry on the way out.
#
# STALE-WHILE-REVALIDATE: the 60 s memo used to
# refill INLINE, so any list more than a minute after the last one paid
# ~0.5 s (2 s after a restart) re-resolving every internal icon. Now an entry
# past ICON_REF_TTL_SECS but younger than ICON_REF_STALE_SECS is served as is
# and ONE background thread refreshes it. Only an entry past the stale bound
# (or a missing one) is resolved inline, and the list path does that in one
# batch (icon_refs_for). forget_ref still drops an entry outright, and a
# background refresh that started before a forget never writes its result.
ICON_REF_TTL_SECS = float(os.environ.get("ICON_REF_TTL_SECS", "60"))
ICON_REF_STALE_SECS = float(os.environ.get("ICON_REF_STALE_SECS", "600"))
# slug -> (fetched_at monotonic, ref)
_REF_MEMO: dict[str, tuple[float, str | None]] = {}
_REF_LOCK = threading.Lock()
# Bumped by every forget_ref (per slug, and globally for "all"): a refresh
# that read the old art must not overwrite the forget.
_REF_GEN: dict[str, int] = {}
_REF_GEN_ALL = [0]
_REFILL_PENDING: dict[str, dict] = {}
_REFILL_STATE: dict = {"thread": None, "store": None}


def forget_ref(slug: str | None = None) -> None:
    """Drop one slug's memoised tile URL (or all of them)."""
    with _REF_LOCK:
        if slug is None:
            _REF_MEMO.clear()
            _REF_GEN_ALL[0] += 1
        else:
            _REF_MEMO.pop(slug, None)
            _REF_GEN[slug] = _REF_GEN.get(slug, 0) + 1


def _gen_of(slug: str) -> tuple[int, int]:
    return (_REF_GEN_ALL[0], _REF_GEN.get(slug, 0))


def _memo_state(slug: str, now: float):
    """('fresh'|'stale'|'miss', ref). Call under _REF_LOCK."""
    hit = _REF_MEMO.get(slug)
    if not hit:
        return "miss", None
    age = now - hit[0]
    if age < ICON_REF_TTL_SECS:
        return "fresh", hit[1]
    if age < max(ICON_REF_STALE_SECS, ICON_REF_TTL_SECS):
        return "stale", hit[1]
    return "miss", None


def icon_ref(store, spec: dict) -> str | None:
    """The tile's icon URL, or None when there is nothing to show yet.
    Versioned by content hash, so new art busts the browser cache."""
    slug = str(spec.get("slug") or "")
    now = time.monotonic()
    with _REF_LOCK:
        state, ref = _memo_state(slug, now)
    if state == "fresh":
        return ref
    if state == "stale":
        _queue_refill(store, [spec])
        return ref
    ref = _icon_ref_uncached(store, spec)
    with _REF_LOCK:
        _REF_MEMO[slug] = (now, ref)
    return ref


def icon_refs_for(store, specs) -> dict[str, str | None]:
    """{slug: icon_ref(store, spec)} for a whole list, identical values.

    Fresh and stale entries come from the memo (stale ones queue ONE
    background refresh); everything else is resolved in a single batch:
    one manifest read over app_ui_files, one read over app_icon_gen, BLOB
    reads only for apps whose files changed. Measured: 115 connections and
    ~0.5 s per list (184 and ~2 s after a restart) before this."""
    now = time.monotonic()
    out: dict[str, str | None] = {}
    need: list[dict] = []
    stale: list[dict] = []
    with _REF_LOCK:
        for spec in specs:
            slug = str(spec.get("slug") or "")
            if slug in out:
                continue
            state, ref = _memo_state(slug, now)
            if state == "miss":
                need.append(spec)
                out[slug] = None
                continue
            out[slug] = ref
            if state == "stale":
                stale.append(spec)
    if need:
        out.update(_resolve_and_store(store, need, now, inline=True))
    if stale:
        _queue_refill(store, stale)
    return out


def _resolve_and_store(store, specs, now: float, *, inline: bool) -> dict:
    with _REF_LOCK:
        gens = {str(s.get("slug") or ""): _gen_of(str(s.get("slug") or ""))
                for s in specs}
    try:
        refs = _icon_refs_batch(store, specs)
    except Exception:  # noqa: BLE001 — the batch is an optimisation
        log.exception("batched icon resolution failed; resolving per app")
        refs = {str(s.get("slug") or ""): _icon_ref_uncached(store, s)
                for s in specs}
    with _REF_LOCK:
        for slug, ref in refs.items():
            # Inline writes keep the original contract (the caller asked
            # now); a background refresh that a forget overtook is dropped.
            if inline or _gen_of(slug) == gens.get(slug):
                _REF_MEMO[slug] = (now, ref)
    return refs


def _queue_refill(store, specs) -> None:
    """Refresh ``specs`` on the ONE background refill thread."""
    with _REF_LOCK:
        for s in specs:
            slug = str(s.get("slug") or "")
            if slug:
                _REFILL_PENDING[slug] = dict(s)
        _REFILL_STATE["store"] = store
        t = _REFILL_STATE["thread"]
        if t is not None and t.is_alive():
            return
        t = threading.Thread(target=_refill_loop, name="app-icon-ref-refill",
                             daemon=True)
        _REFILL_STATE["thread"] = t
    t.start()


def _refill_loop() -> None:
    while True:
        with _REF_LOCK:
            if not _REFILL_PENDING:
                _REFILL_STATE["thread"] = None
                return
            batch = list(_REFILL_PENDING.values())
            _REFILL_PENDING.clear()
            store = _REFILL_STATE["store"]
        try:
            _resolve_and_store(store, batch, time.monotonic(), inline=False)
        except Exception:  # noqa: BLE001
            log.exception("icon ref refill failed")


# Digest of the last bytes seen per slug, so an unchanged icon is not
# re-hashed on every refill. Compared by identity first (the own-icon cache
# hands back the same object), then by value.
_DIGEST: dict[str, tuple[bytes, str]] = {}


def _digest(slug: str, data: bytes) -> str:
    hit = _DIGEST.get(slug)
    if hit is not None and (hit[0] is data or hit[0] == data):
        return hit[1]
    d = hashlib.sha256(data).hexdigest()[:10]
    _DIGEST[slug] = (data, d)
    return d


def _ref_for(slug: str, data: bytes) -> str:
    return f"/api/org/apps/{slug}/icon?v={ICON_REV}.{_digest(slug, data)}"


def _icon_ref_uncached(store, spec: dict) -> str | None:
    got = resolve(store, spec)
    if not got:
        return None
    return _ref_for(spec["slug"], got[0])


def _icon_refs_batch(store, specs) -> dict[str, str | None]:
    """``_icon_ref_uncached`` for many specs at once, same answers: own icon
    first (memoised on the file manifest exactly like own_icon), then the
    current generated logo, else None."""
    from neo.domain import app_ui
    out: dict[str, str | None] = {}
    internal = []
    for spec in specs:
        slug = str(spec.get("slug") or "")
        out[slug] = None
        if slug and spec.get("kind") in INTERNAL_KINDS:
            internal.append((slug, spec))
    if not internal:
        return out
    manifests = app_ui.manifests_for([slug for slug, _s in internal])
    no_own: list[tuple[str, dict]] = []
    conn = None
    try:
        for slug, spec in internal:
            rows = manifests.get(slug) or []
            got = None
            if rows:
                explicit = str((spec or {}).get("icon_file") or "").strip().lstrip("/")
                sig = (explicit,) + tuple(sorted(rows))
                hit = _OWN_CACHE.get(slug)
                if hit and hit[0] == sig:
                    got = hit[1]
                else:
                    if conn is None:
                        conn = app_ui._conn()
                    paths = [p for p, _h in rows]
                    got = _own_icon_uncached(
                        app_ui, slug, set(paths), explicit,
                        entry=app_ui._entry_from_paths(sorted(paths)), conn=conn)
                    _OWN_CACHE[slug] = (sig, got)
            if got:
                out[slug] = _ref_for(slug, got[0])
            else:
                no_own.append((slug, spec))
    finally:
        if conn is not None:
            conn.close()
    if not no_own:
        return out
    _ensure_table(store)
    gen: dict = {}
    want = [slug for slug, _s in no_own]
    with store._conn() as c:
        for i in range(0, len(want), 500):
            chunk = want[i:i + 500]
            for r in c.execute(
                    "SELECT slug, name_key, svg, ok FROM app_icon_gen WHERE slug IN"
                    f" ({','.join('?' * len(chunk))})", chunk).fetchall():
                gen[r[0]] = r
    for slug, spec in no_own:
        row = gen.get(slug)
        if row and row[3] and row[2] and row[1] == _name_key(spec):
            out[slug] = _ref_for(slug, bytes(row[2]))
    return out


_WARMING: dict[str, float] = {}
_WARM_LOCK = threading.Lock()
_WARM_DEBOUNCE = 600
_WARM_PER_PASS = 8


def warm_async(store, specs, *, complete=None) -> list[str]:
    """Draw missing logos in the background, one at a time, so the NEXT
    paint has them. Nothing waits on this. Returns the slugs queued."""
    now = time.time()
    todo: list[dict] = []
    with _WARM_LOCK:
        for s in specs:
            slug = s.get("slug")
            if not slug or s.get("kind") not in INTERNAL_KINDS:
                continue
            if now - _WARMING.get(slug, 0) < _WARM_DEBOUNCE:
                continue
            try:
                if own_icon(slug, s) or not _needs_generation(store, s, now):
                    continue
            except Exception:  # noqa: BLE001
                continue
            _WARMING[slug] = now
            todo.append(dict(s))
            if len(todo) >= _WARM_PER_PASS:
                break
    if not todo:
        return []

    def run():
        for s in todo:
            try:
                generate(store, s, complete=complete)
            except Exception:  # noqa: BLE001
                log.exception("app logo generation failed for %s", s.get("slug"))

    threading.Thread(target=run, name="app-icon-warm", daemon=True).start()
    return [s["slug"] for s in todo]
