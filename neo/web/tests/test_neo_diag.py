"""Read-only diagnostic grant (idea 8): tools/neo_diag.sh +
tools/sudoers/neo-diag.

The contract under test:
  - the sudoers file is syntactically valid and grants ONLY reads;
  - the script survives (and reports) a missing grant instead of aborting;
  - every privileged command the script runs matches a shape the sudoers
    file actually grants (parity, pinned with a recording sudo stub);
  - output lands in ECHO_DIAG_OUT_DIR and the unprivileged sections
    (stale stamps, temp-file count, worker scan) report real data.

Paths are relative to __file__ — the promotion gate runs this suite in a
detached worktree, and a hardcoded install path would test the
DEPLOYED tree instead of the candidate.
"""

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "tools" / "neo_diag.sh"
SUDOERS = REPO / "tools" / "sudoers" / "neo-diag"
DENIED = "(permission denied — needs the diag sudo grant)"

MUTATING_WORDS = ["restart", "start", "stop", "rm", "tee", "kill", "daemon-reload"]


def _run(env_overrides, tmp_path):
    env = dict(os.environ)
    env.pop("NEO_TURN_TOKEN", None)
    env.update(env_overrides)
    return subprocess.run(
        ["/bin/bash", str(SCRIPT)],
        capture_output=True, text=True, env=env, timeout=120,
        cwd=str(tmp_path),
    )


# -- the sudoers grant ---------------------------------------------------------

def _regex_unsupported_skip(returncode: int, output: str) -> str | None:
    """sudo-rs (ubuntu-latest since the 26.04 image) refuses the
    grant's POSIX regex Cmnd specs outright with 'regular expressions are not
    supported'. Prod runs real sudo (>= 1.9.10), where they are valid — so
    that one verdict means 'this validator cannot judge the file', not 'the
    file is broken'. Every other non-zero exit (garbage, typos, a mutating
    word sneaking in) must still fail the test."""
    if returncode != 0 and "regular expressions are not supported" in output:
        return ("this visudo (sudo-rs) cannot parse POSIX regex Cmnd specs; "
                "prod's real sudo validates this grant")
    return None


def test_sudoers_syntax_is_valid_per_visudo():
    import pytest
    visudo = shutil.which("visudo") or "/usr/sbin/visudo"
    if not Path(visudo).exists():
        pytest.skip("no visudo on this box")
    p = subprocess.run([visudo, "-cf", str(SUDOERS)], capture_output=True, text=True)
    reason = _regex_unsupported_skip(p.returncode, p.stderr + p.stdout)
    if reason:
        pytest.skip(reason)
    assert p.returncode == 0, p.stderr + p.stdout


def test_regex_refusal_skips_but_real_errors_do_not():
    rejected = ("neo-diag:13:5: syntax error: "
                "regular expressions are not supported")
    assert _regex_unsupported_skip(1, rejected) is not None
    # a genuinely broken file must never hide behind the skip
    assert _regex_unsupported_skip(1, "syntax error: garbage at end of line") is None
    # a clean parse never skips, whatever the output says
    assert _regex_unsupported_skip(0, rejected) is None


def test_sudoers_grants_no_mutations():
    text = SUDOERS.read_text()
    for word in MUTATING_WORDS:
        assert not re.search(rf"\b{re.escape(word)}\b", text), (
            f"sudoers grant mentions {word!r} — the diag grant must stay read-only"
        )


def _granted_specs():
    """(basename, args_spec) per granted command. An args_spec of ``^...$``
    is a sudoers POSIX regex (sudo >= 1.9.10); anything else is literal."""
    specs = []
    for ln in SUDOERS.read_text().splitlines():
        ln = ln.strip().rstrip("\\").strip().rstrip(",")
        if not ln.startswith("/"):
            continue
        cmd, _, args = ln.partition(" ")
        specs.append((Path(cmd).name, args.strip()))
    return specs


