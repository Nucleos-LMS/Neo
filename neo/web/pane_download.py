"""Pane download capture: a Download click in the pane lands in the TASK.

Problem (a vendor billing page): a Download button in the
right-pane browser saved the file into the Downloads folder of the machine
RUNNING the browser — the requester's Mac (desktop bridge) or the server's
Chromium — and nothing reached the task. Such buttons often have no href: the
page ``fetch()``es the PDF, wraps it in a blob: URL and clicks a synthetic
``<a download>``.

``capture()`` is one pane step (``action="download"``). It runs on the
session that owns the tab, over the SAME CDP session the pane already holds
(so it goes through the existing bridge tunnel for a desktop tab: no device
change, no raw CDP from a turn, CdpPolicy / browser_guard untouched), and
catches the file three ways, first one wins:

1. NETWORK — ``Fetch.enable`` at the Response stage on the tab's own
   session. A 2xx response that is an attachment (Content-Disposition) or a
   document-ish type (PDF, CSV, XLSX, ZIP, octet-stream...) is read with
   ``Fetch.getResponseBody``. A page fetch/XHR is fulfilled with the same
   bytes so the page keeps working; a navigation-download is aborted, so
   the device does not ALSO get a copy.
2. BLOB — an in-page hook (installed by ``Runtime.evaluate`` on the tab)
   holds every Blob handed to ``URL.createObjectURL`` and intercepts an
   ``<a download>`` / ``<a href=blob:>`` click (real, ``a.click()`` or a
   FileSaver-style ``dispatchEvent``) and ``window.open(blob:)``; the
   blob's bytes come back through the step and the device download is
   suppressed.
3. CHROME — a Playwright ``download`` event (the server runtime, where the
   download path is local). On a desktop tab that means the device took it
   — said in the answer as ``device_download``, never silently.

A popup the click opens (its opener is THIS tab) gets the network hook too
and is CLOSED when the step ends, whatever happened: every tab the step
opens is closed. A tab the human opens meanwhile is never touched.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import mimetypes
import os
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from neo.core import safe_files

log = logging.getLogger(__name__)

DEFAULT_WAIT_S = 20.0
MAX_WAIT_S = 28.0          # inside the act cap (38s) with room for the click
CLICK_TIMEOUT_MS = 8000
SETTLE_S = 2.0


def max_bytes() -> int:
    try:
        mb = float(os.environ.get("NEO_PANE_DOWNLOAD_MAX_MB") or 50)
    except ValueError:
        mb = 50.0
    return int(max(1.0, mb) * 1024 * 1024)


# Response types that ARE a downloaded file when the step is waiting for one.
DOWNLOAD_MIMES = frozenset({
    "application/pdf", "application/x-pdf", "application/octet-stream",
    "application/zip", "application/x-zip-compressed", "application/gzip",
    "text/csv", "application/csv", "text/tab-separated-values",
    "application/vnd.ms-excel", "application/msword", "application/rtf",
    "application/x-ofx", "application/ofx", "application/x-qfx",
    "application/vnd.intu.qfx", "application/xml", "text/xml",
})
_DOWNLOAD_MIME_PREFIXES = ("application/vnd.openxmlformats-officedocument.",
                           "application/vnd.oasis.opendocument.")
# Fetch patterns: the stages a file can arrive in. Images/scripts/styles
# never are, and pausing them would only slow the page.
INTERCEPT_TYPES = ("Document", "XHR", "Fetch", "Other")


def _headers(raw: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for h in raw or []:
        if isinstance(h, dict) and h.get("name"):
            out[str(h["name"]).lower()] = str(h.get("value") or "")
    return out


def _mime(headers: dict[str, str]) -> str:
    return (headers.get("content-type") or "").split(";", 1)[0].strip().lower()


def is_attachment(headers: dict[str, str]) -> bool:
    cd = (headers.get("content-disposition") or "").lower()
    return cd.startswith("attachment") or ("filename" in cd and not cd.startswith("inline"))


def is_download_response(resource_type: str | None, status: Any,
                         headers: dict[str, str]) -> bool:
    """True when a paused response is the file a Download click fetched."""
    try:
        code = int(status or 0)
    except (TypeError, ValueError):
        return False
    if not 200 <= code < 300 or resource_type not in INTERCEPT_TYPES:
        return False
    if is_attachment(headers):
        return True
    m = _mime(headers)
    return m in DOWNLOAD_MIMES or m.startswith(_DOWNLOAD_MIME_PREFIXES)


def disposition_filename(cd: str | None) -> str:
    """The filename a Content-Disposition names (RFC 6266 ``filename*``
    first), or ''."""
    if not cd:
        return ""
    m = re.search(r"filename\*\s*=\s*([^;]+)", cd, re.I)
    if m:
        v = m.group(1).strip().strip('"')
        if "''" in v:
            v = v.split("''", 1)[1]
        return unquote(v)
    m = re.search(r'filename\s*=\s*"([^"]*)"', cd, re.I) or \
        re.search(r"filename\s*=\s*([^;]+)", cd, re.I)
    return m.group(1).strip() if m else ""


_BAD = re.compile(r"[^A-Za-z0-9._ ()+,@=-]+")


def safe_name(name: str | None, mime: str = "", fallback: str = "download") -> str:
    """A bare file name: no directory, no dotfile, no control chars, <=150
    chars, with an extension from the MIME type when it has none."""
    n = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    n = _BAD.sub("_", n).strip(" ._")[:150]
    if not n:
        n = fallback
    if "." not in n.rsplit("/", 1)[-1]:
        ext = mimetypes.guess_extension(mime or "") or ""
        if ext in (".bin", ".a", ".obj") or mime == "application/octet-stream":
            ext = ""
        n += ext
    return n


def unique_path(save_dir: Path, name: str) -> Path:
    p = save_dir / name
    if not p.exists():
        return p
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    for i in range(1, 1000):
        q = save_dir / (f"{stem}-{i}.{ext}" if ext else f"{stem}-{i}")
        if not q.exists():
            return q
    return save_dir / f"{stem}-{int(time.time() * 1000)}{('.' + ext) if ext else ''}"


def save(save_dir: str | Path, data: bytes, *, name: str | None, mime: str = "",
         save_as: str | None = None) -> dict[str, Any]:
    """Write ``data`` under ``save_dir`` (never outside it) and answer
    ``{ok, filename, bytes, path, mime, sha256}``."""
    fname = safe_name(save_as or name, mime)
    if save_as and "." not in safe_name(save_as) and name and "." in name:
        # --save-as "march" keeps the real file's extension.
        fname = safe_name(save_as) + "." + name.rsplit(".", 1)[1][:10]
    if "/" in fname or fname in ("", ".", ".."):
        return {"ok": False, "error": "bad_name"}
    path = safe_files.put(save_dir, unique_path(Path(save_dir), fname).name, data)
    return {"ok": True, "filename": path.name, "bytes": len(data), "path": str(path),
            "mime": mime or (mimetypes.guess_type(path.name)[0] or ""),
            "sha256": hashlib.sha256(data).hexdigest()}


# The in-page half. Idempotent per document; ``armed`` gates it so a later
# ordinary click (the human's) downloads normally once the step is over.
HOOK_JS = r"""
() => {
  const W = window;
  if (!W.__neoDl) {
    const st = W.__neoDl = {armed: false, items: [], blobs: new Map()};
    const oc = URL.createObjectURL;
    URL.createObjectURL = function (o) {
      const u = oc.apply(this, arguments);
      try {
        if (o instanceof Blob) {
          st.blobs.set(u, o);
          if (st.blobs.size > 64) st.blobs.delete(st.blobs.keys().next().value);
        }
      } catch (e) {}
      return u;
    };
    const grab = (href, name) => {
      href = String(href || '');
      if (!st.armed) return false;
      if (!(href.startsWith('blob:') || (href.startsWith('data:') && name !== null))) return false;
      const b = st.blobs.get(href);
      const p = b ? Promise.resolve(b) : fetch(href).then(r => r.blob());
      p.then(bl => new Promise((res, rej) => {
          const fr = new FileReader();
          fr.onload = () => res([bl, fr.result]);
          fr.onerror = () => rej(fr.error);
          fr.readAsDataURL(bl);
        }))
       .then(([bl, du]) => st.items.push({name: name || '', mime: bl.type || '',
                                          b64: String(du).split(',', 2)[1] || ''}))
       .catch(e => st.items.push({error: String(e).slice(0, 200), name: name || ''}));
      return true;
    };
    const anchor = (a) => grab(a.href, a.hasAttribute('download') ? (a.getAttribute('download') || '') : null);
    const ac = HTMLAnchorElement.prototype.click;
    HTMLAnchorElement.prototype.click = function () {
      if (anchor(this)) return;
      return ac.apply(this, arguments);
    };
    const de = EventTarget.prototype.dispatchEvent;
    EventTarget.prototype.dispatchEvent = function (ev) {
      if (this instanceof HTMLAnchorElement && ev && ev.type === 'click' && anchor(this)) return false;
      return de.apply(this, arguments);
    };
    document.addEventListener('click', (ev) => {
      const t = ev.target;
      const a = t && t.closest ? t.closest('a[href]') : null;
      if (a && anchor(a)) ev.preventDefault();
    }, true);
    const wo = W.open;
    W.open = function (u) {
      if (grab(u, '')) return null;
      return wo.apply(this, arguments);
    };
  }
  W.__neoDl.armed = true;
  W.__neoDl.items = [];
  return true;
}
""".strip()
TAKE_JS = "() => { const s = window.__neoDl; if (!s) return []; const i = s.items; s.items = []; return i; }"
DISARM_JS = "() => { if (window.__neoDl) { window.__neoDl.armed = false; window.__neoDl.items = []; } }"


class _Capture:
    """What the step caught. ``found`` is the first file; later ones are
    counted (``also``) but a step saves exactly one."""

    def __init__(self, limit: int):
        self.limit = limit
        self.found: dict[str, Any] | None = None
        self.also = 0
        self.notes: list[str] = []
        self.done = False
        self.evt = asyncio.Event()
        self.tasks: set[asyncio.Task] = set()

    def offer(self, data: bytes, *, name: str, mime: str, source: str, url: str = "",
              named: bool = False) -> None:
        if self.found is not None:
            if hashlib.sha256(data).hexdigest() != self.found["sha256"]:
                self.also += 1
            elif name and not self.found["named"]:
                # The same bytes again from the page's own <a download=NAME>
                # (fetch -> blob -> click): the page's name beats the URL's.
                self.found.update(name=name, named=True)
            return
        if len(data) > self.limit:
            self.notes.append(f"too_large:{len(data)}")
            return
        self.found = {"data": data, "name": name, "mime": mime, "source": source,
                      "named": named or (source != "network" and bool(name)),
                      "url": url[:300], "sha256": hashlib.sha256(data).hexdigest()}
        self.evt.set()


def _fetch_handler(cdp: Any, cap: _Capture) -> Callable[[dict], None]:
    async def handle(params: dict) -> None:
        rid = params.get("requestId")
        resolved = False
        try:
            if cap.done or "responseStatusCode" not in params:
                return
            hdrs = _headers(params.get("responseHeaders"))
            rtype = params.get("resourceType")
            if not is_download_response(rtype, params.get("responseStatusCode"), hdrs):
                return
            try:
                if int(hdrs.get("content-length") or 0) > cap.limit:
                    cap.notes.append(f"too_large:{hdrs.get('content-length')}")
                    return
            except ValueError:
                pass
            body = await cdp.send("Fetch.getResponseBody", {"requestId": rid})
            raw = body.get("body") or ""
            data = base64.b64decode(raw) if body.get("base64Encoded") else raw.encode()
            url = str((params.get("request") or {}).get("url") or "")
            dname = disposition_filename(hdrs.get("content-disposition"))
            name = dname or unquote(urlparse(url).path.rsplit("/", 1)[-1])
            cap.offer(data, name=name, mime=_mime(hdrs), source="network", url=url,
                      named=bool(dname))
            if rtype in ("XHR", "Fetch") or (rtype == "Document" and not is_attachment(hdrs)):
                # The page asked for these bytes itself: hand them over, so a
                # fetch-then-blob page carries on (its blob click is caught
                # in-page), and an inline PDF still renders.
                keep = [h for h in params.get("responseHeaders") or []
                        if str(h.get("name") or "").lower()
                        not in ("content-encoding", "content-length", "transfer-encoding")]
                await cdp.send("Fetch.fulfillRequest", {
                    "requestId": rid, "responseCode": int(params["responseStatusCode"]),
                    "responseHeaders": keep, "body": base64.b64encode(data).decode()})
            else:
                # A navigation download: the file is in the task now; the
                # device does not also get a copy.
                await cdp.send("Fetch.failRequest", {"requestId": rid, "errorReason": "Aborted"})
            resolved = True
        except Exception as e:  # noqa: BLE001
            cap.notes.append(f"fetch:{type(e).__name__}")
        finally:
            if not resolved:
                try:
                    await cdp.send("Fetch.continueRequest", {"requestId": rid})
                except Exception:  # noqa: BLE001 — the request/target is gone
                    pass

    def on_paused(params: dict) -> None:
        t = asyncio.ensure_future(handle(params))
        cap.tasks.add(t)
        t.add_done_callback(cap.tasks.discard)
    return on_paused


async def _arm_fetch(cdp: Any, cap: _Capture) -> Callable[[], Any]:
    """Enable Response-stage interception on ``cdp``; returns the disarm."""
    handler = _fetch_handler(cdp, cap)
    cdp.on("Fetch.requestPaused", handler)
    await cdp.send("Fetch.enable", {"patterns": [
        {"urlPattern": "*", "resourceType": t, "requestStage": "Response"}
        for t in INTERCEPT_TYPES]})

    async def disarm() -> None:
        try:
            cdp.remove_listener("Fetch.requestPaused", handler)
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(cdp.send("Fetch.disable"), 3)
        except Exception:  # noqa: BLE001
            pass
    return disarm


class NeedsYes(Exception):
    """The click is on a site where a turn needs the person's yes."""


