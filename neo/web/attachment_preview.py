"""Read-only HTML previews of draft-card attachments — no LibreOffice.

THE BUG: tapping an .xlsx or .eml chip on an email
draft card opened a blank page on iPhone. The /preview route converted office
files with ``soffice``, but this host has no libreoffice-calc ("source file
could not be loaded"), and .eml had no preview path at all — both fell back
to ``Content-Disposition: attachment``, which the iOS in-app browser paints
as a white page that never resolves.

This module renders those types itself, with the standard library only (the
web app runs from the app venv, which has no openpyxl):

* .xlsx / .xlsm — the workbook is a zip of XML; read the cached cell values
  (what openpyxl calls ``data_only=True``), one table per sheet.
* .csv / .tsv  — stdlib ``csv``.
* .eml         — stdlib ``email`` (policy=default): headers, the text body
  (an HTML-only body goes through ``neo.domain.email_html.sanitize_html``,
  the allowlist the draft cards already use), and its attachments' names.

EVERYTHING HERE IS UNTRUSTED INPUT. Every value is escaped; the page carries
no script and is served under a CSP that forbids script and every remote
load (see ``PREVIEW_HEADERS``). Work is bounded — rows, columns, sheets,
parsed XML elements, decompressed bytes and output bytes are capped, with a
visible "truncated" note — so a zip bomb or a million-row sheet cannot wedge
the event loop's threadpool. Each renderer returns ``None`` on any failure;
the route then serves ``fallback_page`` (a real download link), never a
blank response.
"""

from __future__ import annotations

import csv
import datetime as _dt
import html as _html
import io
import re
import zipfile
from xml.etree import ElementTree as ET

MAX_SHEETS = 20
MAX_ROWS = 500          # per sheet / csv
MAX_COLS = 50
MAX_CELL_CHARS = 2000
MAX_SHARED_STRINGS = 200_000
MAX_XML_EVENTS = 2_000_000   # per sheet: bounds work on a hostile workbook
MAX_MEMBER_BYTES = 64 * 1024 * 1024  # decompressed size of one zip member
MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_EML_BODY_CHARS = 300_000

SHEET_EXTS = frozenset({".xlsx", ".xlsm", ".csv", ".tsv"})
EML_EXTS = frozenset({".eml"})

# No script, no remote anything. Inline style only (the page's own <style>
# and the sanitizer's allowlisted style="" attributes).
CSP = ("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
       "form-action 'none'; frame-ancestors 'self'")
PREVIEW_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "private, no-store",
}

_esc = _html.escape

_CSS = """
body{font:14px -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
margin:0;padding:12px;color:#1a1a1a;background:#fff}
h1{font-size:16px;margin:0 0 12px;word-break:break-all}
h2{font-size:15px;margin:20px 0 8px}
.wrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
table{border-collapse:collapse;font-size:13px}
td,th{border:1px solid #d0d0d0;padding:3px 6px;vertical-align:top;
white-space:pre-wrap;max-width:40ch;overflow-wrap:anywhere}
th{background:#f3f3f3;color:#555;font-weight:600}
td.n{text-align:right;white-space:nowrap}
.note{color:#8a5a00;background:#fff7e0;padding:6px 8px;border-radius:4px;margin:8px 0}
.hdr td{border:none;padding:2px 8px 2px 0}.hdr td:first-child{color:#666}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.45 ui-monospace,Menlo,monospace}
.body{border-top:1px solid #ddd;margin-top:10px;padding-top:10px;overflow-wrap:anywhere}
a.dl{display:inline-block;margin-top:12px;padding:10px 14px;border-radius:6px;
background:#1f4fd1;color:#fff;text-decoration:none}
"""


def page(title: str, body_html: str) -> str:
    """Wrap already-escaped ``body_html`` in a minimal standalone document."""
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{_esc(title)}</title><style>{_CSS}</style></head>"
        f"<body><h1>{_esc(title)}</h1>{body_html}</body></html>"
    )


def fallback_page(name: str, download_href: str, size: int | None = None,
                  reason: str = "") -> str:
    """Shown when no preview could be produced: never a blank page — name the
    file and give a real download link."""
    sz = f" ({_human_size(size)})" if size is not None else ""
    why = f"<p>{_esc(reason)}</p>" if reason else ""
    return page(name or "attachment", (
        "<p>A preview isn't available for this file.</p>" + why +
        f"<a class=\"dl\" href=\"{_esc(download_href, quote=True)}\">"
        f"Download {_esc(name or 'attachment')}{_esc(sz)}</a>"
    ))


