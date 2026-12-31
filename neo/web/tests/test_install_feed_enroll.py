"""install.sh's feed enrollment runs against the REAL FeedClient signature.

step_feed called ``FeedClient(data_dir=...)`` in an
inline ``python -c``; the parameter is ``data_dir_``, so every enrollment
raised TypeError, install.sh logged one line and moved on, and new instances
silently ran public-channel only. These tests execute install.sh's own
step_feed function (extracted from the script, not retyped) with the
release layout pointed at this tree, against a local stand-in publisher.
"""
from __future__ import annotations

import http.server
import inspect
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
INSTALL_SH = REPO / "neo" / "install" / "install.sh"


def _bash_function(name: str) -> str:
    src = INSTALL_SH.read_text()
    m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", src, re.S | re.M)
    assert m, f"{name} not found in install.sh"
    return m.group(0)


class _Publisher(http.server.BaseHTTPRequestHandler):
    status = 200
    seen: list = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        type(self).seen.append((self.path, json.loads(body)))
        if type(self).status != 200:
            self.send_response(type(self).status)
            self.end_headers()
            self.wfile.write(b'{"error": "invite already used"}')
            return
        out = json.dumps({"instance_id": "inst-123", "channel": "beta"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


@pytest.fixture()
def publisher():
    _Publisher.seen = []
    _Publisher.status = 200
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Publisher)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv, _Publisher
    srv.shutdown()


def _release_root(tmp_path: Path) -> Path:
    """The install prefix with current/ (= $NEO_HOME) laid out like an installed release, pointing
    at THIS tree and this interpreter."""
    root = tmp_path / "opt-neo"
    cur = root / "current"
    (cur / ".venv" / "bin").mkdir(parents=True)
    (cur / ".venv" / "bin" / "python").symlink_to(sys.executable)
    (cur / "neo").symlink_to(REPO / "neo")
    return root


def _run_step_feed(tmp_path: Path, feed: str, invite: str = "INV-1",
                   email: str = "admin@example.com") -> subprocess.CompletedProcess:
    data = tmp_path / "var-lib-neo"
    data.mkdir(exist_ok=True)
    script = "\n".join([
        "set -euo pipefail",
        'log() { echo "LOG: $*"; }',
        "systemctl() { :; }",
        # as_neo is runuser + the instance env; the test runs as itself.
        'as_neo() { "$@"; }',
        _bash_function("step_feed"),
        "step_feed",
        'echo "FEED_WARN=${FEED_WARN:-}"',
    ])
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("ECHO_TURN")},
        "FEED": feed, "INVITE": invite, "ADMIN_EMAIL": email,
        "NEO_HOME": str(_release_root(tmp_path) / "current"), "NEO_DATA": str(data),
        "NEO_ETC": str(tmp_path),
    }
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True,
                          text=True, timeout=60)


def test_install_invokes_the_module_not_an_inline_call():
    body = _bash_function("step_feed")
    assert "neo/install/feed_enroll.py" in body
    assert "FeedClient(data_dir=" not in body
    assert '"$FEED" "$INVITE" "$ADMIN_EMAIL" --data-dir "$NEO_DATA"' in body


def test_the_enroll_call_binds_to_the_real_feedclient_signature():
    from neo.core.neo_feed_client import FeedClient
    # What feed_enroll does: one positional data dir + urlopen keyword...
    inspect.signature(FeedClient).bind("/fixed/neo-data", urlopen=None)
    inspect.signature(FeedClient.redeem).bind(
        object(), "https://feed", "INV", email="a@b.c")
    # ...and the spelling that broke every install really is refused.
    with pytest.raises(TypeError):
        inspect.signature(FeedClient).bind(data_dir="/fixed/neo-data")


def test_step_feed_enrolls_against_a_publisher(tmp_path, publisher):
    srv, handler = publisher
    feed = f"http://127.0.0.1:{srv.server_address[1]}"
    r = _run_step_feed(tmp_path, feed)
    assert r.returncode == 0, r.stderr
    assert "enrolled:" in r.stdout and "inst-123" in r.stdout
    assert "FEED_WARN=\n" in r.stdout + "\n"
    assert handler.seen and handler.seen[0][0] == "/v1/redeem"
    assert handler.seen[0][1]["invite"] == "INV-1"
    assert handler.seen[0][1]["email"] == "admin@example.com"
    meta = json.loads((tmp_path / "var-lib-neo" / "feed-client" / "instance.json").read_text())
    assert meta["instance_id"] == "inst-123"


def test_a_failed_enrollment_warns_but_does_not_abort(tmp_path, publisher):
    srv, handler = publisher
    handler.status = 409
    feed = f"http://127.0.0.1:{srv.server_address[1]}"
    r = _run_step_feed(tmp_path, feed)
    assert r.returncode == 0, r.stderr          # install continues
    m = re.search(r"^FEED_WARN=(.+)$", r.stdout, re.M)
    assert m, r.stdout
    assert "feed enrollment failed" in m.group(1)
    assert "TypeError" not in r.stdout


def test_summary_prints_the_loud_warning():
    body = _bash_function("summary")
    assert 'if [ -n "${FEED_WARN:-}" ]' in body
    assert "UPDATE-FEED ENROLLMENT FAILED" in body
    assert "feed_enroll.py" in body


def test_rerun_on_an_enrolled_box_is_success(tmp_path):
    sys.path.insert(0, str(REPO))
    from neo.install import feed_enroll
    d = tmp_path / "d" / "feed-client"
    d.mkdir(parents=True)
    (d / "instance.json").write_text(json.dumps({"instance_id": "x", "channel": "stable"}))
    out = feed_enroll.enroll("http://unused.invalid", "INV", data_dir=tmp_path / "d")
    assert out["instance_id"] == "x" and out["already_enrolled"] is True
