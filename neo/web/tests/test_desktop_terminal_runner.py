"""The desktop app's remote-terminal loop, driven against a fake Neo server.

Found by this test: a refused ``sudo`` command threw a TDZ
ReferenceError in ``finish()`` and silently dropped every command after it in
the same poll batch. Pins: exit codes + output stream back, sudo is refused
locally unless admin is granted, the timeout kills the process group.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_DESKTOP = Path(__file__).resolve().parents[3] / "desktop"

_SMOKE = r"""
const http = require('http'), path = require('path');
const D = process.argv[2];
let queue = [
  { id: 'c1', command: 'echo hello; echo err 1>&2; exit 3', timeout_secs: 30 },
  { id: 'c2', command: 'sudo whoami', timeout_secs: 30 },
  { id: 'c3', command: 'sleep 60', timeout_secs: 5 },
  { id: 'c4', command: 'echo after', timeout_secs: 30 },
];
const reports = {};
const srv = http.createServer((req, res) => {
  let b = ''; req.on('data', (d) => b += d); req.on('end', () => {
    const j = JSON.parse(b || '{}');
    if (j.secret !== 'S') { res.writeHead(401); return res.end('{}'); }
    res.writeHead(200, { 'Content-Type': 'application/json' });
    if (req.url.endsWith('/poll')) {
      const cmds = queue.splice(0, 2);
      return res.end(JSON.stringify({ commands: cmds, permissions: { terminal: true, admin: false } }));
    }
    const r = reports[j.id] || (reports[j.id] = { out: '' });
    r.out += j.chunk || ''; if (j.done) { r.code = j.exit_code; r.error = j.error; }
    res.end('{"ok":true}');
  });
});
srv.listen(0, '127.0.0.1', () => {
  require(path.join(D, 'config.js')).save({ secret: 'S', serverBase: 'http://127.0.0.1:' + srv.address().port });
  const { TerminalRunner } = require(path.join(D, 'terminal.js'));
  new TerminalRunner().start();
  const t0 = Date.now();
  const tick = setInterval(() => {
    const done = ['c1', 'c2', 'c3', 'c4'].every((k) => reports[k] && 'code' in reports[k]);
    if (done || Date.now() - t0 > 40000) { clearInterval(tick); console.log(JSON.stringify(reports)); process.exit(0); }
  }, 250);
});
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_terminal_runner_against_fake_server(tmp_path):
    script = tmp_path / "smoke.js"
    script.write_text(_SMOKE)
    p = subprocess.run(["node", str(script), str(_DESKTOP)], capture_output=True, text=True,
                       timeout=60, env={"HOME": str(tmp_path), "PATH": f"{Path(shutil.which('node')).parent}:/usr/bin:/bin"})
    reports = json.loads(p.stdout.strip().splitlines()[-1])
    assert reports["c1"]["code"] == 3 and reports["c1"]["out"] == "hello\nerr\n"
    assert reports["c2"]["code"] == 126 and "sudo" in reports["c2"]["error"]
    assert reports["c3"]["code"] != 0 and "timed out" in reports["c3"]["out"]
    assert reports["c4"]["code"] == 0 and reports["c4"]["out"] == "after\n"