def _human_size(n: int | None) -> str:
    if n is None:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def _cell_text(v) -> str:
    s = "" if v is None else str(v)
    if len(s) > MAX_CELL_CHARS:
        s = s[:MAX_CELL_CHARS] + "…"
    return s


def _table_html(rows: list[list], numeric: list[list[bool]] | None = None) -> str:
    """Escaped HTML table with spreadsheet-style column letters / row numbers."""
    ncols = max((len(r) for r in rows), default=0)
    if not rows or not ncols:
        return "<p><em>(empty)</em></p>"
    out = ["<div class=\"wrap\"><table><tr><th></th>"]
    out += [f"<th>{_col_letter(i)}</th>" for i in range(ncols)]
    out.append("</tr>")
    for ri, row in enumerate(rows):
        out.append(f"<tr><th>{ri + 1}</th>")
        for ci in range(ncols):
            v = row[ci] if ci < len(row) else ""
            num = bool(numeric and ri < len(numeric) and ci < len(numeric[ri]) and numeric[ri][ci])
            cls = " class=\"n\"" if num else ""
            out.append(f"<td{cls}>{_esc(_cell_text(v), quote=False)}</td>")
        out.append("</tr>")
    out.append("</table></div>")
    return "".join(out)


def _col_letter(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _col_index(ref: str) -> int | None:
    m = re.match(r"([A-Za-z]{1,3})", ref or "")
    if not m:
        return None
    n = 0
    for ch in m.group(1).upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _finish(title: str, sections: list[str], truncated: bool) -> str:
    note = ("<div class=\"note\">Large file — this preview is truncated "
            f"(first {MAX_ROWS} rows × {MAX_COLS} columns per sheet, "
            f"up to {MAX_SHEETS} sheets). Download the file for everything.</div>"
            if truncated else "")
    body = note
    for s in sections:
        if len(body) + len(s) > MAX_HTML_BYTES:
            if not truncated:
                body = ("<div class=\"note\">Large file — this preview is "
                        "truncated. Download the file for everything.</div>") + body
            break
        body += s
    return page(title, body)


# ---------------------------------------------------------------------------
# .xlsx / .xlsm
# ---------------------------------------------------------------------------

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_M = "{%s}" % _NS_MAIN

# Built-in number formats that are dates/times (ECMA-376 18.8.30).
_BUILTIN_DATE_FMTS = set(range(14, 23)) | {45, 46, 47}


def _read_member(zf: zipfile.ZipFile, name: str) -> bytes | None:
    try:
        info = zf.getinfo(name)
    except KeyError:
        return None
    if info.file_size > MAX_MEMBER_BYTES:
        return None
    with zf.open(info) as f:
        data = f.read(MAX_MEMBER_BYTES + 1)
    return data if len(data) <= MAX_MEMBER_BYTES else None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _shared_strings(zf: zipfile.ZipFile) -> list[str]:
    out: list[str] = []
    try:
        info = zf.getinfo("xl/sharedStrings.xml")
    except KeyError:
        return out
    with zf.open(info) as f:
        for _ev, el in ET.iterparse(f, events=("end",)):
            if _local(el.tag) == "si":
                # Rich text: concatenate every <t> run, skipping phonetic <rPh>.
                t = el.find(_M + "t")
                if t is not None:
                    out.append(t.text or "")
                else:
                    out.append("".join(r.findtext(_M + "t") or "" for r in el.findall(_M + "r")))
                el.clear()
                if len(out) >= MAX_SHARED_STRINGS:
                    break
    return out


def _date_styles(zf: zipfile.ZipFile) -> set[int]:
    """Indices into cellXfs whose number format is a date/time."""
    raw = _read_member(zf, "xl/styles.xml")
    if not raw:
        return set()
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return set()
    custom_dates = set()
    numfmts = root.find(_M + "numFmts")
    if numfmts is not None:
        for nf in numfmts.findall(_M + "numFmt"):
            code = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", nf.get("formatCode", ""))
            if re.search(r"[dmyhs]", code, re.I):
                try:
                    custom_dates.add(int(nf.get("numFmtId", "-1")))
                except ValueError:
                    pass
    out = set()
    xfs = root.find(_M + "cellXfs")
    if xfs is not None:
        for i, xf in enumerate(xfs.findall(_M + "xf")):
            try:
                fid = int(xf.get("numFmtId", "0"))
            except ValueError:
                continue
            if fid in _BUILTIN_DATE_FMTS or fid in custom_dates:
                out.add(i)
    return out


def _excel_date(serial: float, date1904: bool) -> str:
    base = _dt.datetime(1904, 1, 1) if date1904 else _dt.datetime(1899, 12, 30)
    d = base + _dt.timedelta(days=serial)
    if d.hour == d.minute == d.second == 0:
        return d.date().isoformat()
    if serial < 1:
        return d.strftime("%H:%M:%S")
    return d.strftime("%Y-%m-%d %H:%M:%S")


def _fmt_number(s: str) -> str:
    try:
        x = float(s)
    except ValueError:
        return s
    if x == int(x) and abs(x) < 1e15:
        return str(int(x))
    return "%.10g" % x


def _sheet_list(zf: zipfile.ZipFile) -> tuple[list[tuple[str, str]], bool]:
    wb = ET.fromstring(_read_member(zf, "xl/workbook.xml") or b"")
    date1904 = False
    pr = wb.find(_M + "workbookPr")
    if pr is not None and pr.get("date1904") in ("1", "true"):
        date1904 = True
    rels: dict[str, str] = {}
    rraw = _read_member(zf, "xl/_rels/workbook.xml.rels")
    if rraw:
        for rel in ET.fromstring(rraw).iter("{%s}Relationship" % _NS_PKG_REL):
            tgt = rel.get("Target", "")
            if tgt.startswith("/"):
                tgt = tgt.lstrip("/")
            elif not tgt.startswith("xl/"):
                tgt = "xl/" + tgt
            rels[rel.get("Id", "")] = tgt
    sheets = []
    for sh in wb.iter(_M + "sheet"):
        rid = sh.get("{%s}id" % _NS_REL, "")
        target = rels.get(rid)
        if target:
            sheets.append((sh.get("name", "Sheet"), target))
    return sheets, date1904


def _read_sheet(zf, member, strings, date_styles, date1904):
    """Returns (rows, numeric_mask, truncated)."""
    grid: dict[int, dict[int, tuple[str, bool]]] = {}
    truncated = False
    events = 0
    try:
        info = zf.getinfo(member)
    except KeyError:
        return [], [], False
    with zf.open(info) as f:
        row_i = -1
        for ev, el in ET.iterparse(f, events=("end",)):
            events += 1
            if events > MAX_XML_EVENTS:
                truncated = True
                break
            tag = _local(el.tag)
            if tag == "c":
                ref = el.get("r", "")
                ci = _col_index(ref)
                rm = re.search(r"(\d+)$", ref)
                ri = int(rm.group(1)) - 1 if rm else row_i
                if ri < 0:
                    ri = 0
                if ci is None:
                    ci = len(grid.get(ri, {}))
                if ri >= MAX_ROWS or ci >= MAX_COLS:
                    truncated = True
                    el.clear()
                    if ri >= MAX_ROWS:
                        break
                    continue
                t = el.get("t", "n")
                v = el.find(_M + "v")
                val, num = "", False
                if t == "s" and v is not None and v.text is not None:
                    try:
                        val = strings[int(v.text)]
                    except (ValueError, IndexError):
                        val = ""
                elif t == "inlineStr":
                    val = "".join(x.text or "" for x in el.iter(_M + "t"))
                elif t == "b" and v is not None:
                    val = "TRUE" if (v.text or "").strip() == "1" else "FALSE"
                elif t in ("str", "e") and v is not None:
                    val = v.text or ""
                elif v is not None and v.text is not None:
                    num = True
                    try:
                        sidx = int(el.get("s", "0"))
                    except ValueError:
                        sidx = 0
                    if sidx in date_styles:
                        try:
                            val, num = _excel_date(float(v.text), date1904), False
                        except (ValueError, OverflowError):
                            val = v.text
                    else:
                        val = _fmt_number(v.text)
                if val != "":
                    grid.setdefault(ri, {})[ci] = (val, num)
                el.clear()
            elif tag == "row":
                try:
                    row_i = int(el.get("r", "0")) - 1
                except ValueError:
                    pass
                el.clear()
    if not grid:
        return [], [], truncated
    nrows = max(grid) + 1
    ncols = max(max(r) for r in grid.values()) + 1
    rows = [[grid.get(r, {}).get(c, ("", False))[0] for c in range(ncols)] for r in range(nrows)]
    mask = [[grid.get(r, {}).get(c, ("", False))[1] for c in range(ncols)] for r in range(nrows)]
    return rows, mask, truncated


def render_xlsx(name: str, raw: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            sheets, date1904 = _sheet_list(zf)
            if not sheets:
                return None
            strings = _shared_strings(zf)
            date_styles = _date_styles(zf)
            truncated = len(sheets) > MAX_SHEETS
            sections = []
            for sname, member in sheets[:MAX_SHEETS]:
                rows, mask, cut = _read_sheet(zf, member, strings, date_styles, date1904)
                truncated = truncated or cut
                sections.append(f"<h2>{_esc(sname)}</h2>" + _table_html(rows, mask))
        return _finish(name, sections, truncated)
    except Exception:  # noqa: BLE001 — any malformed workbook: caller falls back
        return None


# ---------------------------------------------------------------------------
# .csv / .tsv
# ---------------------------------------------------------------------------


def _decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def render_csv(name: str, raw: bytes) -> str | None:
    try:
        text = _decode_text(raw[:MAX_MEMBER_BYTES])
        delim = "\t" if name.lower().endswith(".tsv") else ","
        rows, truncated = [], len(raw) > MAX_MEMBER_BYTES
        for i, row in enumerate(csv.reader(io.StringIO(text, newline=""), delimiter=delim)):
            if i >= MAX_ROWS:
                truncated = True
                break
            if len(row) > MAX_COLS:
                truncated = True
                row = row[:MAX_COLS]
            rows.append(row)
        return _finish(name, [_table_html(rows)], truncated)
    except Exception:  # noqa: BLE001
        return None


def render_spreadsheet(name: str, raw: bytes) -> str | None:
    ext = _ext(name)
    if ext in (".csv", ".tsv"):
        return render_csv(name, raw)
    if ext in (".xlsx", ".xlsm"):
        return render_xlsx(name, raw)
    return None


# ---------------------------------------------------------------------------
# .eml
# ---------------------------------------------------------------------------


def render_eml(name: str, raw: bytes) -> str | None:
    import email
    from email import policy

    from neo.domain.email_html import sanitize_html

    try:
        msg = email.message_from_bytes(raw, policy=policy.default)
        rows = []
        for h in ("From", "To", "Cc", "Date", "Subject"):
            try:
                v = msg.get(h)
            except Exception:  # noqa: BLE001 — malformed header
                v = None
            if v is not None and str(v).strip():
                rows.append(f"<tr><td>{h}</td><td>{_esc(str(v))}</td></tr>")
        head = "<table class=\"hdr\">" + "".join(rows) + "</table>"

        body_html = ""
        part = None
        try:
            part = msg.get_body(preferencelist=("plain", "html"))
        except Exception:  # noqa: BLE001
            part = None
        if part is not None:
            try:
                text = part.get_content()
            except Exception:  # noqa: BLE001 — unknown charset etc.
                payload = part.get_payload(decode=True) or b""
                text = payload.decode("utf-8", "replace")
            if not isinstance(text, str):
                text = text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)
            text = text[:MAX_EML_BODY_CHARS]
            if part.get_content_subtype() == "html":
                body_html = f"<div class=\"body\">{sanitize_html(text)}</div>"
            else:
                body_html = f"<div class=\"body\"><pre>{_esc(text, quote=False)}</pre></div>"
        else:
            body_html = "<div class=\"body\"><em>(no text body)</em></div>"

        atts = []
        for a in msg.iter_attachments():
            fn = a.get_filename() or a.get_content_type() or "attachment"
            try:
                size = len(a.get_payload(decode=True) or b"")
            except Exception:  # noqa: BLE001
                size = None
            sz = f" — {_human_size(size)}" if size is not None else ""
            atts.append(f"<li>{_esc(fn)}{_esc(sz)}</li>")
            if len(atts) >= 100:
                break
        att_html = (f"<h2>Attachments ({len(atts)})</h2><ul>{''.join(atts)}</ul>"
                    if atts else "")
        subject = ""
        try:
            subject = str(msg.get("Subject") or "")
        except Exception:  # noqa: BLE001
            pass
        out = page(subject or name, head + body_html + att_html)
        return out if len(out) <= MAX_HTML_BYTES + 64 * 1024 else None
    except Exception:  # noqa: BLE001
        return None


def _ext(name: str) -> str:
    from pathlib import PurePath
    return PurePath(name or "").suffix.lower()


def render(name: str, ctype: str, raw: bytes) -> str | None:
    """Preview HTML for a type this module handles, else None."""
    ext = _ext(name)
    ct = (ctype or "").lower().split(";")[0].strip()
    if ext in SHEET_EXTS:
        return render_spreadsheet(name, raw)
    if ext in EML_EXTS or ct == "message/rfc822":
        return render_eml(name, raw)
    return None


def handles(name: str, ctype: str) -> bool:
    ct = (ctype or "").lower().split(";")[0].strip()
    return _ext(name) in SHEET_EXTS | EML_EXTS or ct == "message/rfc822"
