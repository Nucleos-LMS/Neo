"""Coding ENGINES — Claude Code / Codex as swappable subcontractors (G2 step 5).

Neo has two plug-in axes:

  * MODELS — which brain runs Neo's own loop (Claude, GPT, Gemini via API);
  * ENGINES — coding agents Neo DELEGATES repo work to. This module.

The direction matters. An engine never wraps Neo: the guards, cards, identity
and approvals live at Neo's choke points, and an outer foreign harness would
route around every one of them. So an engine is a subcontractor with NO
reach:

  1. It works on a PRIVATE CLONE of the repo (``git clone --no-hardlinks``)
     inside a run directory — never the caller's checkout, never the
     deployed tree. Uncommitted changes in the source are NOT carried over.
  2. It runs in the same systemd sandbox Neo apps run in
     (``app_runner.HARDENING``: root's home and /home hidden, ProtectSystem=strict,
     no capabilities), as the dedicated sandbox user, with egress only to its
     OWN model API through the allowlisting proxy (``app_egress_proxy``).
     Its environment is built from nothing: the engine's API key and the
     proxy, no Neo env, no Neo credentials.
  3. The ONLY thing that comes back is a PATCH plus the engine's summary.
     Neo reads it and applies it with its own guarded tools (a selfmod
     worktree for Neo's code), so every write still passes Neo's guard, the
     test gate and the human's Approve & ship tap. The engine cannot commit,
     push, post, or send — it has nothing to do it with.

Gated by ``ECHO_CODE_ENGINES=1`` and offered to OPEN (super-admin) turns
only; see ``agent_loop``. Engines are CERTIFIED, not trusted by name — the
same rule as models (step 4): an engine is eligible once it passes the engine
eval, and :func:`status` reports honestly why one isn't available.
"""
from __future__ import annotations

import json
import logging
import os
from neo.core.config import setting
import pwd
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from neo.core import spawn_options as _so

log = logging.getLogger("neo.core.engines")

from neo.core import paths as _paths  # noqa: E402

# Same home as app runs (neo.domain.app_runner.RUNS_ROOT): the state dir.
RUNS_ROOT = Path(setting("ENGINE_RUNS", "") or _paths.runtime_dir("engine-runs"))
DEFAULT_TIMEOUT_S = int(setting("ENGINE_TIMEOUT", "900"))
PATCH_CAP = 400_000          # bytes of patch written to the workspace
SUMMARY_CAP = 6_000          # chars of engine summary returned to the model
DIFFSTAT_CAP = 4_000


def _env_enabled() -> bool:
    return setting("CODE_ENGINES", "").strip().lower() in ("1", "true", "yes")


def enabled() -> bool:
    """The org setting ``code_engines_enabled`` when a super admin has set it
    (True/False, data layer, no restart); otherwise the ECHO_CODE_ENGINES env
    var. A settings read that fails falls back to env -- never wider."""
    try:
        from neo.core import org_config
        v = org_config.get("code_engines_enabled")
    except Exception:  # noqa: BLE001
        v = None
    if v is None:
        return _env_enabled()
    return bool(v)


def _bundled_claude() -> Optional[str]:
    """The Claude Code binary the SDK ships — the one Neo itself runs on."""
    try:
        import claude_agent_sdk
        p = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
        return str(p) if p.exists() else None
    except Exception:  # noqa: BLE001
        return None


@dataclass(frozen=True)
class Engine:
    name: str
    label: str
    provider: str                 # providers.py key slug for the API key
    api_domains: tuple[str, ...]  # the ONLY egress this engine gets
    key_envs: tuple[str, ...]     # env names the binary reads its key from
    find_binary: Callable[[], Optional[str]]
    extra_env: tuple[tuple[str, str], ...] = ()

    def argv(self, binary: str, instruction: str, *, src: str, out_dir: str,
             max_turns: int) -> list[str]:
        if self.name == "claude_code":
            # The sandbox IS the permission boundary, so the engine's own
            # prompts are bypassed (they would block a headless run forever).
            # bypassPermissions refuses root — the sandbox user is never root.
            return [binary, "-p", instruction, "--output-format", "json",
                    "--permission-mode", "bypassPermissions",
                    "--max-turns", str(int(max_turns))]
        if self.name == "codex":
            return [binary, "exec", "--json", "--skip-git-repo-check",
                    # Codex's own landlock sandbox cannot nest inside ours.
                    "--dangerously-bypass-approvals-and-sandbox",
                    "-C", src, "--output-last-message", f"{out_dir}/last_message.txt",
                    instruction]
        raise ValueError(f"unknown engine {self.name!r}")


