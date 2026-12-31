"""iOS app "Use a different server": the pieces must stay wired.

The behaviour (allowlist parsing, remembered choice, build-time refusal) is
tested in web/src/native/serverChoice.test.ts + capacitorServers.test.ts;
this pins the seams the Python side owns, so a refactor cannot silently drop
the picker or turn it into a free-text URL box.
"""
from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
_WEB = _REPO / "web"


def test_picker_rides_the_ios_only_login_script():
    tpl = (_REPO / "neo" / "web" / "templates" / "login.html").read_text()
    m = re.search(r"{% if native_app %}(.*?){% endif %}", tpl, re.S)
    assert m and "/app/native-auth.js" in m.group(1), "native-auth.js must load only inside the iOS app"
    entry = (_WEB / "src" / "native" / "nativeAuthEntry.ts").read_text()
    assert "installServerChoice()" in entry


def test_no_free_text_server_field():
    src = (_WEB / "src" / "native" / "serverChoice.ts").read_text()
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith(("*", "/*", "//")))
    assert "createElement('input')" not in code and "prompt(" not in code
    assert "innerHTML" not in code, "hosts must be set as text, never parsed as HTML"
    assert "s.alts.includes(h)" in code, "a remembered host must still be on the allowlist"
