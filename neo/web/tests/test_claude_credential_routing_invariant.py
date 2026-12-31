"""ONE Claude router: neo/core/spawn_options.auth_env is the only thing that
decides who pays for a Claude call.

The whole system uses a single router. Seat first; the org key only for a PARKED seat,
an explicitly absent one, or a NAMED system job; unknown principal / failed
verification / store outage refuse; spend on the one ledger.

This file guards the BOUNDARIES, not the spellings (round 2, reviewer §3):

* a static scan of every tracked + untracked .py .sh .js .ts (and
  extensionless scripts under tools/ and bin/) outside spawn_options for the
  places a Claude call can get a credential or launch:
    - a raw `claude` spawn (subprocess / asyncio / os.exec*, or a shell line);
    - a ClaudeSDKClient / claude_agent_sdk.query launch;
    - the anthropic SDK (import, client construction) or new_anthropic_client;
    - HTTP to api.anthropic.com;
    - naming / setting a credential variable, the org card or the login file;
    - reaching for a router internal (with_org_key, org_api_key, KEY_ENV ...).
  A file that does not parse FAILS the test (it would otherwise be unscanned).
* an allowlist keyed by (file, FUNCTION, kind) with an exact count, a reason
  class, and — for routed sinks — a PROOF: a needle that must still be in the
  named function (e.g. run_claude still calls _auth_env and refuses an
  unauthorised decision). Replacing the operation breaks the proof.
* behavioural cases for the router order and detached workers.

Required on every commit: CI (.github/workflows/test.yml runs
`python -m pytest neo/web/tests/`) and the promote gate (SUITES in
tools/neo_promote.py) both run this directory — pinned below.

Paths are relative to __file__: the promotion gate runs this in a detached
worktree and must measure the candidate, not the deployed tree.
"""
from __future__ import annotations

import ast
import importlib.util
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
ROUTER = "neo/core/spawn_options.py"

CRED_NAMES = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")
CRED_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_")
CRED_FILES = ("anthropic_api_key.json", ".credentials.json")
CLIENTS = {"Anthropic", "AsyncAnthropic", "AnthropicBedrock", "AsyncAnthropicBedrock",
           "AnthropicVertex", "AsyncAnthropicVertex"}
SDK_SINKS = {"ClaudeSDKClient", "query"}
# Router internals no caller may reach for: each one is a way to pick a
# payer (or name the variable that carries it) without asking auth_env.
SELECTORS = {"with_org_key", "direct_api_key", "org_api_key", "org_card_api_key",
             "seat_token_for", "_connected_seat", "_seat_state", "KEY_ENV", "TOKEN_ENV",
             "new_anthropic_client", "_issue", "_ROUTER"}
# A direct Messages call: <client>.messages.create / .stream, where the
# client came from the routed seam (intelligence._cached / anthropic SDK).
MESSAGE_CALLS = {"create", "stream"}
_CLIENT_ORIGIN = re.compile(r"\b(intelligence|_cached|anthropic|Anthropic|new_anthropic_client)\b|\bclient\s*\(")
ENDPOINT = "api.anthropic.com"
SPAWNERS = {"Popen", "run", "call", "check_call", "check_output", "create_subprocess_exec",
            "create_subprocess_shell", "execv", "execve", "execvp", "execvpe", "execl",
            "execlp", "spawnv", "system", "popen"}
SPAWN_MODULES = {"subprocess", "asyncio", "os", "sp"}
_CLAUDE_TOKEN = re.compile(r"(?i)(^|[^a-z0-9])claude(_bin|_cli|_path|_exe)?([^a-z0-9_.-]|$)|bundled_cli|_bundled/claude")
EXTS = (".py", ".sh", ".bash", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")
EXTLESS_DIRS = ("tools/", "bin/")

SKIP = re.compile(
    r"^(docs/history/)"
    r"|(^|/)\.venv[^/]*/|(^|/)node_modules/|(^|/)tests?/|(^|/)__tests__/|(^|/)conftest\.py$"
    r"|(^|/)dist/|(^|/)build/|\.min\.js$|\.d\.ts$|(^|/)[^/]*\.(test|spec)\.[jt]sx?$")


def kind_of(root: Path, rel: str) -> str | None:
    if rel.endswith(".py"):
        return "py"
    if rel.endswith((".sh", ".bash")):
        return "sh"
    if rel.endswith(EXTS):
        return "js"
    base = rel.rsplit("/", 1)[-1]
    if "." in base or not rel.startswith(EXTLESS_DIRS):
        return None
    try:
        first = (root / rel).open("rb").readline(200).decode("utf-8", "replace")
    except OSError:
        return "unreadable"
    if not first.startswith("#!"):
        return "sh"      # no shebang: scan it as shell text (strictest regexes)
    if "python" in first:
        return "py"
    if "node" in first or "deno" in first or "bun" in first:
        return "js"
    return "sh"


def sources(root: Path) -> list[tuple[str, str]]:
    try:
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-co", "--exclude-standard"],
                             capture_output=True, text=True, timeout=60, check=True).stdout.split("\n")
        files = [f for f in out if f]
    except Exception:
        files = [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]
    res = []
    for f in sorted(set(files)):
        if f == ROUTER or SKIP.search(f) or not (root / f).is_file():
            continue
        k = kind_of(root, f)
        if k:
            res.append((f, k))
    return res