ENGINES: dict[str, Engine] = {
    "claude_code": Engine(
        name="claude_code", label="Claude Code", provider="anthropic",
        api_domains=("anthropic.com",), key_envs=(_so.KEY_ENV,),
        find_binary=_bundled_claude,
        extra_env=(("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1"),
                   ("DISABLE_AUTOUPDATER", "1")),
    ),
    "codex": Engine(
        name="codex", label="Codex", provider="openai",
        api_domains=("openai.com", "chatgpt.com"),
        key_envs=("OPENAI_API_KEY", "CODEX_API_KEY"),
        find_binary=lambda: shutil.which("codex"),
    ),
}


def _api_key(engine: Engine, user: Optional[str]) -> str:
    """A NON-Claude engine's key (codex). Claude never comes through here."""
    try:
        from neo.core import providers
        return (providers._api_key(engine.provider, user) or "").strip()
    except Exception:  # noqa: BLE001 — absence is reported, never raised
        return ""


def _agreed(engine: Engine, user: Optional[str], store: Any = None) -> bool:
    """Has this person agreed to the engine's AI company? Doubt is a no."""
    try:
        from neo.core import ai_consent
        return ai_consent.allows_requester(user, engine.provider, db=store)
    except Exception:  # noqa: BLE001
        return False


def _store():
    try:
        from neo.core import storage  # noqa: WPS433 — lazy: no DB at import
        return storage.open_default_store()
    except Exception:  # noqa: BLE001
        return None


class _Auth(tuple):
    """``(credential lines, meter)`` that also remembers the router
    attempt's id and payer, so the run settles under the SAME id the
    decision was issued with (idempotent ledger rows). Equal to the plain
    tuple."""
    attempt_id: str = ""
    payer: str = ""


def _authed(lines: dict, meter: str, d: Any = None) -> "_Auth":
    out = _Auth((lines, meter))
    if d is not None:
        out.attempt_id, out.payer = d.attempt_id, d.payer
    return out


def _no_key_reason(engine: Engine, user: Optional[str]) -> str:
    """Why there is no key: none connected, or no permission to use it."""
    from neo.core import ai_consent
    connected = (ai_consent.claude_connected(user, _store()) if engine.provider == "anthropic"
                 else bool(_api_key(engine, user)))
    if user and connected and not _agreed(engine, user, _store()):
        return ai_consent.message(engine.provider)
    return f"no {engine.provider} API key configured"


def _engine_auth(engine: Engine, user: Optional[str],
                 store: Any = None) -> tuple[dict[str, str], str]:
    """``(credential lines for the engine's env file, meter)``.

    Claude Code asks THE router (spawn_options.auth_env): the
    requester's seat first, the org key second — the same decision a turn
    gets, so seat_only / api_key_only hold here too. Only non-empty
    credential lines are kept: the sandbox env starts empty, so an absent
    variable is already withheld."""
    if engine.provider == "anthropic":
        try:
            d = _so.auth_env({}, user, store)
        except Exception:  # noqa: BLE001 — the router could not be asked
            return {}, _so.REFUSED_METER
        if not d.authorized:   # refused: no credential lines -> no launch
            return {}, d.meter
        env = d.env
        return _authed({k: env[k] for k in (_so.KEY_ENV, _so.TOKEN_ENV)
                        if (env.get(k) or "").strip()}, d.meter, d)
    key = _api_key(engine, user)
    if key and not _agreed(engine, user, store):
        return {}, _so.REFUSE_NO_PERMISSION
    return ({k: key for k in engine.key_envs} if key else {}), "api"


def _engine_env(engine: Engine, user: Optional[str], store: Any = None) -> dict[str, str]:
    """The credential lines for the engine's env file — nothing else goes in."""
    return _engine_auth(engine, user, store)[0]


def status(user: Optional[str] = None) -> dict[str, dict]:
    """Per engine: available, and the SPECIFIC reason when it is not."""
    out: dict[str, dict] = {}
    for name, eng in ENGINES.items():
        binary = eng.find_binary()
        # Asked FOR this user: the router refuses an unknown principal, so an
        # engine with no requester is honestly "not available".
        has_key = bool(_engine_env(eng, user,
                                   _store() if eng.provider == "anthropic" else None))
        reason = None
        if not binary:
            reason = f"{eng.label} binary not installed on this host"
        elif not has_key:
            reason = _no_key_reason(eng, user)
        out[name] = {"label": eng.label, "available": reason is None,
                     "binary": bool(binary), "key": has_key, "reason": reason}
    return out