async def _press(page: Any, locator: Any, action: dict[str, Any]) -> None:
    ask = action.get("_may_act")
    if ask is None:
        await locator.click(timeout=CLICK_TIMEOUT_MS)
        return
    from neo.domain import browser_rule
    el, urls = await browser_rule.aimed(page, locator, CLICK_TIMEOUT_MS)
    no = await ask(urls)
    if no:
        raise NeedsYes(no)
    await el.click(timeout=CLICK_TIMEOUT_MS)


async def _click(page: Any, action: dict[str, Any]) -> str:
    """Click what the step names. ``click`` is a selector when one matches,
    else visible text. Returns how it clicked; '' when nothing to click
    (the step then only waits — e.g. the human clicks)."""
    sel = action.get("selector")
    text = action.get("text")
    either = action.get("click")
    if either and not sel and not text:
        try:
            n = await page.locator(str(either)).count()
        except Exception:  # noqa: BLE001 — not valid selector syntax
            n = 0
        if n:
            sel = either
        else:
            text = either
    if sel:
        await _press(page, page.locator(str(sel)).first, action)
        return "selector"
    if text:
        await _press(page, page.get_by_text(str(text)).first, action)
        return "text"
    return ""


async def capture(page: Any, cdp: Any, context: Any, action: dict[str, Any],
                  save_dir: str | None, *, local_downloads: bool = False) -> dict[str, Any]:
    """The ``download`` pane step on ``page`` (driven over ``cdp``)."""
    if not save_dir:
        return {"ok": False, "error": "no_attachments_dir",
                "msg": "This task has no workspace to save into."}
    try:
        wait = float(action.get("wait") or DEFAULT_WAIT_S)
    except (TypeError, ValueError):
        wait = DEFAULT_WAIT_S
    wait = max(1.0, min(wait, MAX_WAIT_S))
    cap = _Capture(max_bytes())
    disarms: list[Callable[[], Any]] = []
    popups: list[Any] = []
    hooked = False

    def on_page(newp: Any) -> None:
        async def adopt() -> None:
            try:
                if await newp.opener() is not page:
                    return  # not ours (the human's own new tab): never touched
            except Exception:  # noqa: BLE001
                return
            popups.append(newp)
            if cap.done or context is None:
                return
            try:
                pc = await context.new_cdp_session(newp)
                disarms.append(await _arm_fetch(pc, cap))

                async def detach(pc=pc) -> None:
                    try:
                        await asyncio.wait_for(pc.detach(), 3)
                    except Exception:  # noqa: BLE001
                        pass
                disarms.append(detach)
            except Exception as e:  # noqa: BLE001
                cap.notes.append(f"popup:{type(e).__name__}")
        t = asyncio.ensure_future(adopt())
        cap.tasks.add(t)
        t.add_done_callback(cap.tasks.discard)

    def on_download(dl: Any) -> None:
        async def take() -> None:
            name = getattr(dl, "suggested_filename", "") or ""
            if not local_downloads:
                cap.notes.append(f"device_download:{name}")
                return
            try:
                path = await dl.path()
                data = await asyncio.to_thread(Path(path).read_bytes)
                cap.offer(data, name=name, mime=mimetypes.guess_type(name)[0] or "",
                          source="browser", url=getattr(dl, "url", "") or "")
            except Exception as e:  # noqa: BLE001
                cap.notes.append(f"device_download:{name}:{type(e).__name__}")
        t = asyncio.ensure_future(take())
        cap.tasks.add(t)
        t.add_done_callback(cap.tasks.discard)

    clicked = ""
    try:
        disarms.append(await _arm_fetch(cdp, cap))
        try:
            hooked = bool(await page.evaluate(HOOK_JS))
        except Exception as e:  # noqa: BLE001 — the network path still works
            cap.notes.append(f"hook:{type(e).__name__}")
        if context is not None:
            context.on("page", on_page)
        page.on("download", on_download)
        clicked = await _click(page, action)

        async def drain() -> None:
            try:
                items = await page.evaluate(TAKE_JS)
            except Exception:  # noqa: BLE001 — navigated away: hook gone
                items = []
            for it in items or []:
                if not isinstance(it, dict):
                    continue
                if it.get("error"):
                    cap.notes.append(f"blob:{str(it['error'])[:80]}")
                    continue
                try:
                    data = base64.b64decode(str(it.get("b64") or ""))
                except Exception:  # noqa: BLE001
                    continue
                cap.offer(data, name=str(it.get("name") or ""),
                          mime=str(it.get("mime") or ""), source="blob")

        deadline = time.monotonic() + wait
        while cap.found is None and time.monotonic() < deadline:
            try:
                await asyncio.wait_for(cap.evt.wait(), 0.25)
            except asyncio.TimeoutError:
                pass
            if hooked and cap.found is None:
                await drain()
        # A page fetch caught on the wire usually becomes a blob <a download=
        # NAME> a moment later: give that click a beat, so the file keeps the
        # page's name and the device download is swallowed by the hook.
        settle_end = time.monotonic() + SETTLE_S
        while (hooked and cap.found is not None and not cap.found["named"]
               and cap.found["source"] == "network" and time.monotonic() < settle_end):
            await asyncio.sleep(0.2)
            await drain()
    except NeedsYes as e:
        return e.args[0]
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": type(e).__name__, "msg": str(e)[:300],
                **({"notes": cap.notes} if cap.notes else {})}
    finally:
        cap.done = True
        try:
            page.remove_listener("download", on_download)
        except Exception:  # noqa: BLE001
            pass
        if context is not None:
            try:
                context.remove_listener("page", on_page)
            except Exception:  # noqa: BLE001
                pass
        if cap.tasks:
            await asyncio.wait(set(cap.tasks), timeout=5)
        if hooked:
            try:
                await asyncio.wait_for(page.evaluate(DISARM_JS), 3)
            except Exception:  # noqa: BLE001
                pass
        for d in reversed(disarms):
            await d()
        closed = 0
        for pp in popups:
            try:
                await asyncio.wait_for(pp.close(), 5)
                closed += 1
            except Exception:  # noqa: BLE001
                pass
        cap.notes.extend([f"closed_popup:{closed}"] if closed else [])

    if cap.found is None:
        dev = [n.split(":", 1)[1] for n in cap.notes if n.startswith("device_download:")]
        out: dict[str, Any] = {"ok": False, "error": "no_download", "clicked": clicked or None,
                               "waited_s": wait}
        if dev:
            out["device_download"] = dev[0]
            out["msg"] = ("The browser saved the file on the device itself, not into "
                          "the task. Retry the step; if it repeats, ask the human to "
                          "attach the file.")
        if any(n.startswith("too_large") for n in cap.notes):
            out["error"] = "too_large"
            out["max_bytes"] = cap.limit
        if cap.notes:
            out["notes"] = cap.notes[:10]
        return out
    f = cap.found
    saved = await asyncio.to_thread(save, save_dir, f["data"], name=f["name"],
                                    mime=f["mime"], save_as=action.get("save_as"))
    if not saved.get("ok"):
        return saved
    saved.update({"source": f["source"], "clicked": clicked or None})
    if f.get("url"):
        saved["source_url"] = f["url"]
    if cap.also:
        saved["more_files_seen"] = cap.also
    return saved
