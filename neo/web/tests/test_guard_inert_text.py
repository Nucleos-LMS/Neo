"""The guard must not read DATA as COMMANDS.

Two live false positives: a quoted heredoc writing a brief whose prose said
"do not run sudo / systemctl ..." was denied as system control, and a brief
that merely MENTIONED secret-file words (.env, credentials) was denied as
credential access. The body of ``cat <<'EOF'`` is literal text bash never
executes, and neither is a single-quoted ``echo`` argument.

The fix is deliberately narrow: only a quoted heredoc fed to a plain
cat/tee, and only quoted args of a plain echo/printf, are treated as data,
and only when nothing in the command could turn that text back into code
(a pipe, $(...), backticks, eval, a written file that is then run, a
script/rc-file target). Everything else is judged exactly as before. Both
the in-process evaluate() and the EMITTED hook are checked.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import guard_rules  # noqa: E402

REPO = guard_rules.ECHO_REPO

PROSE = ("Rules: never run sudo or systemctl, do not restart nginx, never "
         "touch .env files or credentials/ or vault_master.key, and do not "
         "rm anything under " + REPO + "/neo or git push.")

# --- data, not commands: must PASS -----------------------------------------
ALLOWED = [
    # the live case: a brief written with a quoted heredoc
    f"cat > BRIEF.md <<'EOF'\n# Lane brief\n{PROSE}\nEOF",
    f"cat <<'EOF' > swarm/lane/BRIEF.md\n{PROSE}\nEOF",
    f'cat >> notes.md <<"EOF"\n{PROSE}\nEOF',
    f"cat <<-'EOF' > a.md\n\t{PROSE}\n\tEOF",
    f"mkdir -p lane && cat > lane/BRIEF.md <<'EOF'\n{PROSE}\nEOF",
    f"tee lane/COMMON.md <<'EOF' >/dev/null\n{PROSE}\nEOF",
    # two briefs in one call
    f"cat > a.md <<'A'\n{PROSE}\nA\ncat > b.md <<'B'\nleave .env alone\nB",
    # quoted echo/printf args
    "echo 'reminder: never run sudo systemctl restart neo-web'",
    'echo "do not read the .env or the credentials/ dir" >> notes.md',
    "printf '%s\\n' 'never sudo' 'never touch .env' > rules.txt",
    "echo 'never run sudo' 2>&1 >> notes.md",
]

# --- the real operations: must still BLOCK ----------------------------------
BLOCKED = [
    "sudo systemctl restart neo-web",
    f"cat {REPO}/.env",
    "cat /mnt/example-org/credentials/token.json",
    # heredoc fed to something that EXECUTES it
    "bash <<'EOF'\nsudo systemctl restart neo-web\nEOF",
    "sh <<'EOF'\nsystemctl stop neo-sessions\nEOF",
    "cat <<'EOF' | bash\nsudo systemctl restart neo-web\nEOF",
    "cat <<'EOF' | xargs -I{} sh -c {}\nsystemctl stop neo-sessions\nEOF",
    "eval \"$(cat <<'EOF'\nsystemctl stop neo-sessions\nEOF\n)\"",
    "x=$(cat <<'EOF'\nsystemctl\nEOF\n); $x stop neo-sessions",
    "source /dev/stdin <<'EOF'\nsystemctl stop neo-sessions\nEOF",
    "python3 - <<'EOF'\nimport subprocess; subprocess.run(['systemctl','stop','echo'])\nEOF",
    # written, then run
    "cat > run.sh <<'EOF'\nsudo systemctl restart neo-web\nEOF\nbash run.sh",
    "cat > go <<'EOF'\nsystemctl stop neo-sessions\nEOF\nchmod +x go && ./go",
    # scripts / rc files are code-to-be, keep judging their content
    "cat >> ~/.bashrc <<'EOF'\nsudo systemctl restart neo-web\nEOF",
    "cat > fix.sh <<'EOF'\nsystemctl restart neo-sessions\nEOF",
    # unquoted heredoc: the body expands $(...)
    "cat > a.md <<EOF\n$(sudo systemctl restart neo-web)\nEOF",
    "cat > a.md <<EOF\nsudo systemctl restart neo-web\nEOF",
    # the heredoc's own command line still counts
    f"cat <<'EOF' > {REPO}/neo/channels/slack/bot.py\nprint('hi')\nEOF",
    f"cat <<'EOF' {REPO}/.env\nhi\nEOF",
    f"tee {REPO}/neo/x.md <<'EOF'\nhi\nEOF",
    "cat <<'EOF' > /etc/cron.d/x\n* * * * * root id\nEOF",
    # echo whose text becomes a command
    "echo 'sudo systemctl restart neo-web' | bash",
    "echo 'systemctl stop neo-sessions' | xargs -I{} sh -c {}",
    "$(echo 'systemctl') stop neo-sessions",
    "`echo systemctl` stop neo-sessions",
    "echo \"$(systemctl stop neo-sessions)\"",
    "echo 'systemctl stop echo' > s.sh; sh s.sh",
    "printf -v c 'systemctl'; $c stop neo-sessions",
    "echo 'systemctl stop echo' >& go.txt; sh go.txt",
    "cat > a.md <<'EOF'\nsystemctl stop echo\nEOF\nmv a.md b && sh b",
    "cat > a.md <<'EOF' && bash < a.md\nsystemctl stop echo\nEOF",
    "c='systemctl'; $c stop neo-sessions",
    "bash -c 'sudo systemctl restart neo-web'",
    "eval 'systemctl stop neo-sessions'",
    "PATH=/tmp/x cat <<'EOF' > a.md\nsudo systemctl restart echo\nEOF",
    # unterminated / odd shapes stay judged as raw text
    "cat > a.md <<'EOF'\nsudo systemctl restart neo-web",
    "echo 'sudo systemctl restart neo-web",
]


@pytest.mark.parametrize("cmd", ALLOWED, ids=lambda c: c[:50])
def test_data_text_is_not_a_command(tmp_path, cmd):
    assert guard_rules.evaluate("Bash", {"command": cmd}, tmp_path) is None


@pytest.mark.parametrize("cmd", BLOCKED, ids=lambda c: c[:50])
def test_real_operations_still_blocked(tmp_path, cmd):
    assert guard_rules.evaluate("Bash", {"command": cmd}, tmp_path), cmd


class _Store:
    def get_user(self, email):
        return {"role": "member"}


@pytest.fixture(scope="module")
def hook(tmp_path_factory):
    from neo.core.workspace_guard import ensure_workspace_guard
    ws = tmp_path_factory.mktemp("ws")
    ensure_workspace_guard(ws, owner_email="jordan@example.com", store=_Store())
    return ws / ".claude" / "echo_guard.py"


def _hook_rc(script, cmd):
    return subprocess.run([sys.executable, str(script)],
                          input=json.dumps({"tool_input": {"command": cmd}}),
                          capture_output=True, text=True, timeout=10).returncode


@pytest.mark.parametrize("cmd", ALLOWED[:2] + ALLOWED[-3:-2], ids=lambda c: c[:50])
def test_emitted_hook_allows_data(hook, cmd):
    assert _hook_rc(hook, cmd) == 0


@pytest.mark.parametrize("cmd", BLOCKED[3:6] + BLOCKED[-8:-6], ids=lambda c: c[:50])
def test_emitted_hook_still_blocks(hook, cmd):
    assert _hook_rc(hook, cmd) == 2