_SCOPES = (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _assignment_index(tree: ast.AST) -> dict[tuple[int, str], list[ast.AST]]:
    """(id(enclosing scope), name) -> value nodes assigned/appended to it, in
    ONE pass over the file, so ``cmd = [claude_bin, ...]; Popen(cmd)``
    resolves to what cmd holds."""
    idx: dict[tuple[int, str], list[ast.AST]] = {}

    def walk(node, scope):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, ast.Assign):
                for t in ch.targets:
                    for el in (t.elts if isinstance(t, (ast.Tuple, ast.List)) else [t]):
                        if isinstance(el, ast.Name):
                            idx.setdefault((id(scope), el.id), []).append(ch.value)
            elif (isinstance(ch, (ast.AnnAssign, ast.AugAssign)) and ch.value is not None
                  and isinstance(ch.target, ast.Name)):
                idx.setdefault((id(scope), ch.target.id), []).append(ch.value)
            elif (isinstance(ch, ast.Call) and isinstance(ch.func, ast.Attribute)
                  and ch.func.attr in ("append", "extend", "insert")
                  and isinstance(ch.func.value, ast.Name)):
                idx.setdefault((id(scope), ch.func.value.id), []).extend(ch.args)
            walk(ch, ch if isinstance(ch, _SCOPES) else scope)
    walk(tree, tree)
    return idx


class _V(ast.NodeVisitor):
    def __init__(self, src):
        self.src, self.stack, self.hits = src, [], []
        self.docs = set()
        self.scopes: list[ast.AST] = []
        self.mentions_claude = bool(_CLAUDE_TOKEN.search(src))
        self.index = None

    def where(self):
        return ".".join(self.stack) or "<module>"

    def add(self, kind, node, what):
        self.hits.append((kind, self.where(), node.lineno, what))

    def _scope(self, node):
        for st in node.body[:1]:
            if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant):
                self.docs.add(id(st.value))
        self.stack.append(node.name)
        self.scopes.append(node)
        self.generic_visit(node)
        self.scopes.pop()
        self.stack.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scope

    def visit_Module(self, node):
        self.wrappers = _spawn_wrappers(node)
        self.imports_intelligence = bool(re.search(r"\bintelligence\b", self.src))
        self.scopes.append(node)
        for st in node.body[:1]:
            if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant):
                self.docs.add(id(st.value))
        self.generic_visit(node)

    def visit_Constant(self, n):
        if isinstance(n.value, str) and id(n) not in self.docs:
            v = n.value
            if any(v == c or v.startswith(c + "=") for c in CRED_NAMES):
                self.add("credential", n, f"names {v.split('=')[0]}")
            elif v in CRED_PREFIXES:
                self.add("prefix", n, f"names the {v}* family")
            elif any(f in v for f in CRED_FILES) and not re.search(r"\s", v):
                self.add("file", n, f"names a credential file ({v})")
            elif ENDPOINT in v:
                self.add("endpoint", n, f"addresses {ENDPOINT}")

    def visit_keyword(self, n):
        if n.arg in CRED_NAMES:
            self.add("credential", n.value, f"sets {n.arg}= as a keyword")
        if n.arg == "system_job" and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str):
            # Every DECLARED system job is pinned to the function declaring
            # it: a new one (or one moved to a call site) fails the allowlist.
            self.add("system_job", n.value, f"declares system_job={n.value.value!r}")
        self.generic_visit(n)

    # -- what a command expression holds ------------------------------------
    def _values(self, name):
        if self.index is None:
            self.index = _assignment_index(self.scopes[0])
        for sc in reversed(self.scopes):
            vals = self.index.get((id(sc), name))
            if vals:
                return vals
        return None

    def _cmd_seg(self, arg):
        """``(source text incl. resolved names, is_data)``. ``is_data`` = the
        command is not a literal: it comes from a call, a subscript, an
        attribute or an unresolved name (a parameter) — job data that could
        be a claude launch."""
        seg = ast.get_source_segment(self.src, arg) or ""
        data = False
        todo, seen = [arg], set()
        for _hop in range(4):
            nxt = []
            for node in todo:
                if isinstance(node, ast.Name):
                    if node.id in seen:
                        continue
                    seen.add(node.id)
                    vals = self._values(node.id)
                    if not vals:
                        data = True
                        continue
                    seg += " " + node.id + " = " + " ".join(
                        ast.get_source_segment(self.src, v) or "" for v in vals)
                    nxt += vals
                elif isinstance(node, ast.BoolOp):
                    nxt += node.values
                elif isinstance(node, ast.IfExp):
                    nxt += [node.body, node.orelse]
                elif isinstance(node, ast.ListComp):
                    nxt += [g.iter for g in node.generators]
                elif isinstance(node, ast.BinOp):
                    nxt += [node.left, node.right]
                elif isinstance(node, (ast.Call, ast.Subscript, ast.Attribute, ast.Starred)):
                    data = True
            todo = nxt
        return seg, data

    def visit_Import(self, n):
        for a in n.names:
            top = a.name.split(".")[0]
            if top == "anthropic":
                self.add("client", n, "imports the anthropic SDK")
        self.generic_visit(n)

    def visit_ImportFrom(self, n):
        mod = (n.module or "").split(".")[0]
        if mod == "anthropic":
            self.add("client", n, "imports from the anthropic SDK")
        if mod == "claude_agent_sdk":
            for a in n.names:
                if a.name in SDK_SINKS:
                    self.add("sdk", n, f"imports claude_agent_sdk.{a.name}")
        if (n.module or "").endswith("spawn_options") or n.module == "spawn_options":
            for a in n.names:
                if a.name in SELECTORS:
                    self.add("selector", n, f"imports spawn_options.{a.name}")
        self.generic_visit(n)

    def visit_Attribute(self, n):
        if n.attr in SELECTORS and isinstance(n.ctx, ast.Load):
            self.add("selector", n, f"uses .{n.attr} (a credential selector — ask auth_env)")
        self.generic_visit(n)

    def visit_Call(self, n):
        f = n.func
        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
        if name == "Decision" and not re.search(r"^class Decision\b", self.src, re.M):
            # (engine.py's own backend Decision is a different class.)
            self.add("selector", n, "constructs a Decision (only the router issues one)")
        if (name in MESSAGE_CALLS and isinstance(f, ast.Attribute)
                and isinstance(f.value, ast.Attribute) and f.value.attr == "messages"):
            recv = f.value.value
            origin = ast.get_source_segment(self.src, recv) or ""
            if isinstance(recv, ast.Name):
                vals = self._values(recv.id)
                origin += " " + " ".join(ast.get_source_segment(self.src, v) or "" for v in (vals or ()))
                if vals is None and self.imports_intelligence:
                    origin += " client()"   # a client handed in, in a file that routes
            if isinstance(recv, ast.Call) or _CLIENT_ORIGIN.search(origin):
                self.add("messages", n, f"calls {origin.split()[0] if origin.split() else '?'}.messages.{name}(...)")
        if name in getattr(self, "wrappers", ()) and n.args and (
                isinstance(f, ast.Name) or isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                and f.value.id in ("self", "cls")):
            seg, data = self._cmd_seg(n.args[0])
            if _CLAUDE_TOKEN.search(seg):
                self.add("spawn", n, f"spawns claude via wrapper {name}({seg[:50]})")
            elif data and self.mentions_claude:
                self.add("spawn", n, f"runs a data-supplied command via wrapper {name}(...) — could be claude")
        if name in CLIENTS:
            self.add("client", n, f"constructs {name}(...)")
        if name == "ClaudeSDKClient":
            self.add("sdk", n, "launches ClaudeSDKClient(...)")
        elif (name in SDK_SINKS and isinstance(f, ast.Attribute)
              and isinstance(f.value, ast.Name) and f.value.id == "claude_agent_sdk"):
            self.add("sdk", n, f"launches claude_agent_sdk.{name}(...)")
        if name in SELECTORS and isinstance(f, ast.Name):
            self.add("selector", n, f"calls {name}(...)")
        mod = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else None
        if name in SPAWNERS and (mod in SPAWN_MODULES or isinstance(f, ast.Name) and name in ("Popen", "check_output", "create_subprocess_exec")):
            arg = n.args[0] if n.args else None
            seg = ast.get_source_segment(self.src, arg) if arg is not None else ""
            # A file that never names claude cannot build a claude command.
            if isinstance(arg, ast.Name) and self.mentions_claude:
                # Follow names a couple of hops (slim = [c for c in cmd ...]).
                todo, seen = [arg.id], set()
                for _hop in range(3):
                    nxt = []
                    for nm in todo:
                        if nm in seen:
                            continue
                        seen.add(nm)
                        if self.index is None:
                            self.index = _assignment_index(self.scopes[0])
                        for sc in reversed(self.scopes):
                            vals = [ast.get_source_segment(self.src, v) or ""
                                    for v in self.index.get((id(sc), nm), ())]
                            if vals:
                                seg += " " + nm + " = " + " ".join(vals)
                                nxt += re.findall(r"[A-Za-z_]\w*", " ".join(vals))
                                break
                    if _CLAUDE_TOKEN.search(seg):
                        break
                    todo = nxt
            if name.startswith(("exec", "spawn")) and len(n.args) > 1:
                # os.execve(path, ["claude", ...], env): the argv names the
                # program even when the path is a variable (seen once:
                # detach's claude shim was invisible until this line).
                seg += " " + (ast.get_source_segment(self.src, n.args[1]) or "")
            if seg and _CLAUDE_TOKEN.search(seg):
                self.add("spawn", n, f"spawns claude via {name}({seg[:50]})")
        self.generic_visit(n)


