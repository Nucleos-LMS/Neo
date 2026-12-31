"""A turn does not start a second Claude from its own shell: that one would run
without the guards that ask before an email or a shared post goes out."""
from __future__ import annotations

import asyncio
import time

import pytest

from neo.core.hooks import claude_start_guard as guard

STARTS = [
    'claude -p hi',
    '/usr/local/bin/claude -p hi',
    'claude',
    "cd x && claude -p 'a b'",
    'CLAUDE_CODE_SAFE_MODE=1 claude -p x',
    'env -u FOO CLAUDE_CODE_SIMPLE=1 /opt/claude --bare -p x',
    'nohup nice -n 19 ionice -c3 claude -p x > log 2>&1',
    'timeout 5m claude -p x',
    'timeout -k 5 60 claude -p x',
    'echo hi | claude -p',
    'cat a | xargs -I {} claude -p {}',
    "bash -lc 'claude -p x'",
    'x=$(claude -p x)',
    'echo "r: $(claude -p x)"',
    'for i in 1 2; do claude -p $i; done',
    'if true; then claude -p x; fi',
    'exec claude -p x',
    'echo `claude -p x`',
    "# don't\nclaude -p x",
    'export A=1\nclaude -p x',
    'npx -y @anthropic-ai/claude-code -p x',
    '/home/u/.local/share/claude/versions/2.1.3 -p x',
    '(claude -p x)',
    'echo a >out; claude -p',
    'cat <<EOF | claude -p\nhello\nEOF',
    'cat <<EOF\nhello\nEOF\nclaude -p x',
    'claude \\\n -p x',
    "eval 'claude -p x'",
    'command claude -p x',
    '2>/dev/null claude -p x',
    'cat <(claude -p x)',
    'case $x in a) claude -p x ;; esac',
    'case $x in a) echo ;; esac; claude -p x',
    'a=($(claude -p x))',
    'a=(b c); claude -p x',
    'f() { claude -p x; }; f',
    "bash -c 'x=$(claude -p x)'",
    "echo hi # it's\nclaude -p x",
    'cat <<E-F\nx\nE-F\nclaude -p x',
    'cat <<A <<B\n1\nA\n2\nB\nclaude -p x',
    'echo $((1 << n)); claude -p x',
    'cat <<<x; claude -p x',
    'time claude -p x',
    'r=("$(claude -p x)")',
    'local r=(-p "$(claude -p x)")',
    'case "$(claude -p x)" in a) y;; esac',
    '[[ $(claude -p x) == y ]]',
    '[[ $x == $(claude -p x) ]] || echo',
    'x=$(date) claude -p x',
    'function f { claude -p x; }; f',
    'echo $(date); claude -p x',
    'cat a >&2 | claude -p x',
    '[[ -f x ]] && claude -p x',
    '/usr/bin/time -f %e claude -p x',
    'flock -w 5 /tmp/l claude -p x',
    'npx --yes claude@latest -p x',
    'bash -o pipefail -c "claude -p x"',
    'sudo --user bob claude -p x',
    'if ! (claude -p x); then :; fi',
    'echo "$(date) $(true)"; claude -p x',
    'echo "$(date): $(claude -p hi)"',
    'echo "`claude -p hi`"',
    "find . -name '*.md' -exec claude -p {} \\;",
    'find . \\( -name a \\) -exec echo {} \\; -exec claude -p {} +',
    'flock /tmp/l -c "claude -p hi"',
    'case $x in (a) claude -p x;; esac',
    'case "$(claude -p x)" in (a) y;; esac',
    'echo "$(claude -p "x")"',
    'echo "$(claude -p "say hi")"',
    'out="$(claude -p "$(cat p.txt)")"',
    'x="$(claude -p "a (b) c" 2>&1)"',
    'echo "$(cat f | claude -p "a; b")"',
    "echo \"$(claude -p 'fix it :)')\"",
    'echo "Result: $(claude -p "What\'s 2+2?")"',
    'grep ";" a; claude -p x',
    'parallel -j 4 claude -p {} ::: a b',
    'unbuffer claude -p x',
    'watch -n 60 claude -p x',
    'screen -dmS job claude -p x',
    'screen -LdmS job claude -p x',
    'screen -s /bin/bash -dmS job claude -p x',
    'screen -dRR job claude -p x',
    'screen -S job -dRR claude -p x',
    'screen -dRR -S job claude -p x',
    'claude --model opus -p x',
    "watch 'claude -p hi'",
    "parallel 'claude -p {}' ::: a",
]
FINE = [
    'claude --version',
    'claude mcp list',
    'ls /usr/bin/claude',
    'which claude',
    'command -v claude',
    'cat claude',
    "grep -rn 'claude -p' .",
    'neo detach launch x -- claude -p hi',
    'python3 tools/detach.py launch x -- /usr/bin/claude -p hi',
    "git commit -m 'use `claude -p` now; claude -p'",
    'echo claude -p',
    "cat > s.sh <<'EOF'\nclaude -p x\nEOF\nchmod +x s.sh",
    'cd claude && ls',
    'pgrep -af claude',
    'echo hi > claude',
    'ls ~/.claude',
    'pytest -k claude',
    "python3 - <<'PY'\nx='it'\nclaude = 1\nPY",
    'sed -n 1p x # claude -p',
    'man claude',
    'head -5 x; echo done | tee claude',
    'which -a claude 2>/dev/null',
    'git log --grep=claude',
    'test -x /usr/bin/claude && echo y',
    'env | grep claude',
    "echo 'not closed",
    'case $x in claude) echo;; codex) echo;; esac',
    'case $x in\n a) echo;;\n claude|codex) echo;;\nesac',
    'tools=(claude codex)',
    'tools=(\n claude\n codex\n)',
    'claude() { echo; }',
    "cat <<'END-OF'\nclaude -p x\nEND-OF",
    "echo '$(claude -p x)'",
    'claude -p --help',
    'claude completion bash',
    'claude --debug mcp list',
    'git commit -m "chore: $(date +%F) update; claude docs (v2)"',
    'echo "$(date): done; claude finished (ok)"',
    '[[ $x =~ (claude|codex) ]] && echo',
    'ls !(claude)',
    'echo $(date) claude done',
    'for t in $(ls) claude; do which $t; done',
    'diff <(ls) claude',
    'echo `date` claude started',
    'echo $((1+2)) claude',
    '[[ $a && $x == (claude|b) ]]',
    '[[ $a && $x =~ ^(claude|b)$ ]]',
    'echo "a \\$(claude -p x)"',
    'case $a in (claude) echo y;; esac',
    'case $a in (a|claude) echo y;; (claude) z;; esac',
    'grep ";" claude',
    'grep -c "(" claude',
    "echo '|' claude",
    'echo a \\; claude',
    'echo "a \\`claude -p x\\`"',
    "gh pr create --body \"$(printf '%s' 'use `claude -p` here')\"",
    "echo \"$(grep '`claude`' README.md)\"",
    'find . -name claude -exec ls {} \\;',
    'flock /tmp/l -c "echo claude"',
    'claude logs abc',
    'screen -r claude',
    'screen -dRR claude',
    'screen -Ur claude',
    'screen -d claude',
    'screen -d -r claude',
    'claude --mcp-config x.json mcp list',
    'claude --settings x.json mcp list',
    'watch -n 5 ls claude',
]


