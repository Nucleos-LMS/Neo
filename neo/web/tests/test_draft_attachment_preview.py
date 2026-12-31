"""Draft-card attachment preview (neo/web/routes/api.py).

THE BUG: the card's attachment chips served a .docx with
``Content-Disposition: inline`` — browsers paint that as a white page that
never resolves. The fix: a /preview route that converts office documents to
PDF (every browser renders PDF), an honest ``attachment`` disposition on
anything a browser can't paint, and no more inline text/html (same-origin
script execution from a mailbox attachment).
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("fastapi")

from neo.web.routes import api  # noqa: E402

_DOCX_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


# ---------------------------------------------------------------------------
# What may render inline — the allowlist that keeps chips from white-paging.
# ---------------------------------------------------------------------------


def test_browser_renderable_allowlist():
    assert api._renders_in_browser("a.pdf", "application/pdf")
    assert api._renders_in_browser("a.png", "image/png")
    assert api._renders_in_browser("notes.txt", "text/plain")
    # Extension rescues a generic content type.
    assert api._renders_in_browser("a.pdf", "application/octet-stream")


def test_docx_html_svg_are_not_inline():
    # The white-page bug: a .docx must never claim inline.
    assert not api._renders_in_browser("scope.docx", _DOCX_CT)
    # Scriptable types on our origin: never inline.
    assert not api._renders_in_browser("mail.html", "text/html")
    assert not api._renders_in_browser("logo.svg", "image/svg+xml")


def test_disposition_follows_renderability():
    r = api._attachment_response("scope.docx", _DOCX_CT, b"x")
    assert r.headers["content-disposition"].startswith("attachment")
    r = api._attachment_response("scope.pdf", "application/pdf", b"x")
    assert r.headers["content-disposition"].startswith("inline")


# ---------------------------------------------------------------------------
# Office → PDF conversion (needs LibreOffice; skipped where absent).
# ---------------------------------------------------------------------------


@pytest.fixture()
def box(tmp_path, monkeypatch):
    """The launcher's stand-in: the same harness on the same run directory, without
    root and so without the isolation. test_doc_convert.py pins what the real one adds."""
    import os
    import subprocess
    from neo.domain import app_launch, app_runner, doc_convert
    calls = []

    def launch(run_dir, *, timeout_s, proxy_url, argv0=None):
        calls.append((run_dir, timeout_s, proxy_url))
        return subprocess.run([sys.executable, str(app_runner.HARNESS)], capture_output=True,
                              text=True, timeout=timeout_s,
                              env={"PATH": os.environ["PATH"], "ECHO_APP_RUN_DIR": str(run_dir)})
    monkeypatch.setattr(app_launch, "launch", launch)
    (tmp_path / "dev").write_text("Inter-| Receive\n face |bytes\n    lo: 0 0\n")
    monkeypatch.setattr(doc_convert, "_SCRIPT", doc_convert._SCRIPT.replace(
        "/proc/self/net/dev", str(tmp_path / "dev")))
    monkeypatch.setattr(doc_convert, "problem", lambda: None)
    monkeypatch.setattr(app_runner, "RUNS_ROOT", tmp_path / "app-runs")
    return calls


@pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice not installed")
def test_office_doc_converts_to_pdf_and_caches(box):
    docx = pytest.importorskip("docx")
    import io

    d = docx.Document()
    d.add_paragraph("preview me")
    buf = io.BytesIO()
    d.save(buf)
    raw = buf.getvalue()

    pdf = api._pdf_preview_bytes("scope test.docx", raw)
    assert pdf is not None and pdf[:5] == b"%PDF-"
    # Second call must come from the content-hash cache (same bytes out).
    assert api._pdf_preview_bytes("scope test.docx", raw) == pdf
    assert len(box) == 1 and box[0][2] is None   # one run, and without a network
    assert not box[0][0].exists()                # nothing of the document is left behind


def test_no_conversion_where_the_sandbox_still_has_a_network(box, tmp_path):
    from neo.domain import doc_convert
    with (tmp_path / "dev").open("a") as f:
        f.write("  eth0: 5 5\n")
    with pytest.raises(doc_convert.NotConverted):
        doc_convert.to_pdf(".docx", b"doc")


@pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice not installed")
def test_links_in_a_document_are_not_followed(tmp_path, monkeypatch, box):
    """A stranger's document, converted by the service: a linked picture must reach
    neither an inner address nor a file of this server."""
    import http.server
    import struct
    import threading
    import zipfile
    import zlib

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 40, 40, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress((b"\0" + b"\xff\0\0" * 40) * 40)) + chunk(b"IEND", b""))
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            self.wfile.write(png)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    (tmp_path / "local.png").write_bytes(png)
    frame = ('<text:p><draw:frame svg:width="3cm" svg:height="3cm" text:anchor-type="as-char">'
             '<draw:image xlink:href="%s" xlink:type="simple"/></draw:frame></text:p>')
    ns = "urn:oasis:names:tc:opendocument:xmlns:"
    doc = tmp_path / "a.odt"
    with zipfile.ZipFile(doc, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        z.writestr("content.xml", (
            f'<office:document-content xmlns:office="{ns}office:1.0" xmlns:text="{ns}text:1.0" '
            f'xmlns:draw="{ns}drawing:1.0" xmlns:svg="{ns}svg-compatible:1.0" '
            'xmlns:xlink="http://www.w3.org/1999/xlink" office:version="1.2"><office:body>'
            "<office:text><text:p>PLAIN</text:p>"
            + frame % f"http://127.0.0.1:{srv.server_address[1]}/p.png"
            + frame % (tmp_path / "local.png").as_uri()
            + "</office:text></office:body></office:document-content>"))
        z.writestr("META-INF/manifest.xml", (
            f'<manifest:manifest xmlns:manifest="{ns}manifest:1.0"><manifest:file-entry '
            'manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.text"/>'
            '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
            "</manifest:manifest>"))
    try:
        pdf = api._pdf_preview_bytes("a.odt", doc.read_bytes())
    finally:
        srv.shutdown()
        srv.server_close()
    assert pdf and pdf[:5] == b"%PDF-" and hits == []
    assert b"/Subtype/Image" not in pdf.replace(b" ", b"")


# ---------------------------------------------------------------------------
# Gmail-backed draft status poll — attachment id must survive the projection
# (regression: clicking the chip on a Gmail draft card 404'd because
# the status endpoint stripped each attachment's "gmail:<index>" id).
# ---------------------------------------------------------------------------


def test_gmail_mirror_attachments_keep_their_id():
    mirror = {
        "attachments": [
            {"id": "gmail:0", "name": "resume.pdf", "size": 123,
             "contentType": "application/pdf"},
        ],
    }
    rows = api._gmail_mirror_attachments(mirror)
    assert rows == [{"id": "gmail:0", "name": "resume.pdf", "size": 123,
                      "contentType": "application/pdf"}]


def test_gmail_mirror_attachments_empty_mirror():
    assert api._gmail_mirror_attachments({}) == []
    assert api._gmail_mirror_attachments({"attachments": []}) == []


def test_conversion_failure_is_a_page_with_the_reason_and_a_download(monkeypatch):
    # Never a 500, never a silent download.
    from neo.domain import doc_convert

    def _boom(*a, **k):
        raise doc_convert.NotConverted("the document took too long to convert")

    monkeypatch.setattr(doc_convert, "to_pdf", _boom)
    r = api._draft_attachment_preview_response("broken.docx", _DOCX_CT, b"not a docx", "/x/preview")
    assert r.status_code == 200 and b"took too long" in r.body and b"/x/content" in r.body


def test_the_converter_is_told_who_asks(monkeypatch, tmp_path):
    """Its limit per person counts nobody when the route leaves the person out."""
    from types import SimpleNamespace as NS
    from neo.domain import doc_convert
    asked = []

    def _boom(ext, raw, who=""):
        asked.append(who)
        raise doc_convert.NotConverted("no")
    monkeypatch.setattr(doc_convert, "to_pdf", _boom)
    monkeypatch.setattr(api._neo_paths, "web_data_dir", lambda: tmp_path)
    monkeypatch.setattr(api, "_user_from_session", lambda r: {"email": "a@example.com"})
    monkeypatch.setattr(api, "_scoped_store", lambda r: NS(get_task=lambda n: {"number": n}))
    monkeypatch.setattr(api, "_can_access", lambda *a: True)
    monkeypatch.setattr(api, "_card_audience_403", lambda *a, **k: None)
    monkeypatch.setattr(api, "_draft_attachment_payload", lambda *a: ("a.docx", _DOCX_CT, b"x"))
    monkeypatch.setattr(api, "_range_header", lambda r: None)
    api.api_draft_attachment_preview(1, "d", "a", NS(url=NS(path="/x/preview")))
    assert asked == ["a@example.com"]


# ---------------------------------------------------------------------------
# .xlsx / .eml chips opened a BLANK page on iPhone.
# This host has no libreoffice-calc, so soffice failed and the route fell back
# to a download — which the iOS in-app browser paints white. Spreadsheets and
# .eml now render as inline, script-free HTML with no LibreOffice at all, and
# a failed preview answers with an inline page + real download link.
# ---------------------------------------------------------------------------

import io as _io
import zipfile as _zipfile

from neo.web import attachment_preview as ap  # noqa: E402

_PREVIEW_PATH = "/api/tasks/7/drafts/d1/attachments/a1/preview"


def _xlsx_bytes(cells: dict[str, dict[str, object]]) -> bytes:
    """A minimal valid .xlsx built from stdlib (no openpyxl needed):
    {sheet_name: {"A1": value}}; str values go through sharedStrings."""
    strings: list[str] = []
    sheet_xml = []
    for sheet in cells.values():
        rows: dict[int, list[str]] = {}
        for ref, v in sheet.items():
            r = int("".join(ch for ch in ref if ch.isdigit()))
            if isinstance(v, str):
                strings.append(v)
                c = f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>'
            else:
                c = f'<c r="{ref}"><v>{v}</v></c>'
            rows.setdefault(r, []).append(c)
        body = "".join(f'<row r="{r}">{"".join(cs)}</row>' for r, cs in sorted(rows.items()))
        sheet_xml.append(
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{body}</sheetData></worksheet>")
    from xml.sax.saxutils import escape as _x
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rns = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    sheets = "".join(f'<sheet name="{_x(n, {chr(34): "&quot;"})}" sheetId="{i + 1}" r:id="rId{i + 1}"/>'
                     for i, n in enumerate(cells))
    rels = "".join(
        f'<Relationship Id="rId{i + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i + 1}.xml"/>'
        for i in range(len(cells)))
    sst = "".join(f"<si><t>{_x(s)}</t></si>" for s in strings)
    buf = _io.BytesIO()
    with _zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("xl/workbook.xml", f"<workbook {ns} {rns}><sheets>{sheets}</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{rels}</Relationships>')
        z.writestr("xl/sharedStrings.xml", f"<sst {ns}>{sst}</sst>")
        for i, x in enumerate(sheet_xml):
            z.writestr(f"xl/worksheets/sheet{i + 1}.xml", x)
    return buf.getvalue()


@pytest.fixture
def no_soffice(monkeypatch):
    """This host's reality: LibreOffice can't load a spreadsheet. Any soffice
    call fails, and we count them."""
    import subprocess
    calls = []

    def _boom(*a, **k):
        calls.append(a)
        raise FileNotFoundError("soffice")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: None)
    return calls


def _assert_inline_html(r):
    assert r.status_code == 200
    assert r.media_type.startswith("text/html")
    assert "charset=utf-8" in r.headers["content-type"]
    assert r.headers["content-disposition"].startswith("inline")
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "script-src" not in csp  # falls back to default-src 'none'
    assert r.headers["x-content-type-options"] == "nosniff"
    return r.body.decode("utf-8")


def test_xlsx_renders_inline_html_table_without_soffice(no_soffice):
    raw = _xlsx_bytes({"Summary": {"A1": "Account", "B1": "Total", "A2": "Acme <b>Co</b>",
                                   "B2": 1234.5, "C3": 7},
                       "Detail & notes": {"B2": "known-cell-42"}})
    r = api._draft_attachment_preview_response("books 2026.xlsx", "application/octet-stream",
                                               raw, _PREVIEW_PATH)
    html = _assert_inline_html(r)
    assert "<h2>Summary</h2>" in html and "<h2>Detail &amp; notes</h2>" in html
    assert "known-cell-42" in html and "1234.5" in html
    # Untrusted cell text is escaped, never markup.
    assert "Acme &lt;b&gt;Co&lt;/b&gt;" in html and "<b>Co" not in html
    assert "<script" not in html.lower()
    # The reliable path never needs LibreOffice.
    assert no_soffice == []


def test_xlsx_caps_and_truncation_note(no_soffice, monkeypatch):
    monkeypatch.setattr(ap, "MAX_ROWS", 3)
    raw = _xlsx_bytes({"S": {f"A{i}": f"row{i}" for i in range(1, 10)}})
    html = ap.render_xlsx("big.xlsx", raw)
    assert "row3" in html and "row4" not in html
    assert "truncated" in html


def test_csv_renders_escaped_table(no_soffice):
    raw = b'name,note\nalpha,"<img src=x onerror=alert(1)>"\n'
    r = api._draft_attachment_preview_response("list.csv", "text/csv", raw, _PREVIEW_PATH)
    html = _assert_inline_html(r)
    assert "alpha" in html and "&lt;img src=x" in html and "<img" not in html


_EML = (
    b"From: Ann Sender <ann@example.com>\r\n"
    b"To: bob@example.com\r\n"
    b"Cc: cat@example.com\r\n"
    b"Date: Tue, 01 Dec 2026 10:00:00 -0800\r\n"
    b"Subject: Q4 <numbers>\r\n"
    b"MIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="B"\r\n\r\n'
    b"--B\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
    b"Hello Bob, totals attached. <script>alert(1)</script>\r\n"
    b"--B\r\nContent-Type: application/pdf\r\n"
    b'Content-Disposition: attachment; filename="q4 report.pdf"\r\n'
    b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0xLjQK\r\n"
    b"--B--\r\n"
)


def test_eml_renders_headers_body_and_attachment_list(no_soffice):
    r = api._draft_attachment_preview_response("fwd.eml", "message/rfc822", _EML, _PREVIEW_PATH)
    html = _assert_inline_html(r)
    for want in ("ann@example.com", "bob@example.com", "cat@example.com",
                 "2026", "Q4 &lt;numbers&gt;", "Hello Bob, totals attached.",
                 "q4 report.pdf"):
        assert want in html, want
    # Header values are untrusted too: escaped in the header table itself.
    assert "<td>Subject</td><td>Q4 &lt;numbers&gt;</td>" in html
    assert "<numbers>" not in html
    assert "<script" not in html.lower()
    assert "&lt;script&gt;" in html


def test_eml_html_only_body_is_sanitized():
    raw = (b"From: a@example.com\r\nSubject: hi\r\nMIME-Version: 1.0\r\n"
           b"Content-Type: text/html; charset=utf-8\r\n\r\n"
           b"<p onclick=\"x()\">Visible text</p><script>steal()</script>"
           b"<img src=\"https://tracker.example/p.gif\"><a href=\"javascript:bad()\">l</a>")
    html = ap.render_eml("x.eml", raw)
    assert "Visible text" in html
    low = html.lower()
    assert "<script" not in low and "steal()" not in low
    assert "onclick" not in low and "<img" not in low and "tracker.example" not in low
    assert "javascript:" not in low


def test_failed_preview_returns_inline_fallback_with_download_link(no_soffice):
    # A corrupt .xlsx: HTML render fails, soffice fails → NOT a blank download.
    r = api._draft_attachment_preview_response("broken.xlsx", "application/octet-stream",
                                               b"PK\x03\x04 not really a zip", _PREVIEW_PATH)
    html = _assert_inline_html(r)
    assert "broken.xlsx" in html
    assert 'href="/api/tasks/7/drafts/d1/attachments/a1/content"' in html
    # Same for an office type with no HTML renderer (soffice unavailable).
    r = api._draft_attachment_preview_response("scope.docx", _DOCX_CT, b"x", _PREVIEW_PATH)
    assert "scope.docx" in _assert_inline_html(r)


def test_fallback_escapes_hostile_filename():
    html = ap.fallback_page('"><script>x()</script>.xlsx', '/c"x', 10)
    assert "<script" not in html.lower()
    assert 'href="/c&quot;x"' in html


def test_unknown_types_keep_download_behaviour(no_soffice):
    r = api._draft_attachment_preview_response("bundle.zip", "application/zip", b"PK", _PREVIEW_PATH)
    assert r.headers["content-disposition"].startswith("attachment")
    # Browser-native types still pass straight through.
    r = api._draft_attachment_preview_response("a.pdf", "application/pdf", b"%PDF-", _PREVIEW_PATH)
    assert r.headers["content-disposition"].startswith("inline")
    assert r.media_type == "application/pdf"


class _Req:
    class url:  # noqa: N801
        path = _PREVIEW_PATH


def test_preview_route_auth_unchanged(monkeypatch, no_soffice):
    """401 without a session, 404 without task access, 404 for a missing
    attachment — and the payload is never fetched before the gates pass."""
    fetched = []
    raw = _xlsx_bytes({"S": {"A1": "secret-cell"}})

    def _payload(*a, **k):
        fetched.append(a)
        return ("s.xlsx", "application/octet-stream", raw)

    class _Store:
        def get_task(self, n):
            return {"task_number": n}

    monkeypatch.setattr(api, "_scoped_store", lambda req: _Store())
    monkeypatch.setattr(api, "_draft_attachment_payload", _payload)

    monkeypatch.setattr(api, "_user_from_session", lambda req: None)
    r = api.api_draft_attachment_preview(7, "d1", "a1", _Req())
    assert r.status_code == 401 and not fetched

    monkeypatch.setattr(api, "_user_from_session", lambda req: {"email": "x@example.com"})
    monkeypatch.setattr(api, "_can_access", lambda task, req: False)
    r = api.api_draft_attachment_preview(7, "d1", "a1", _Req())
    assert r.status_code == 404 and not fetched

    monkeypatch.setattr(api, "_can_access", lambda task, req: True)
    monkeypatch.setattr(api, "_draft_attachment_payload", lambda *a, **k: None)
    r = api.api_draft_attachment_preview(7, "d1", "a1", _Req())
    assert r.status_code == 404

    monkeypatch.setattr(api, "_draft_attachment_payload", _payload)
    r = api.api_draft_attachment_preview(7, "d1", "a1", _Req())
    assert "secret-cell" in _assert_inline_html(r)


# ---------------------------------------------------------------------------
# Video plays inline, range-served (regression: a video linked in a draft
# did not load for preview — mp4 downloaded as octet-stream, and
# Safari/iOS will not play a <video> without 206 range responses).
# ---------------------------------------------------------------------------

_MP4 = bytes(range(256)) * 4  # 1024 bytes of stand-in video


@pytest.mark.parametrize("name,ctype,media", [
    ("demo.mp4", "video/mp4", "video/mp4"),
    ("demo.mp4", "application/octet-stream", "video/mp4"),
    ("demo.mov", "video/quicktime", "video/quicktime"),
    ("demo.webm", "video/webm", "video/webm"),
    ("demo.m4v", "", "video/mp4"),
])
def test_video_previews_inline(name, ctype, media):
    r = api._draft_attachment_preview_response(name, ctype, _MP4, _PREVIEW_PATH)
    assert r.status_code == 200
    assert r.headers["content-disposition"].startswith("inline")
    assert r.media_type == media
    assert r.headers["accept-ranges"] == "bytes"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_video_name_never_launders_html():
    # A mailbox claiming text/html on a .mp4 gets the vetted video type.
    r = api._attachment_response("x.mp4", "text/html", b"<script>", None)
    assert r.media_type == "video/mp4"
    assert not api._renders_in_browser("mail.html", "text/html")


def test_range_request_returns_206_slice():
    r = api._draft_attachment_preview_response(
        "demo.mp4", "video/mp4", _MP4, _PREVIEW_PATH, "bytes=0-99")
    assert r.status_code == 206
    assert r.body == _MP4[:100]
    assert r.headers["content-range"] == "bytes 0-99/1024"
    assert r.headers["content-disposition"].startswith("inline")
    assert r.media_type == "video/mp4"


@pytest.mark.parametrize("hdr,status,crange,body", [
    ("bytes=1000-", 206, "bytes 1000-1023/1024", _MP4[1000:]),
    ("bytes=-24", 206, "bytes 1000-1023/1024", _MP4[1000:]),
    ("bytes=1000-5000", 206, "bytes 1000-1023/1024", _MP4[1000:]),
    ("bytes=0-1", 206, "bytes 0-1/1024", _MP4[:2]),
    ("bytes=2000-", 416, "bytes */1024", b""),
    ("bytes=0-1,5-6", 200, None, _MP4),  # multi-range: whole body
    ("garbage", 200, None, _MP4),
])
def test_range_edges(hdr, status, crange, body):
    r = api._attachment_response("demo.mp4", "video/mp4", _MP4, hdr)
    assert r.status_code == status
    assert r.headers.get("content-range") == crange
    assert r.body == body


def test_zip_still_downloads_even_with_range():
    r = api._draft_attachment_preview_response(
        "bundle.zip", "application/zip", b"PK" * 50, _PREVIEW_PATH, "bytes=0-9")
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.media_type == "application/zip"


def test_routes_serve_range_over_http(monkeypatch):
    """End to end through the real routes: Range: bytes=0-99 on an mp4
    → 206 video/mp4 inline, on both /preview and /content."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    class _Store:
        def get_task(self, n):
            return {"task_number": n}

    monkeypatch.setattr(api, "_scoped_store", lambda req: _Store())
    monkeypatch.setattr(api, "_user_from_session", lambda req: {"email": "x@example.com"})
    monkeypatch.setattr(api, "_can_access", lambda task, req: True)
    monkeypatch.setattr(api, "_draft_attachment_payload",
                        lambda *a, **k: ("clip.mp4", "video/mp4", _MP4))
    app = FastAPI()
    app.include_router(api.router)
    c = TestClient(app)
    for leaf in ("preview", "content"):
        url = f"/api/tasks/7/drafts/d1/attachments/a1/{leaf}"
        r = c.get(url, headers={"Range": "bytes=0-99"})
        assert r.status_code == 206, (leaf, r.status_code)
        assert r.headers["content-type"].startswith("video/mp4")
        assert r.headers["content-disposition"].startswith("inline")
        assert r.headers["content-range"] == "bytes 0-99/1024"
        assert r.content == _MP4[:100]
        r = c.get(url)
        assert r.status_code == 200 and r.content == _MP4