def _spawn_wrappers(tree: ast.AST) -> set[str]:
    """Functions that hand one of their PARAMETERS to a process spawner as
    the command (``def run(cmd): subprocess.run(cmd)``): a call to one of
    these is a spawn, judged at the CALL SITE by what it passes."""
    out = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs}
        for c in ast.walk(fn):
            if not (isinstance(c, ast.Call) and c.args):
                continue
            f = c.func
            nm = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
            mod = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else None
            if nm in SPAWNERS and (mod in SPAWN_MODULES or isinstance(f, ast.Name)) \
                    and isinstance(c.args[0], ast.Name) and c.args[0].id in params:
                out.add(fn.name)
    return out


class Unparseable(Exception):
    pass


def scan_py(rel, src):
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        raise Unparseable(f"{rel}:{e.lineno}: {e.msg}")
    v = _V(src)
    v.visit(tree)
    return v.hits


_FN_SH = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\s*\)\s*\{?")
_FN_JS = re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)|^\s*(?:export\s+)?(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\(|function)")
_CRED_ANY = re.compile(r"\b(%s)\b" % "|".join(CRED_NAMES))
# `claude` (or $CLAUDE_BIN) in COMMAND position: line start, after ; & | $( `
# or a prefix like exec/nice/timeout N/sudo -u x. A path in a `for` list or
# an argument to grep is not a launch.
_SH_CLAUDE_TOK = re.compile(r"[\"']?(\$\{?CLAUDE_BIN\}?|[\w./~-]*/claude|claude)[\"']?(?=\s|$|[;|&)`])")
# What may sit right before a command word: line start, ; & | $( ` or a
# launcher prefix (exec, nice -n N, ionice -c N, timeout N, env, sudo -u x).
_SH_CMD_PREFIX = re.compile(
    r"(^|[;&|]|\$\(|`|\b(exec|nice|ionice|timeout|env|sudo|-n\s*\d+|-c\s*\d|-u\s+\S+|\d+[smh]?))\s*$")


def _sh_runs_claude(code: str) -> bool:
    """`claude` (or $CLAUDE_BIN) in COMMAND position. A path in a `for` list
    or an argument to grep is not a launch."""
    if "claude" not in code and "CLAUDE_BIN" not in code:
        return False
    for m in _SH_CLAUDE_TOK.finditer(code):
        if m.start() and (code[m.start() - 1].isalnum() or code[m.start() - 1] in "_-"):
            continue
        if _SH_CMD_PREFIX.search(code[:m.start()][-60:]):
            return True
    return False


_JS_SPAWN = re.compile(r"\b(spawn|spawnSync|exec|execSync|execFile|execFileSync|fork)\s*\(\s*[`'\"][^`'\"]*\bclaude\b")
_JS_SDK = re.compile(r"@anthropic-ai/(sdk|claude-agent-sdk|claude-code)")


def _strip_js_comment(line: str) -> str:
    """Drop a ``//`` line comment — but not a ``//`` inside a string or
    template literal (``"https://api.anthropic.com"`` is code, not a
    comment; stripping it hid the endpoint, round-2 review)."""
    quote = None
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif line.startswith("//", i):
            return line[:i]
        i += 1
    return line


def scan_text(rel, src, lang):
    hits, fn = [], "<module>"
    fnre = _FN_SH if lang == "sh" else _FN_JS
    for i, line in enumerate(src.splitlines(), 1):
        m = fnre.match(line)
        if m:
            fn = next(g for g in m.groups() if g)
        elif re.match(r"^\}", line):
            fn = "<module>"
            continue
        code = line
        if lang == "sh":
            code = re.sub(r"(^|\s)#.*$", "", line)
        else:
            code = _strip_js_comment(line)
            if code.lstrip().startswith("*"):
                continue
        if _CRED_ANY.search(code):
            hits.append(("credential", fn, i, f"names {_CRED_ANY.search(code).group(1)}"))
        if any(f in code for f in CRED_FILES):
            hits.append(("file", fn, i, "names a credential file"))
        if ENDPOINT in code:
            hits.append(("endpoint", fn, i, f"addresses {ENDPOINT}"))
        if lang == "sh" and _sh_runs_claude(code) and not re.search(
                r"\b(echo|printf|say|log|grep|pgrep|pkill|ps|command -v|which)\b[^;|&]*claude", code):
            hits.append(("spawn", fn, i, "runs the claude CLI"))
        if lang == "js":
            if _JS_SPAWN.search(code):
                hits.append(("spawn", fn, i, "spawns the claude CLI"))
            if _JS_SDK.search(code):
                hits.append(("client", fn, i, "imports an Anthropic SDK"))
    return hits


def scan(root: Path, files=None):
    found, broken = {}, []
    for rel, lang in (files if files is not None else sources(root)):
        if lang == "unreadable":
            broken.append(f"{rel}: unreadable")
            continue
        try:
            src = (root / rel).read_text(errors="replace")
        except OSError as e:
            broken.append(f"{rel}: unreadable ({e})")
            continue
        try:
            hits = scan_py(rel, src) if lang == "py" else scan_text(rel, src, lang)
        except Unparseable as e:
            broken.append(str(e))
            continue
        for kind, fn, line, what in hits:
            found.setdefault((rel, fn, kind), []).append(f"{rel}:{line} [{fn}]: {what}")
    return found, broken


# ---------------------------------------------------------------------------
# The ONLY exceptions: (file, function, kind) -> (exact count, reason, proofs).
# A count that moves either way fails (a new hit is a new bypass; a vanished
# one is a stale allowance). ROUTED entries carry proofs: (file, function,
# needle) triples that must hold, so the sink still takes the router's env.
# ---------------------------------------------------------------------------
_SDK_PROOF = (
    ("neo/core/engine.py", "build_claude_options", "_turn_env("),
    ("neo/core/engine.py", "_turn_env", "sdk_env("),
    ("neo/core/spawn_options.py", "sdk_env_metered", ".require()"),
)
ALLOWED: dict[tuple[str, str, str], tuple[int, str, tuple]] = {
    # ---- launches that take the router's env -------------------------------
    ("neo/core/runner.py", "run_claude", "spawn"): (
        2, "ROUTED: the CLI turn's env is the auth_env Decision; an "
           "unauthorised decision returns before Popen.",
        (("neo/core/runner.py", "run_claude", "_auth_env("),
         ("neo/core/runner.py", "run_claude", "if not _decision.authorized"))),
    ("neo/core/runner.py", "_drain_sdk_query", "sdk"): (
        1, "ROUTED: query() runs on options from engine.build_claude_options, "
           "whose env is sdk_env (auth_env(...).require(): refused = raise).",
        _SDK_PROOF),
    ("neo/web/neo_session.py", "_default_client_factory", "sdk"): (
        2, "ROUTED: the warm session's ClaudeSDKClient gets options from "
           "engine.build_claude_options -> sdk_env (refused = raise).",
        _SDK_PROOF),
    ("tools/swarm_review.py", "_spawn_claude", "spawn"): (
        1, "ROUTED: system job swarm_review; refused = no spawn.",
        (("tools/swarm_review.py", "_spawn_claude", 'system_job="swarm_review"'),
         ("tools/swarm_review.py", "_spawn_claude", "if not d.authorized"))),
    ("tools/swarm_lanes.py", "_default_launch", "spawn"): (
        1, "ROUTED: the lane's verified requester (parent task row); refused = "
           "no spawn.",
        (("tools/swarm_lanes.py", "_default_launch", "so.auth_env("),
         ("tools/swarm_lanes.py", "_default_launch", "_lane_requester("),
         ("tools/swarm_lanes.py", "_default_launch", "if not d.authorized"))),
    ("neo/core/intelligence.py", "_cached", "selector"): (
        1, "ROUTED: new_anthropic_client is handed the Decision itself (no key "
           "argument exists); an unauthorised decision returns before it.",
        (("neo/core/intelligence.py", "_cached", "d = decision(requester, system_job=system_job, store=store)"),
         ("neo/core/intelligence.py", "_cached", "if not d.authorized"))),
    ("neo/core/engines.py", "_engine_auth", "selector"): (
        2, "ROUTED: copies the credential lines OUT of the auth_env Decision "
           "into the sandbox env file; refused = no lines.",
        (("neo/core/engines.py", "_engine_auth", "_so.auth_env("),
         ("neo/core/engines.py", "_engine_auth", "if not d.authorized"))),
    ("tools/neo_promote.py", "_gate_org_key", "selector"): (
        2, "ROUTED: copies the promote_gate system job's Decision into the gate "
           "env; a refusal or router error raises PromotionRefused.",
        (("tools/neo_promote.py", "_gate_org_key", 'system_job="promote_gate"'),
         ("tools/neo_promote.py", "_gate_org_key", "raise PromotionRefused"))),
    ("tools/neo_promote.py", "_gate_org_key", "credential"): (
        1, "ROUTED: same copy (ANTHROPIC_AUTH_TOKEN blanked from the Decision).",
        (("tools/neo_promote.py", "_gate_org_key", "spawn_options.auth_env("),)),
    ("tools/detach.py", "_run_with_auth", "spawn"): (
        2, "ROUTED: the job's command runs on resolve_worker_auth's Decision "
           "env; a refused decision launches no claude (rc 126) and any other "
           "job runs on the router's credential-free env.",
        (("tools/detach.py", "_run_with_auth", "resolve_worker_auth("),
         ("tools/detach.py", "_run_with_auth", "if not d.authorized"),
         ("tools/detach.py", "_run_with_auth", "if _is_claude_cmd(cmd)"),
         ("tools/detach.py", "_run_with_auth", "return 126"))),
    ("tools/detach.py", "cmd_shim", "spawn"): (
        1, "ROUTED: the claude on a detached job's PATH. It re-applies the "
           "snapshot of the Decision _run_with_auth got (a script's own "
           "credential export is dropped) and refuses with no snapshot.",
        (("tools/detach.py", "cmd_shim", "reapply_routed_env("),
         ("tools/detach.py", "cmd_shim", "return 126"),
         ("tools/detach.py", "_run_with_auth", "_pin_routed_env(jd, d.env, so)"))),
    ("tools/detach.py", "_Attempt.__init__", "spawn"): (
        1, "ROUTED: the shim's supervised call. The first attempt "
           "runs on cmd_shim's re-applied snapshot; a credential-limit hop runs "
           "only on a fresh resolve_worker_auth Decision (credential-free "
           "trusted base, verified requester) that is authorized and on a "
           "meter not yet tried, else no new claude starts.",
        (("tools/detach.py", "cmd_shim", "reapply_routed_env("),
         ("tools/detach.py", "_route_again", "resolve_worker_auth("),
         ("tools/detach.py", "_route_again", "_trusted_base("),
         ("tools/detach.py", "_supervise", "if d is not None and not d.authorized"),
         ("tools/detach.py", "_supervise", "d.meter in tried"),
         # The hop runs on the Decision's env, and nothing else ...
         ("tools/detach.py", "_supervise", "new_env = _decided_env(d, so, env)"),
         ("tools/detach.py", "_supervise", "env, meter, cur = new_env, d.meter, nrec"),
         # ... as does a later call after a reroute (sticky path; the
         # indentation tells it apart from the hop's new_env line).
         ("tools/detach.py", "_supervise", "if d.authorized and d.meter != meter:"),
         ("tools/detach.py", "_supervise", "                    env = _decided_env(d, so, env)"),
         ("tools/detach.py", "_decided_env", "out = d.env"))),
    ("neo/core/intelligence.py", "_create", "messages"): (
        1, "ROUTED: the client is _cached's (built from the Decision); every "
           "response and every post-submission exception is ledgered.",
        (("neo/core/intelligence.py", "complete", "cli, dec = _cached("),
         ("neo/core/intelligence.py", "complete_json", "cli, dec = _cached("),
         ("neo/core/intelligence.py", "_create", "unpriced=True"),
         ("neo/core/intelligence.py", "_create", "decision=dec)"))),
    ("neo/core/intelligence.py", "_acreate", "messages"): (
        1, "ROUTED: async twin of _create — same seam, same ledger.",
        (("neo/core/intelligence.py", "acomplete", "cli, dec = _cached("),
         ("neo/core/intelligence.py", "acall_tool", "cli, dec = _cached("),
         ("neo/core/intelligence.py", "_acreate", "unpriced=True"),
         ("neo/core/intelligence.py", "_acreate", "decision=dec)"))),
    # ---- declared system jobs (no requester: the org pays, by name) --------
    ("tools/swarm_review.py", "_spawn_claude", "system_job"): (
        2, "SYSTEM JOB: per-commit review — no human requester. Named twice: to "
           "the router, and to turn_user.apply_cli for its Linux account.", ()),
    ("tools/neo_promote.py", "_gate_org_key", "system_job"): (
        1, "SYSTEM JOB: the promotion gate's test run.", ()),
    ("neo/domain/triage.py", "main", "system_job"): (
        1, "SYSTEM JOB: the org inbox sweep (cron entry point).", ()),
    ("neo/web/app_icons.py", "generate.complete", "system_job"): (
        1, "SYSTEM JOB: service_helper — app icon generation for the catalog.", ()),
    # ---- not a payer decision ----------------------------------------------
    ("tools/neo_promote.py", "_service_env", "prefix"): (
        2, "SCRUB: _service_env() SKIPS every ANTHROPIC_*/CLAUDE_CODE_* line of "
           "the deployed .env; the gate's credential comes only from "
           "_gate_org_key (the router).", ()),
    ("tools/neo_promote.py", "_gate_suite_env", "prefix"): (
        2, "SCRUB: the test suites of a proposed change get no Claude credential.", ()),
    ("neo/core/engines.py", "<module>", "selector"): (
        1, "TRANSPORT ONLY: the claude_code engine row names the variable its "
           "sandbox reads (key_envs); the value comes from _engine_auth.", ()),
    ("neo/core/providers.py", "<module>", "endpoint"): (
        1, "TRANSPORT ONLY: the anthropic provider row's base URL; each call's "
           "payer is intelligence.decision() and its spend record_api_spend().",
        ()),
    ("neo/core/seat_token.py", "validate_live", "endpoint"): (
        1, "CANNOT ROUTE: tests the CANDIDATE seat being saved — choosing any "
           "other credential would invalidate the check. Records its usage on "
           "the ledger (payer seat:candidate, unpriced), never the token.",
        (("neo/core/seat_token.py", "validate_live", "_record_validation_spend()"),
         ("neo/core/seat_token.py", "_record_validation_spend", "record_api_spend("))),
    # The shell scanner names the last function defined above the hit; the
    # lines are step 6 of the script itself.
    ("neo/install/legacy_cutover_root.sh", "auto_rollback", "file"): (
        3, "NOT A CALL: the one-time cutover copies the box's own Claude login "
           "from the old service user to the new one; nothing launches or "
           "authenticates here.", ()),
}
REASONS = ("ROUTED", "SCRUB", "CANNOT ROUTE", "TRANSPORT ONLY", "NOT A CALL",
           "VERSION PROBE", "SYSTEM JOB")


_REPO_SCAN: list = []


def _repo_scan():
    if not _REPO_SCAN:
        _REPO_SCAN.append(scan(REPO))
    return _REPO_SCAN[0]


def _offenders(found):
    out = []
    for key, lines in sorted(found.items()):
        allowed = ALLOWED.get(key)
        if allowed is None or len(lines) != allowed[0]:
            out += lines
    return out


# ------------------------------------------------------------- the scan

def test_only_the_router_decides_who_pays_for_claude():
    found, broken = _repo_scan()
    assert not broken, "unscannable files (fix or delete them):\n  " + "\n  ".join(broken)
    offenders = _offenders(found)
    assert not offenders, (
        "Claude launch / client / credential outside neo/core/spawn_options.py "
        "— ask the router (spawn_options.auth_env for a spawn, sdk_env for an "
        "SDK session, intelligence.decision + new_anthropic_client(decision) "
        "for a direct call):\n  " + "\n  ".join(offenders))


def test_allowlist_is_exact_and_not_stale():
    found, _broken = _repo_scan()
    stale = [f"{f} [{fn}/{k}] expected {n}, found {len(found.get((f, fn, k), []))}"
             for (f, fn, k), (n, _why, _p) in ALLOWED.items()
             if len(found.get((f, fn, k), [])) != n]
    assert not stale, "allowlist out of date (exact counts):\n  " + "\n  ".join(stale)
    for key, (_n, why, proofs) in ALLOWED.items():
        cls = why.split(":")[0]
        assert cls in REASONS, key
        assert (cls == "ROUTED") <= bool(proofs), f"{key}: a ROUTED sink needs a proof"


def _function_source(rel: str, qualname: str) -> str:
    src = (REPO / rel).read_text()
    tree = ast.parse(src)

    def walk(node, prefix):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = f"{prefix}.{ch.name}" if prefix else ch.name
                if q == qualname:
                    return ast.get_source_segment(src, ch)
                got = walk(ch, q)
                if got:
                    return got
        return None
    return walk(tree, "") or ""


def test_every_routed_sink_still_takes_the_routers_env():
    """The allowance is pinned to the FUNCTION and to what it does: swap the
    router call for anything else and the proof needle is gone."""
    missing = []
    for key, (_n, _why, proofs) in ALLOWED.items():
        for rel, fn, needle in proofs:
            if needle not in _function_source(rel, fn):
                missing.append(f"{key}: {rel}:{fn} no longer contains {needle!r}")
    assert not missing, "\n  ".join(missing)



# Each shape is a bypass the reviewer showed could pass the old scanner, or
# one that really existed. Every one must be caught; the controls must not.
BYPASSES = {
    "tools/a_org_pick.py": "from neo.core import spawn_options as so\nk = so.org_api_key()\n",
    "tools/b_with_org.py": "from neo.core import spawn_options as so\nenv = so.with_org_key(env)\n",
    "tools/c_raw_cli.py": 'import subprocess\nsubprocess.run(["claude", "-p", "hi"])\n',
    "tools/d_cli_var.py": ('import subprocess\ndef go(p):\n    cmd = [CLAUDE_BIN, "-p", p]\n'
                           '    subprocess.Popen(cmd)\n'),
    "tools/e_sdk.py": ("from claude_agent_sdk import ClaudeSDKClient\n"
                       "c = ClaudeSDKClient(options=o)\n"),
    "tools/f_sdk_attr.py": "import claude_agent_sdk\nclaude_agent_sdk.query(prompt='x')\n",
    "tools/g_client.py": "import anthropic\nc = anthropic.Anthropic()\n",
    "tools/h_http.py": 'URL = "https://api.anthropic.com/v1/messages"\n',
    "tools/i_keyenv.py": "from neo.core.spawn_options import KEY_ENV\n",
    "tools/j_env.py": 'import os\nos.environ.get("CLAUDE_CODE_OAUTH_TOKEN")\n',
    "tools/k.sh": 'claude -p "$PROMPT" --output-format json\n',
    "tools/l.sh": 'curl -H "x-api-key: $ANTHROPIC_API_KEY" https://api.anthropic.com/v1/messages\n',
    "tools/m_extless": '#!/usr/bin/env bash\n"$CLAUDE_BIN" -p hi\n',
    "tools/n_node": "#!/usr/bin/env node\nrequire('child_process').spawn('claude', ['-p'])\n",
    "web/src/o.ts": "import Anthropic from '@anthropic-ai/sdk'\n",
    "bin/p_login": '#!/bin/sh\ncat ~/.claude/.credentials.json\n',
    "tools/q_newclient.py": "from neo.core import spawn_options as so\nc = so.new_anthropic_client(d)\n",
}
# Round-3 shapes (second external review): each was missed before.
BYPASSES.update({
    "bugs/k_wrapper.py": ('import subprocess\n'
                          'def run(cmd, cwd=None):\n    return subprocess.run(cmd, cwd=cwd)\n'
                          'def go(p):\n    run(["/usr/local/bin/claude", "--print", p])\n'),
    "tools/l_job_cmd.py": ('import subprocess\n'
                           'def _call(cmd, env):\n    return subprocess.call(cmd, env=env)\n'
                           'def go(job):\n    # runs a claude job\n'
                           '    cmd = job.get("cmd") or []\n    _call(cmd, {})\n'),
    "tools/m_client_msg.py": ('from neo.core import intelligence\n'
                              'r = intelligence.client().messages.create(model="m", messages=[])\n'),
    "tools/n_cached_msg.py": ('from neo.core import intelligence\n'
                              'cli, dec = intelligence._cached("sync", 5, None)\n'
                              'cli.messages.create(model="m", messages=[])\n'),
    "tools/o_mint.py": ('from neo.core.spawn_options import Decision, _ROUTER\n'
                        'd = Decision(_ROUTER, {}, "org")\n'),
    "tools/o2_mint.py": ('from neo.core import spawn_options as so\n'
                         'd = so.Decision(None, {}, "org")\n'),
    "tools/o3_tuple.py": ('import subprocess\ndef go(p):\n'
                          '    cmd, cwd = [CLAUDE_BIN, "-p", p], "/"\n'
                          '    subprocess.run(cmd, cwd=cwd)\n'),
    "tools/p_issue.py": "from neo.core import spawn_options as so\nd = so._issue('org', {})\n",
    "tools/q_job.py": ('from neo.core import intelligence\n'
                      'intelligence.complete("hi", purpose="x", system_job="service_helper")\n'),
    "web/src/u.ts": 'const u = "https://api.anthropic.com/v1/messages"; // call it\n',
})

CONTROLS = {
    "tools/r_ok.py": ('"""ANTHROPIC_API_KEY in a docstring is prose."""\n'
                      'P = "Never read ~/.claude/.credentials.json yourself."\n'
                      'from neo.core import spawn_options as so\n'
                      'd = so.auth_env(env, who, store)\n'),
    "tools/s_ok.sh": '# claude -p in a comment\necho "claude is busy"\n',
    # A Twilio client's .messages.create is not a Claude call.
    "neo/channels/t_sms.py": ('from twilio.rest import Client\n'
                              'client = Client(sid, tok)\n'
                              'client.messages.create(to="+1", body="hi")\n'),
    # A wrapper fed a literal non-claude command is not a launch.
    "tools/v_wrap_ok.py": ('import subprocess\ndef run(cmd):\n    return subprocess.run(cmd)\n'
                           'run(["git", "status"])\n'),
    "web/src/w_ok.ts": 'const x = 1; // see https://api.anthropic.com docs\n',
}


def _write(root, files):
    for rel, src in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src)
    return [(rel, kind_of(root, rel)) for rel in files]