@dataclass
class EngineResult:
    ok: bool
    engine: str
    status: str                       # ok | no_changes | engine_error | timeout | refused | infra
    summary: str = ""
    patch_path: Optional[str] = None
    diffstat: str = ""
    files_changed: list = field(default_factory=list)
    error: Optional[str] = None
    denied_hosts: list = field(default_factory=list)
    cost_usd: Optional[float] = None
    seconds: float = 0.0

    def for_model(self) -> str:
        """What the delegating model reads. Honest about every outcome."""
        head = f"engine={self.engine} status={self.status} ({self.seconds:.0f}s"
        head += f", ${self.cost_usd:.2f})" if self.cost_usd is not None else ")"
        parts = [head]
        if self.error:
            parts.append(f"error: {self.error}")
        if self.denied_hosts:
            parts.append(f"egress denied: {', '.join(self.denied_hosts[:5])}")
        if self.summary:
            parts.append("engine summary (the engine's own claim — verify against the patch):\n"
                         + self.summary[:SUMMARY_CAP])
        if self.patch_path:
            parts.append(f"patch: {self.patch_path}\n{self.diffstat[:DIFFSTAT_CAP]}")
            parts.append("Nothing has been applied. Review the patch, then apply it "
                         "yourself (git apply) in the checkout you are working in; "
                         "the engine's changes exist ONLY in this file.")
        elif self.status == "no_changes":
            parts.append("The engine made no file changes.")
        return "\n".join(parts)


def _git(args: list[str], cwd: Optional[Path] = None, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "safe.directory=*", *args], cwd=cwd,
                          capture_output=True, text=True, timeout=timeout)


# upload-pack for the clone, with the ownership override it would otherwise
# lose (see prepare_checkout).
UPLOAD_PACK = "git -c 'safe.directory=*' upload-pack"


def prepare_checkout(repo: Path, run_dir: Path, base_ref: str = "HEAD") -> tuple[Path, str]:
    """Private clone of ``repo`` at ``base_ref``; returns (src, base_sha)."""
    r = _git(["rev-parse", "--verify", f"{base_ref}^{{commit}}"], cwd=repo)
    if r.returncode != 0:
        raise ValueError(f"cannot resolve {base_ref!r} in {repo}: {r.stderr.strip()[:300]}")
    sha = r.stdout.strip()
    src = run_dir / "src"
    # --no-local: the route runs as root while the repo belongs to the turn's
    # user. Distro git (Ubuntu CVE-2024-32020 backport) refuses a LOCAL-path
    # clone of a foreign-owned repo even with -c safe.directory, which every
    # other command honours. The ordinary transport goes through upload-pack,
    # which does honour it, and never hardlinks into the source either.
    # BUT git strips -c overrides (GIT_CONFIG_PARAMETERS is in local_repo_env)
    # before it spawns upload-pack on the source side, so upload-pack itself
    # still refused "dubious ownership" (second live smoke). Hand
    # the override to upload-pack on its own command line. The string runs
    # through a shell, hence the quoted '*' (unquoted it would glob).
    r = _git(["clone", "--quiet", "--no-local", "--no-checkout",
              "--upload-pack", UPLOAD_PACK, str(repo), str(src)], timeout=600)
    if r.returncode != 0:
        raise ValueError(f"clone failed: {r.stderr.strip()[:300]}")
    r = _git(["checkout", "--quiet", "--detach", sha], cwd=src, timeout=300)
    if r.returncode != 0:
        raise ValueError(f"checkout failed: {r.stderr.strip()[:300]}")
    # The engine must not learn where the clone came from, nor push to it.
    _git(["remote", "remove", "origin"], cwd=src)
    return src, sha


def collect_patch(src: Path, base_sha: str) -> tuple[str, str, list[str]]:
    """(patch, diffstat, files) of everything the engine changed, committed
    or not, relative to ``base_sha``."""
    _git(["add", "-A"], cwd=src)
    patch = _git(["diff", "--cached", "--binary", base_sha], cwd=src, timeout=300).stdout
    stat = _git(["diff", "--cached", "--stat", base_sha], cwd=src).stdout
    files = [f for f in _git(["diff", "--cached", "--name-only", base_sha],
                             cwd=src).stdout.splitlines() if f]
    return patch, stat, files