def bash(command, **env):
    return guard.evaluate("Bash", {"command": command}, env=env)


@pytest.mark.parametrize("command", STARTS)
def test_a_direct_start_is_refused_and_names_the_way_with_guards(command):
    assert "neo detach launch" in (bash(command) or "")


@pytest.mark.parametrize("command", FINE)
def test_everything_else_runs(command):
    assert bash(command) is None


@pytest.mark.parametrize("command", [
    "x = 1 << n\n" * 8000, "\n" * 60_000, "cat <<a\nx\n" * 8000, "echo '" + "a\\'" * 30_000,
    "a=(" * 20_000, "$(" * 20_000])
def test_a_long_command_is_judged_quickly(command):
    began = time.process_time()
    bash(command + "\nclaude")
    assert time.process_time() - began < 1.5


def test_other_tools_the_off_switch_and_odd_calls():
    assert guard.evaluate("Read", {"command": "claude -p x"}, env={}) is None
    assert bash("claude -p x", NEO_CLAUDE_START_GUARD="0") is None
    for call in (None, [], {}, {"command": None}, {"command": 5}):
        assert guard.evaluate("Bash", call, env={}) is None


def test_every_turn_has_it(tmp_path, monkeypatch):
    monkeypatch.delenv(guard.ENV_FLAG, raising=False)
    from neo.core import engine
    call = {"tool_name": "Bash", "tool_input": {"command": "/opt/x/claude --bare -p hi"}}
    for persistent in (False, True):
        opts = engine.build_claude_options(workspace=tmp_path, system_job="triage", persistent=persistent)
        said = [asyncio.run(h(call, "t", None)) for m in opts.hooks["PreToolUse"] if m.matcher == "Bash"
                for h in m.hooks]
        why = [s["hookSpecificOutput"]["permissionDecisionReason"] for s in said if s]
        assert guard.REASON in why