def test_scanner_catches_every_bypass_shape(tmp_path):
    for entry in _write(tmp_path, BYPASSES):
        found, broken = scan(tmp_path, [entry])
        assert found and not broken, f"scanner missed {entry[0]}: {BYPASSES[entry[0]]!r}"
    for entry in _write(tmp_path, CONTROLS):
        found, broken = scan(tmp_path, [entry])
        assert not found and not broken, (entry, found)


def test_an_unparseable_file_fails_the_scan(tmp_path):
    entries = _write(tmp_path, {"tools/broken.py": "def x(:\n"})
    _found, broken = scan(tmp_path, entries)
    assert broken and "tools/broken.py" in broken[0]


def test_an_allowance_does_not_cover_a_new_function(tmp_path):
    """Allowlisted by FUNCTION: the same sink in another function of an
    allowlisted file is an offender."""
    rel = "tools/swarm_review.py"
    src = (REPO / rel).read_text() + (
        '\n\ndef _sneaky(p):\n    return subprocess.run([CLAUDE_BIN, "-p", p])\n')
    entries = _write(tmp_path, {rel: src})
    found, _ = scan(tmp_path, entries)
    assert any("[_sneaky]" in line for line in _offenders(found))

# ------------------------------------------------------- the router order

from neo.core import spawn_options as so  # noqa: E402