def unit_argv(*, engine: Engine, binary: str, instruction: str, run_dir: Path,
              unit: str, proxy_url: str, env_file: Path, user: str,
              timeout_s: int, max_turns: int) -> list[str]:
    """The systemd-run command line. Pure, so tests pin every property."""
    from neo.domain import app_runner
    src = run_dir / "src"
    home = run_dir / "home"
    bin_dir = str(Path(binary).resolve().parent)
    props = app_runner.sandbox_net_props(proxy_url) + app_runner.secret_hiding_props() + [
        f"RuntimeMaxSec={int(timeout_s)}",
        "TemporaryFileSystem=/root",  # install-path-ok: sandbox hides root's home (a system dir)
        "TemporaryFileSystem=/home",
        f"BindReadOnlyPaths={bin_dir}",
        f"BindPaths={run_dir}",
        f"WorkingDirectory={src}",
        f"EnvironmentFile={env_file}",
        f"Environment=HOME={home}",
        f"Environment=PATH={bin_dir}:/usr/local/bin:/usr/bin:/bin",
        f"Environment=HTTP_PROXY={proxy_url}", f"Environment=HTTPS_PROXY={proxy_url}",
        f"Environment=http_proxy={proxy_url}", f"Environment=https_proxy={proxy_url}",
        "Environment=NO_PROXY=127.0.0.1,localhost",
    ] + [f"Environment={k}={v}" for k, v in engine.extra_env]
    argv = ["systemd-run", "--unit", unit, "--description", f"Neo engine run {unit}",
            "--wait", "--collect", "--quiet", "--pipe", f"--uid={user}", f"--gid={user}"]
    for p in props:
        argv += ["-p", p]
    return argv + engine.argv(binary, instruction, src=str(src), out_dir=str(run_dir),
                              max_turns=max_turns)


def _parse_output(engine: Engine, stdout: str, run_dir: Path) -> tuple[str, Optional[float], bool]:
    """(summary, cost, engine_says_error) from the engine's own output."""
    if engine.name == "claude_code":
        try:
            j = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else {}
        except ValueError:
            return stdout[-SUMMARY_CAP:], None, True
        cost = j.get("total_cost_usd")
        return (str(j.get("result") or ""), float(cost) if cost is not None else None,
                bool(j.get("is_error")))
    last = run_dir / "last_message.txt"
    msg = last.read_text(errors="replace") if last.exists() else ""
    return (msg or stdout[-SUMMARY_CAP:]), None, not msg


def _chown_tree(path: Path, user: str) -> None:
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        return
    for root, dirs, files in os.walk(path):
        for n in [root, *(os.path.join(root, d) for d in dirs),
                  *(os.path.join(root, f) for f in files)]:
            try:
                os.lchown(n, pw.pw_uid, pw.pw_gid)
            except OSError:
                pass


NEEDS_ROOT_ERROR = (
    "code engines cannot run on this server: their sandbox can only be started by "
    "root, and Neo here does not run as root")