def test_sudoers_is_scoped_to_the_service_user_and_absolute_paths():
    lines = [
        ln.strip() for ln in SUDOERS.read_text().splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    # the one user spec is for the configured service user, NOPASSWD, and nothing like ALL=(ALL) ALL
    specs = [ln for ln in lines if "NOPASSWD" in ln]
    assert len(specs) == 1 and specs[0].startswith("@NEO_USER@ ")
    assert "ALL: ALL" not in specs[0] and not specs[0].rstrip().endswith(" ALL")
    # every granted command is an absolute /usr/bin path
    body = " ".join(lines)
    cmds = re.findall(r"(/\S+?/(?:journalctl|systemctl|tail|ss))", body)
    assert cmds and all(c.startswith("/usr/bin/") for c in cmds)
    for expected in ("journalctl ^-u neo-", "journalctl ^-u nginx",
                     "systemctl ^status neo-", "systemctl ^show neo-",
                     "/var/log/nginx/", "ss -ltnp"):
        assert expected in body, f"missing granted read: {expected}"


def test_sudoers_uses_no_argument_wildcards():
    """Plain wildcards in command ARGUMENTS are deprecated in sudo 1.9.15 and
    a hard visudo syntax error on newer sudo — the gate's CI runner refused
    the first version of this file for exactly that. Only ^regex$ argument
    shapes or literal args are allowed."""
    for cmd, args in _granted_specs():
        if not args:
            continue
        if args.startswith("^") and args.endswith("$"):
            re.compile(args)       # the regex must at least be well-formed
            continue
        assert "*" not in args and "?" not in args, (
            f"{cmd} spec {args!r} uses an argument wildcard — use a ^regex$"
        )


# -- the script ----------------------------------------------------------------

def test_script_degrades_without_the_grant_and_still_reports(tmp_path):
    ws = tmp_path / "workspaces" / "thread-web-x"
    ws.mkdir(parents=True)
    stamp = ws / ".session-streaming"
    stamp.write_text("")
    old = time.time() - 20 * 60
    os.utime(stamp, (old, old))
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    (tmpdir / "echo-aaa.db").write_text("")
    (tmpdir / "echo-bbb.db").write_text("")
    (tmpdir / "other.db").write_text("")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    p = _run({
        "ECHO_DIAG_SUDO": "/bin/false",          # the grant is "absent"
        "ECHO_DIAG_OUT_DIR": str(out_dir),
        "ECHO_DIAG_WORKSPACES": str(tmp_path / "workspaces"),
        "ECHO_DIAG_TMP_DIR": str(tmpdir),
    }, tmp_path)

    assert p.returncode == 0, p.stderr
    assert DENIED in p.stdout                      # privileged sections degraded
    assert str(stamp) in p.stdout                  # stale stamp reported
    assert "count: 2" in p.stdout                  # echo-* files only, not other.db
    files = list(out_dir.glob("diag-*.txt"))       # report written to the override dir
    assert len(files) == 1 and DENIED in files[0].read_text()


def test_real_sudo_refusal_message_degrades_too(tmp_path):
    """An uninstalled grant makes real `sudo -n` print "a password is
    required" and exit 1 — a DIFFERENT path from empty-output failure, and the
    one production actually hits. It must degrade to the denied line, never
    leak sudo's own error into the report."""
    stub = tmp_path / "sudo-like.sh"
    stub.write_text(
        "#!/bin/bash\n"
        "echo 'sudo: a password is required' >&2\n"
        "exit 1\n"
    )
    stub.chmod(0o755)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    p = _run({
        "ECHO_DIAG_SUDO": str(stub),
        "ECHO_DIAG_OUT_DIR": str(out_dir),
        "ECHO_DIAG_WORKSPACES": str(tmp_path),
        "ECHO_DIAG_TMP_DIR": str(tmp_path),
    }, tmp_path)
    assert p.returncode == 0, p.stderr
    assert DENIED in p.stdout
    assert "a password is required" not in p.stdout


def test_every_privileged_call_matches_a_granted_shape(tmp_path):
    """Parity guard: record every `sudo` invocation the script makes and
    assert each one matches a command spec in tools/sudoers/neo-diag. If the
    script drifts (an extra flag, a new command), this fails before the grant
    silently stops covering it in production."""
    log = tmp_path / "sudo-calls.log"
    stub = tmp_path / "sudo-stub.sh"
    stub.write_text(
        "#!/bin/bash\n"
        f"printf '%s\\n' \"$*\" >> {log}\n"
        "echo stub-output\n"
    )
    stub.chmod(0o755)
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    p = _run({
        "ECHO_DIAG_SUDO": str(stub),
        "ECHO_DIAG_OUT_DIR": str(out_dir),
        "ECHO_DIAG_WORKSPACES": str(tmp_path),
        "ECHO_DIAG_TMP_DIR": str(tmp_path),
    }, tmp_path)
    assert p.returncode == 0, p.stderr

    # The granted shapes come from the sudoers FILE, not a copy kept here:
    # a drifted grant or a drifted script fails this test either way.
    granted = _granted_specs()
    assert granted, "no command specs parsed out of tools/sudoers/neo-diag"

    def _is_granted(call: str) -> bool:
        name, _, args = call.partition(" ")
        for cmd, spec in granted:
            if cmd != name:
                continue
            if spec.startswith("^") and spec.endswith("$"):
                if re.match(spec, args.strip()):
                    return True
            elif spec == args.strip():
                return True
        return False

    calls = [ln for ln in log.read_text().splitlines() if ln.strip()]
    assert calls, "the script made no privileged calls — the stub never ran"
    for call in calls:
        assert _is_granted(call), (
            f"script runs {call!r}, which no sudoers spec grants"
        )
    # the always-present shapes (unit-independent) must have been exercised
    joined = "\n".join(calls)
    assert "ss -ltnp" in joined
    assert "tail -n 100 /var/log/nginx/error.log" in joined
    assert re.search(r"journalctl -u nginx -n \d+ --no-pager", joined)


def test_script_itself_contains_no_mutating_commands():
    text = SCRIPT.read_text()
    for word in ("restart", "daemon-reload", "systemctl stop", "systemctl start",
                 "kill", "pkill", "truncate"):
        assert not re.search(rf"\b{re.escape(word)}\b", text), (
            f"neo_diag.sh mentions {word!r} — it must never mutate"
        )
    # worker scan reads /proc, never the ps tool (subprocess ps returned None
    # inside the async app 9x in 40min — CLAUDE.md)
    assert "/proc/" in text
    assert not re.search(r"\bps\b", text)


def test_unwritable_out_dir_still_prints_to_stdout(tmp_path):
    p = _run({
        "ECHO_DIAG_SUDO": "/bin/false",
        "ECHO_DIAG_OUT_DIR": str(tmp_path / "does-not-exist"),
        "ECHO_DIAG_WORKSPACES": str(tmp_path),
        "ECHO_DIAG_TMP_DIR": str(tmp_path),
    }, tmp_path)
    assert p.returncode == 0
    assert "=====" in p.stdout                     # the report still rendered
    assert "stdout only" in p.stderr