SEAT = "sk-ant-oat01-" + "s" * 20
ORG = "sk-ant-api03-" + "o" * 20
WHO = "avery@org7.example"


class _Store:
    def __init__(self, token=SEAT, parked_until=0):
        self.token, self.until = token, parked_until
        self.meters, self.spend = [], []

    def get_user(self, email):  # the router checks the requester is a user (4158 r3)
        return {"email": email}

    def get_user_settings(self, who):
        return {"seat_first": True}

    def get_seat_token(self, who):
        return None if self.until > time.time() else self.token

    def seat_status(self, who):
        return {"connected": bool(self.token), "exhausted_until": self.until}

    def mark_seat_exhausted(self, who, until, error=None):
        self.until = until

    def log_seat_turn(self, **kw):
        self.meters.append(kw)

    def log_model_spend(self, **kw):
        self.spend.append(kw)

    def note_meter_change(self, who, meter):
        return None


@pytest.fixture
def org_key(monkeypatch, tmp_path):
    monkeypatch.setattr(so, "org_card_api_key", lambda: ORG)
    monkeypatch.setattr(so, "billing_policy", lambda store=None: so.POLICY_SEAT_THEN_KEY)
    monkeypatch.setattr(so, "_service_root", lambda: tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    return ORG


def test_router_prefers_the_seat_over_an_available_org_key(org_key):
    env, meter = so.auth_env({"ANTHROPIC_API_KEY": ORG}, WHO, _Store())
    assert meter == so.SEAT_METER
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SEAT and env["ANTHROPIC_API_KEY"] == ""
    assert so.meter_of_env(env) == so.SEAT_METER


def test_router_falls_to_the_org_key_when_the_seat_is_parked(org_key):
    env, meter = so.auth_env({}, WHO, _Store(parked_until=time.time() + 3600))
    assert meter == so.API_METER and env["ANTHROPIC_API_KEY"] == ORG
    assert not env.get("CLAUDE_CODE_OAUTH_TOKEN")
    assert so.meter_of_env(env) == so.API_METER


# ---------------------------------------------- detached workers via the router

_D = REPO / "tools" / "detach.py"
_spec = importlib.util.spec_from_file_location("detach_invariant", _D)
detach = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(detach)


@pytest.fixture
def worker(org_key, monkeypatch, tmp_path):
    """A detach job whose 'claude' writes out the credential it was handed."""
    monkeypatch.setattr(detach, "_open_store", lambda repo=None: None)
    monkeypatch.setattr(detach, "verified_requester", lambda *a, **k: WHO)
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_text('{"claudeAiOauth": {"accessToken": "LOGIN"}}')
    monkeypatch.setattr(detach.os, "environ", {"PATH": "/bin", "HOME": str(home)})
    jd = tmp_path / "job"
    jd.mkdir()
    (jd / "log").touch()
    out = tmp_path / "seen"
    names = list(CRED_NAMES) + ["HOME", "CLAUDE_CONFIG_DIR",
                                "CLAUDE_SECURESTORAGE_CONFIG_DIR"]
    script = ("import os,json; json.dump({k: os.environ.get(k, '') for k in "
              f"{names!r}}}, open({str(out)!r}, 'w'))")
    job = {"name": "j", "cmd": [sys.executable, "-c", script], "cwd": str(tmp_path),
           "requester": WHO, "task": 4158}

    def run(store, cmd=None):
        rc = detach._run_with_auth(jd, dict(job, cmd=cmd or job["cmd"]),
                                   tmp_path, store=store)
        import json
        return rc, (json.loads(out.read_text()) if out.exists() else None)
    return run


def test_worker_seat_to_seat(worker):
    rc, seen = worker(_Store())
    assert rc == 0 and seen["CLAUDE_CODE_OAUTH_TOKEN"] == SEAT and not seen["ANTHROPIC_API_KEY"]


def test_worker_parked_seat_to_org(worker):
    rc, seen = worker(_Store(parked_until=time.time() + 3600))
    assert rc == 0 and seen["ANTHROPIC_API_KEY"] == ORG and not seen["CLAUDE_CODE_OAUTH_TOKEN"]


def test_worker_with_no_credential_never_launches_claude(worker, monkeypatch, tmp_path, capsys):
    """A refused decision + a ``claude`` command = no launch (rc 126)."""
    monkeypatch.setattr(so, "org_card_api_key", lambda: "")
    monkeypatch.setattr(so, "org_api_key", lambda: "")
    stub = tmp_path / "bin" / "claude"
    stub.parent.mkdir()
    ran = tmp_path / "claude-ran"
    stub.write_text(f"#!/bin/sh\ntouch {ran}\n")
    stub.chmod(0o755)
    rc, _ = worker(_Store(token=None), cmd=[str(stub), "-p", "hi"])
    assert rc == 126 and not ran.exists()  # the login file in HOME is not a fallback
    assert "REFUSED" in capsys.readouterr().out


def test_worker_with_no_credential_runs_other_jobs_with_no_login(worker, monkeypatch, tmp_path):
    """detach is a general job runner: a non-Claude job still runs, but on
    the router's refused env -- no credential, and HOME/config point at
    nothing, so a claude it starts cannot reach the login file."""
    monkeypatch.setattr(so, "org_card_api_key", lambda: "")
    monkeypatch.setattr(so, "org_api_key", lambda: "")
    rc, seen = worker(_Store(token=None))
    assert rc == 0 and seen is not None
    assert not any(seen[k] for k in CRED_NAMES), seen
    login_home = str(tmp_path / "home")
    for k in ("HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR"):
        assert seen[k] and not seen[k].startswith(login_home)
        assert not Path(seen[k]).exists()


# ------------------------------------------------- pinned call graphs
def _callers(rel: str) -> dict[str, set[str]]:
    """name -> set of top-level functions in ``rel`` that call it."""
    tree = ast.parse((REPO / rel).read_text())
    out: dict[str, set[str]] = {}
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for c in ast.walk(fn):
            if isinstance(c, ast.Call):
                f = c.func
                nm = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
                if nm:
                    out.setdefault(nm, set()).add(fn.name)
    return out


# Who may reach each router internal. A second decision function inside
# spawn_options (one that calls _seat/_org/_issue itself) changes a row.
ROUTER_CALL_GRAPH = {
    "_issue": {"_org", "_refused", "_seat"},
    "_seat": {"auth_env"},
    "_org": {"auth_env"},
    "_seat_state": {"auth_env"},
    "_known_requester": {"auth_env"},
    "_router_store": {"auth_env"},
    "_refused": {"_org", "auth_env", "credential_free_env"},
}


def test_only_auth_env_reaches_the_payer_internals():
    got = _callers("neo/core/spawn_options.py")
    drift = {k: sorted(got.get(k, set())) for k, v in ROUTER_CALL_GRAPH.items()
             if got.get(k, set()) != v}
    assert not drift, (
        "spawn_options has a second path to a payer: router internals are "
        f"now reached from {drift} (expected {ROUTER_CALL_GRAPH}). ONE "
        "router: auth_env decides.")


def test_the_routed_messages_sinks_are_only_fed_by_cached():
    got = _callers("neo/core/intelligence.py")
    assert got.get("_create") == {"complete", "complete_json"}, got.get("_create")
    assert got.get("_acreate") == {"acomplete", "acall_tool"}, got.get("_acreate")


def test_system_jobs_are_pinned():
    """A system job is the org paying with no requester. Adding one is a
    policy change the owner signs off on — change this set and AUDIT.md in
    the same commit."""
    from neo.core import spawn_options as so
    assert set(so.SYSTEM_JOBS) == {
        "triage", "promote_gate", "swarm_review", "bug_dispatch", "service_helper"}