def delegate(engine_name: str, instruction: str, *, repo: Path, workspace: Path,
             user: Optional[str] = None, base_ref: str = "HEAD",
             timeout_s: int = DEFAULT_TIMEOUT_S, max_turns: int = 40,
             launcher: Optional[Callable[[list[str]], Any]] = None) -> EngineResult:
    """Run one engine on a private clone; leave the patch in ``workspace``.
    ``launcher`` is injectable for tests (default: subprocess.run)."""
    t0 = time.monotonic()
    eng = ENGINES.get(engine_name)
    if eng is None:
        return EngineResult(False, engine_name, "refused",
                            error=f"unknown engine; choose one of {sorted(ENGINES)}")
    if not instruction.strip():
        return EngineResult(False, engine_name, "refused", error="empty instruction")
    binary = eng.find_binary()
    store = _store() if eng.provider == "anthropic" else None
    _auth = _engine_auth(eng, user, store)
    creds, meter = _auth
    if not binary or not creds:
        return EngineResult(False, engine_name, "refused", error=status(user)[engine_name]["reason"])
    repo = Path(repo).resolve()
    if not (repo / ".git").exists():
        return EngineResult(False, engine_name, "refused", error=f"{repo} is not a git checkout")

    from neo.domain import app_egress_proxy as pxy
    from neo.domain import app_runner
    run_user, _dedicated = app_runner.run_user()
    if not _dedicated:  # never as the service user
        return EngineResult(False, engine_name, "refused",
                            error=app_runner.NO_RUN_USER_ERROR.format(user=app_runner.RUN_USER))
    if launcher is None and os.geteuid() != 0:
        # The stored-app launcher does not serve engines: an engine needs a
        # free-text instruction and an API-key file, which are not fixed inputs.
        return EngineResult(False, engine_name, "refused", error=NEEDS_ROOT_ERROR)
    rid = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    unit = f"neo-engine-{rid}"
    run_dir = RUNS_ROOT / rid
    run_dir.mkdir(parents=True, mode=0o700)
    (run_dir / "home").mkdir()
    try:
        src, base_sha = prepare_checkout(repo, run_dir, base_ref)
    except (ValueError, subprocess.TimeoutExpired) as e:
        shutil.rmtree(run_dir, ignore_errors=True)
        return EngineResult(False, engine_name, "refused", error=str(e))
    env_file = run_dir / "engine.env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in creds.items()))
    os.chmod(env_file, 0o600)
    _chown_tree(run_dir, run_user)

    stdout, stderr, rc, denied = "", "", 1, []
    try:
        from neo.domain import app_runner as _ar
        with pxy.EgressProxy(set(eng.api_domains), host=_ar.sandbox_addr()) as proxy:
            argv = unit_argv(engine=eng, binary=binary, instruction=instruction,
                             run_dir=run_dir, unit=unit, proxy_url=proxy.url,
                             env_file=env_file, user=run_user, timeout_s=timeout_s,
                             max_turns=max_turns)
            launch = launcher or (lambda a: subprocess.run(a, capture_output=True, text=True,
                                                           timeout=timeout_s + 60))
            try:
                r = launch(argv)
                rc = getattr(r, "returncode", 1)
                stdout = getattr(r, "stdout", "") or ""
                stderr = (getattr(r, "stderr", "") or "")[-2000:]
            except subprocess.TimeoutExpired:
                rc, stderr = 124, "timed out"
            denied = sorted(set(proxy.denied))
    finally:
        try:
            env_file.unlink()  # the key never outlives the run
        except OSError:
            pass

    summary, cost, eng_err = _parse_output(eng, stdout, run_dir)
    if eng.provider == "anthropic":
        # THE ledger + meter, like every turn; a rate-limited seat is parked
        # so the next delegate's auth_env takes the org key.
        _so.settle_cli_run(store, requester=user, meter=meter,
                           output=stdout + "\n" + stderr,
                           failed=bool(rc != 0 or eng_err), source="engine",
                           attempt_id=getattr(_auth, "attempt_id", "") or None,
                           payer=getattr(_auth, "payer", "") or None)
    patch, stat, files = collect_patch(src, base_sha)
    secs = time.monotonic() - t0
    patch_path = None
    if patch:
        out = Path(workspace) / f"engine-{engine_name}-{rid}.patch"
        if len(patch.encode()) > PATCH_CAP:
            out.write_text(patch.encode()[:PATCH_CAP].decode(errors="ignore"))
            stat += f"\n(patch truncated at {PATCH_CAP} bytes — full clone kept at {src})"
        else:
            out.write_text(patch)
        patch_path = str(out)
    if rc == 124 or "timeout" in stderr.lower():
        st, err = "timeout", f"the engine exceeded {timeout_s}s"
    elif rc != 0 or eng_err:
        st, err = "engine_error", (f"rc={rc} " + (stderr or summary)[-1500:]).strip()
    else:
        st, err = ("ok" if patch else "no_changes"), None
    if not (patch and len(patch.encode()) > PATCH_CAP):
        shutil.rmtree(run_dir, ignore_errors=True)
    log.info("engine run %s %s: %s files=%d", unit, engine_name, st, len(files))
    return EngineResult(st in ("ok", "no_changes"), engine_name, st, summary=summary,
                        patch_path=patch_path, diffstat=stat, files_changed=files,
                        error=err, denied_hosts=denied, cost_usd=cost, seconds=secs)


DELEGATE_TOOL_SCHEMA: dict = {
    "type": "function",
    "function": {
        "name": "delegate_code",
        "description": (
            "Hand a self-contained coding job to a coding engine (Claude Code "
            "or Codex). The engine works on a PRIVATE CLONE of the repo at "
            "base_ref, in a sandbox with no network except its model API and no "
            "access to anything else. It returns a PATCH FILE in your workspace "
            "plus its own summary — nothing is applied, committed or pushed. "
            "Review the patch, then apply it yourself in your working checkout "
            "and run the tests. Uncommitted changes in the source repo are NOT "
            "visible to the engine. Use for multi-file code changes, not for "
            "reading or one-line edits."),
        "parameters": {
            "type": "object",
            "properties": {
                "engine": {"type": "string", "enum": sorted(ENGINES),
                           "description": "which engine"},
                "repo": {"type": "string",
                         "description": "absolute path of a git checkout to clone"},
                "instruction": {"type": "string",
                                "description": "the complete job: goal, files, constraints, "
                                               "how to test. The engine sees nothing else."},
                "base_ref": {"type": "string", "description": "commit/branch to start from "
                                                              "(default HEAD)"},
            },
            "required": ["engine", "repo", "instruction"],
        },
    },
}
