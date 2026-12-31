"""A guarded (non-super-admin) turn: process control and this server's own
internal addresses (neo/core/guard_rules.py).

Two rules, and the documented uses each one must leave alone:

* PROCESS CONTROL. Ending a process by name or by number is refused. A turn may
  still stop a job it started in the same command (``kill %1``, ``kill $!``).
* INTERNAL ADDRESSES. A network request to this server itself is refused unless
  it is the documented call: Neo's web port, under ``/api/`` or
  ``/internal/broker/``, carrying ``X-Neo-Turn-Token``.
"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from neo.core import guard_rules, workspace_guard

HDR = '-H "X-Neo-Turn-Token: $NEO_TURN_TOKEN"'
BASE = "http://127.0.0.1:${VULCAN_PORT:-8443}"


@pytest.fixture(autouse=True)
def _no_port(monkeypatch):
    monkeypatch.delenv("VULCAN_PORT", raising=False)


def deny(cmd, ws):
    return guard_rules.evaluate("Bash", {"command": cmd}, ws)


PROC_BLOCKED = [
    "pkill -f neo-web",
    "/usr/bin/pkill python",
    "killall python3",
    "killall5 -9",
    "env pkill node",
    "timeout 5 pkill node",
    "true; pkill node",
    "if true; then pkill node; fi",
    "x=$(pkill node)",
    'echo "$(pkill node)"',
    "bash -c 'pkill node'",
    "bash <<'EOF'\npkill node\nEOF",
    "fuser -k 9000/tcp",
    "kill 1234",
    "kill -9 1234",
    "kill -TERM -1",
    "kill -- -1234",
    "command kill 1234",
    "/bin/kill 1234",
    "kill $(pgrep -f neo-web)",
    "kill `pidof python3`",
    "pgrep -f neo-web | xargs kill",
    "pgrep -f neo-web | xargs -r kill -9",
    "PID=1234; kill $PID",
    "kill $PID",
    "sleep 5 & kill $! 1234",
    "python3 -c 'import os; os.kill(1234, 9)'",
    "python3 - <<'PY'\nimport os, signal\nos.killpg(1234, signal.SIGTERM)\nPY",
    "python3 -c \"import subprocess; subprocess.run(['pkill','node'])\"",
    "node -e 'process.kill(1234)'",
]

PROC_ALLOWED = [
    "sleep 5 & kill $!",
    "sleep 5 & kill \"$!\"",
    "sleep 5 & PID=$!; sleep 1; kill $PID",
    "sleep 5 & PID=$!\nkill -9 \"${PID}\"",
    "sleep 5 & kill %1",
    "sleep 5 & kill $(jobs -p)",
    "kill -l",
    "kill -0 1234",
    "pgrep -fa node",
    "ps aux | grep pkill",
    "grep -rn 'killall' notes/ | head",
    "grep -rn 'kill 1234' notes.txt",
    "echo 'never run pkill' > notes.md",
    "git log --grep 'kill 12'",
    "cat skill.md && ls skills/",
    "timeout 5 sleep 1",
    "python3 -c 'import os; os.kill(1234, 0)'",
    "neo skill list --user a@b.com",
    "neo skill read kill",
    "man kill",
]

NET_BLOCKED = [
    "curl -s http://127.0.0.1:9000/",
    "curl -s localhost:9000",
    "curl http://LOCALHOST:9000/json",
    "curl http://app.localhost:9000/json",
    "curl http://127.1:9000/",
    "curl http://127.9.9.9:9000/",
    "curl http://2130706433:9000/",
    "curl http://0x7f000001:9000/",
    "curl http://0177.0.0.1:9000/",
    "curl http://0.0.0.0:9000/",
    "curl 'http://[::1]:9000/'",
    "curl 'http://[::ffff:127.0.0.1]:9000/'",
    "curl http://169.254.169.254/x",
    "curl http://metadata.google.internal/x",
    "wget -qO- http://localhost:9000/",
    "wget -nd http://localhost:9000/",
    "wget -c http://localhost:9000/",
    "curl -sSfLo out.html http://localhost:9000/",
    "curl -sSLO http://localhost:9000/a",
    "nc 127.0.0.1 9000",
    "nc -z localhost 9000",
    "echo hi | nc localhost 9000",
    "ssh root@localhost id",
    "socat - TCP:127.0.0.1:9000",
    "openssl s_client -connect 127.0.0.1:9000",
    "exec 3<>/dev/tcp/127.0.0.1/9000",
    "cat < /dev/tcp/localhost/9000",
    "curl --unix-socket /run/x.sock http://x/",
    "bash -c 'curl localhost:9000'",
    "bash <<'EOF'\ncurl localhost:9000\nEOF",
    "x=$(curl -s localhost:9000)",
    'echo "$(curl -s localhost:9000)"',
    "timeout 5 curl localhost:9000",
    "H=127.0.0.1; curl http://$H:9000/",
    "for h in localhost; do curl http://$h:9000/; done",
    "python3 -c \"import urllib.request as u; u.urlopen('http://127.0.0.1:9000/')\"",
    "python3 - <<'PY'\nimport requests\nrequests.get('http://localhost:9000')\nPY",
    "python3 -c \"import socket; socket.create_connection(('127.0.0.1', 9000))\"",
    "node -e \"fetch('http://localhost:9000')\"",
    # Neo's own port, but not the documented call
    f"curl -s {BASE}/api/tasks",
    f"curl -s {BASE}/internal/turn/store {HDR}",
    f"curl -s {BASE}/ {HDR}",
    f"curl -s {BASE}/api/../internal/x {HDR}",
    f"curl -s {BASE}/api/%2e%2e/internal/x {HDR}",
    f"curl -s {BASE}/api/tasks http://127.0.0.1:9000/ {HDR}",
    f"curl -s {BASE}/api/tasks {HDR}; curl -s localhost:9000",
    f"curl -s {BASE}/api/tasks {HDR}; curl -s {BASE}/api/tasks",
    f"curl -s {BASE}/api/tasks {HDR} -x http://proxy.example:3128",
    f"curl -s {BASE}/api/tasks {HDR} --connect-to ::127.0.0.1:9000",
    f"curl -s http://127.0.0.1:${{VULCAN_PORT:-8443}}@h.example/api/ {HDR}",
    f"curl -s http://127.0.0.1:9000/api/tasks {HDR}",
]

NET_ALLOWED = [
    "curl -s https://api.example.com | jq .items",
    "curl -s https://api.example.com/v1?ref=localhost",
    "curl -s https://api.example.com -d 'redirect_uri=http://localhost:3000/cb'",
    "wget -q https://example.com/a.pdf",
    # the documented loopback calls
    f"curl -s {BASE}/api/org/apps {HDR}",
    f'curl -s "{BASE}/api/vault" {HDR}',
    f'curl -s -X POST "{BASE}/api/tasks/12/messages" \\\n'
    f"  {HDR} -H 'Content-Type: application/json' \\\n"
    "  -d '{\"body\": \"see http://localhost:9000 and kill 1234\"}'",
    f"curl -s http://127.0.0.1:8443/internal/broker/inbox-draft {HDR} "
    "-H 'Content-Type: application/json' -d @- <<'JSON'\n"
    "{\"body\": \"it runs on localhost:9000, don't pkill it\"}\nJSON",
    f"curl -s http://localhost:$VULCAN_PORT/api/integrations {HDR} | jq .",
    f"B={BASE}; curl -s $B/api/tasks {HDR}",
    f"X=$(curl -s {BASE}/api/tasks {HDR}); echo \"$X\"",
    f"curl -s '{BASE}/api/tasks?q=a&n=2' {HDR} > out.json",
    "python3 - <<'PY'\nimport os, urllib.request as u\n"
    "r = u.Request('http://127.0.0.1:8443/api/tasks', "
    "headers={'X-Neo-Turn-Token': os.environ['NEO_TURN_TOKEN']})\n"
    "print(u.urlopen(r).read())\nPY",
    # Neo's own commands reach loopback inside themselves
    "neo store search 'localhost outage'",
    "neo remind list",
    "neo pane goto https://example.com",
    "python3 tools/app_run.py demo --task 5",
    # text and servers, not requests
    "grep -rn 'localhost:9000' src/ | head",
    "echo 'open http://localhost:3000' > README.md",
    "cat > app.js <<'EOF'\nfetch('http://localhost:3000')\nEOF",
    "python3 -m http.server 8000 --bind 127.0.0.1",
    "python3 -c \"print('localhost')\"",
    "npm run dev -- --host 127.0.0.1",
]


@pytest.mark.parametrize("cmd", PROC_BLOCKED, ids=lambda c: c[:48])
def test_ending_other_processes_is_refused(tmp_path, cmd):
    why = deny(cmd, tmp_path)
    assert why and "process" in why, cmd


@pytest.mark.parametrize("cmd", PROC_ALLOWED, ids=lambda c: c[:48])
def test_own_jobs_and_plain_text_still_work(tmp_path, cmd):
    assert deny(cmd, tmp_path) is None, cmd


@pytest.mark.parametrize("cmd", NET_BLOCKED, ids=lambda c: c[:60])
def test_internal_addresses_are_refused(tmp_path, cmd):
    why = deny(cmd, tmp_path)
    assert why and "internal address" in why, cmd


@pytest.mark.parametrize("cmd", NET_ALLOWED, ids=lambda c: c[:60])
def test_documented_calls_and_outside_requests_still_work(tmp_path, cmd):
    assert deny(cmd, tmp_path) is None, cmd


def test_this_servers_own_name_and_address_count_as_internal(tmp_path, monkeypatch):
    monkeypatch.setattr(guard_rules, "_own_names", lambda: {"box7", "10.9.8.7"})
    assert deny("curl http://box7:9000/", tmp_path)
    assert deny("curl http://10.9.8.7:9000/", tmp_path)
    assert deny("curl http://10.9.8.8:9000/", tmp_path) is None


def test_the_web_port_follows_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("VULCAN_PORT", "8999")
    assert deny(f"curl http://127.0.0.1:8999/api/tasks {HDR}", tmp_path) is None


def test_odd_input_never_raises(tmp_path):
    for cmd in ("'", '"', "kill", "curl", "$(", "`", "<<", "kill $(", "curl '",
                "((", "a=", "for", "bash -c", "xargs", "curl http://[", "\\",
                "curl http://127.0.0.1:99999999/ '"):
        deny(cmd, tmp_path)


class _Store:
    def get_user(self, email):
        return {"boss@example.com": {"role": "super_admin"},
                "m@example.com": {"role": "member"}}.get(email)


def test_the_installed_hook_refuses_and_a_super_admin_has_no_hook(tmp_path):
    workspace_guard.ensure_workspace_guard(
        tmp_path, owner_email="m@example.com", store=_Store())
    hook = tmp_path / ".claude" / "echo_guard.py"

    def run(cmd):
        return subprocess.run(
            [sys.executable, str(hook)], text=True, capture_output=True, timeout=10,
            input=json.dumps({"tool_input": {"command": cmd}})).returncode

    assert run("pkill node") == 2
    assert run("curl localhost:9000") == 2
    assert run(f"curl -s {BASE}/api/tasks {HDR}") == 0
    workspace_guard.ensure_workspace_guard(
        tmp_path, owner_email="boss@example.com", store=_Store())
    assert not hook.exists()
