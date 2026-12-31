"""Guard: no NEW service name enters the Neo core.

Rule ("don't hard code any apps"): anything
that belongs to ONE service is an APP: a shipped record under
``neo/domain/app_records/`` plus, when it needs behaviour, a plugin package
under ``neo/domain/app_plugins/<slug>/``. The core keeps app-agnostic
capabilities only.

A list of known names alone would miss a service nobody listed, so five things
are compared with the committed baseline (``apps_out_baseline.json``):

  modules  core files or folders named after a service
  refs     how often each file names a service. The names are the list below
           PLUS the slug and display name of every shipped record, so a new app
           is guarded from the day its record lands
  hosts    outside web hosts written in a core file (a service we never heard
           of is usually first seen as ``https://api.<it>.com``)
  rows     connections committed in ``integrations_registry.REGISTRY``
  imports  third-party packages the core imports (a vendor's SDK)

A file already listed under ``modules`` is not also counted for its own name:
the whole file is on the list to move out.

The baseline only shrinks. When a move lowers a number, this test asks for

    python neo/tests/test_no_service_in_core.py --write

which REFUSES to write anything larger than what is committed. There is no
flag to raise it. It was set once from what was really there for the first public
release, which keeps the common apps built in: every added entry was read, and each
is a public service named by a check on sending, signing in or connecting, or one
of Neo's own modules. What it cannot see: a service named only in the web UI's
own files, prompts or skills, or described without its name, its host (written
with ``https://``) or its package. A comment that names a service counts too.
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

NEO = Path(__file__).resolve().parents[1]
BASELINE = Path(__file__).resolve().with_name("apps_out_baseline.json")

# service -> regex counted per core file (case-insensitive).
SERVICES: dict[str, str] = {
    "google": r"google|gmail",
    "microsoft": r"microsoft|ms_?graph|outlook|sharepoint|onedrive|office ?365",
    "slack": r"slack",
    "teams": r"\bteams\b|msteams",
    "clickup": r"clickup",
    "readai": r"read[._ ]?ai\b|readai",
    "notion": r"\bnotion\b",
    "github": r"github",
    "buffer": r"bufferclient|domain\.buffer|buffer_(?:post|scheduled|due)|buffer\.com|\"buffer\"",
    "dropbox_sign": r"dropbox[_ ]?sign|hellosign",
    "ein_presswire": r"presswire",
    "facebook": r"facebook",
    "booking": r"booking_browser|booking\.com",
    "hotels": r"hotels_browser|hotels\.com",
    **{n: rf"(?<![a-z]){n}(?![a-z])" for n in (
        "airbnb", "airtable", "asana", "bitwarden", "brex", "calendly",
        "discord", "docusign", "drata", "easypost", "elevenlabs", "expensify",
        "figma", "gitlab", "hubspot", "intercom", "jira", "linkedin",
        "mailchimp", "metabase", "openai", "paypal", "plaid", "quickbooks",
        "salesforce", "sendgrid", "shopify", "stripe", "superhuman",
        "telegram", "testrail", "trello", "twilio", "webflow", "wellfound",
        "whatsapp", "workable", "xfinity", "youtube", "zendesk", "zoominfo",
    )},
}
# Extra names that mark a file as one service's module (path parts, whole
# words between underscores); every SERVICES key counts as well.
_MODULE_EXTRA = ("msteams", "read_ai", "ms_graph", "presswire", "hellosign", "gmail")
_SKIP_DIRS = {"tests", "__pycache__", "node_modules", "app_plugins", "app_records"}
# Not a service: this machine, documentation names, XML namespaces.
_PLAIN_HOST = re.compile(
    r"(?:^|\.)(?:localhost|local|internal|example|test|invalid|example\.(?:com|org|net)|w3\.org)$")
_HOST_RE = re.compile(r"(?:https?|wss?)://([a-z0-9-]+(?:\.[a-z0-9-]+)+)", re.I)


def services(root: Path = NEO) -> dict[str, re.Pattern]:
    """The list above plus every shipped record's slug and display name."""
    pats = dict(SERVICES)
    for f in sorted((root / "domain" / "app_records").glob("*.json")):
        try:
            spec = json.loads(f.read_text())["spec"]
        except Exception:  # noqa: BLE001 - a broken record has its own test
            continue
        slug = str(spec["slug"])
        if slug in pats:
            continue
        name = re.sub(r"\s*\(.*", "", str(spec.get("display_name") or slug)).strip()
        words = {re.escape(slug).replace("_", "[_ -]?"),
                 re.escape(name.lower()).replace(r"\ ", "[_ -]?")}
        pats[slug] = "|".join(rf"(?<![a-z]){w}(?![a-z])" for w in sorted(words))
    return {k: re.compile(v, re.I) for k, v in pats.items()}


def _core_files(root: Path):
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root)
        if any(part in _SKIP_DIRS for part in rel.parts[:-1]):
            continue
        if p.name.startswith("test_") or p.name == "conftest.py":
            continue
        yield p, rel


def _module_of(rel: Path, names: set[str]) -> tuple[str, set[str]]:
    """The first path part named after a service (``channels/slack/`` covers
    everything in it) and which names it carries; ("", set()) when none."""
    for i, part in enumerate(rel.parts):
        is_file = i == len(rel.parts) - 1
        stem = f"_{part.removesuffix('.py').lower()}_"
        hit = {n for n in names if f"_{n}_" in stem}
        if hit:
            return "/".join(rel.parts[:i + 1]) + ("" if is_file else "/"), hit
    return "", set()


def _imports(text: str) -> set[str]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            out.add(node.module.split(".")[0])
    return {n for n in out if n not in sys.stdlib_module_names and n != "neo"}


def _rows(root: Path) -> list[str]:
    """Slugs of the ``Integration(...)`` calls written in the registry file."""
    f = root / "core" / "integrations_registry.py"
    if not f.is_file():
        return []
    out = []
    for node in ast.walk(ast.parse(f.read_text())):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Integration":
            slug = next((k.value for k in node.keywords if k.arg == "slug"),
                        node.args[0] if node.args else None)
            if slug is not None:  # None: Integration(**row), an org's own data
                out.append(str(slug.value) if isinstance(slug, ast.Constant)
                           else ast.unparse(slug))
    return sorted(out)


def scan(root: Path = NEO) -> dict:
    pats = services(root)
    names = set(pats) | set(_MODULE_EXTRA)
    alias = {"msteams": "teams", "read_ai": "readai", "ms_graph": "microsoft",
             "presswire": "ein_presswire", "hellosign": "dropbox_sign",
             "gmail": "google"}
    modules: set[str] = set()
    imports: set[str] = set()
    refs: dict[str, dict[str, int]] = {}
    hosts: dict[str, list[str]] = {}
    for p, rel in _core_files(root):
        text = p.read_text(errors="ignore")
        module, own = _module_of(rel, names)
        if module:
            modules.add(module)
        own = {alias.get(n, n) for n in own}
        row = {k: len(r.findall(text)) for k, r in pats.items() if k not in own}
        if row := {k: n for k, n in row.items() if n}:
            refs[rel.as_posix()] = row
        seen = {h.lower() for h in _HOST_RE.findall(text)}
        if found := sorted(h for h in seen if not _PLAIN_HOST.search(h)
                           and not re.fullmatch(r"[\d.]+", h)):
            hosts[rel.as_posix()] = found
        imports |= _imports(text)
    return {"modules": sorted(modules), "refs": refs, "hosts": hosts,
            "rows": _rows(root), "imports": sorted(imports)}


def grown(current: dict, base: dict) -> list[str]:
    """What is in ``current`` and not allowed by ``base``."""
    out = [f"NEW service module in the core: {m}"
           for m in current["modules"] if m not in base["modules"]]
    out += [f"NEW connection row in integrations_registry: {r}"
            for r in current["rows"] if r not in base["rows"]]
    out += [f"NEW third-party package imported by the core: {i}"
            for i in current["imports"] if i not in base["imports"]]
    for f, row in current["refs"].items():
        allowed = base["refs"].get(f, {})
        out += [f"{f}: {svc} named {n}x, baseline allows {allowed.get(svc, 0)}x"
                for svc, n in row.items() if n > allowed.get(svc, 0)]
    for f, found in current["hosts"].items():
        out += [f"{f}: NEW outside host {h}" for h in found
                if h not in base["hosts"].get(f, [])]
    return out


def shrunk(current: dict, base: dict) -> list[str]:
    return [f"baseline is larger than the core: {m}" for m in grown(base, current)]


_HINT = ("\n\nWhat belongs to ONE service is an APP: a record under "
         "neo/domain/app_records/ and, if it needs code, a plugin package under "
         "neo/domain/app_plugins/<slug>/.")


def test_no_new_service_name_enters_the_core():
    problems = grown(scan(), json.loads(BASELINE.read_text()))
    assert not problems, "\n".join(problems) + _HINT


def test_the_baseline_only_shrinks():
    left = shrunk(scan(), json.loads(BASELINE.read_text()))
    assert not left, ("\n".join(left) + "\n\nGood: something moved out. Lock it in:"
                      " python neo/tests/test_no_service_in_core.py --write")


def _core(tmp_path: Path) -> Path:
    core = tmp_path / "neo"
    (core / "domain" / "app_records").mkdir(parents=True)
    (core / "core").mkdir()
    (core / "domain" / "plain.py").write_text("x = 1\n")
    (core / "core" / "integrations_registry.py").write_text(
        "REGISTRY = [Integration(slug='one')]\n")
    return core


def test_each_way_in_is_caught(tmp_path):
    core = _core(tmp_path)
    base = scan(core)
    assert grown(scan(core), base) == []
    (core / "domain" / "quickbooks_sync.py").write_text("y = 2\n")
    # Names on no list, so only the host, the package and the row give them away.
    (core / "domain" / "plain.py").write_text(
        "import frobnicate_sdk\nx = 'https://api.frobnicate.io/v1'\nz = 'Brex'\n")
    (core / "core" / "integrations_registry.py").write_text(
        "REGISTRY = [Integration(slug='one'), Integration('frobnicate')]\n")
    found = "\n".join(grown(scan(core), base))
    assert "NEW service module in the core: domain/quickbooks_sync.py" in found
    assert "domain/plain.py: NEW outside host api.frobnicate.io" in found
    assert "NEW third-party package imported by the core: frobnicate_sdk" in found
    assert "NEW connection row in integrations_registry: frobnicate" in found
    assert "domain/plain.py: brex named 1x, baseline allows 0x" in found


def test_a_new_record_guards_its_own_name(tmp_path):
    core = _core(tmp_path)
    (core / "domain" / "app_records" / "acme_tasks.json").write_text(json.dumps(
        {"spec": {"slug": "acme_tasks", "display_name": "Acme Tasks (beta)"}}))
    base = scan(core)
    (core / "domain" / "plain.py").write_text("# only for Acme Tasks\n")
    assert grown(scan(core), base) == [
        "domain/plain.py: acme_tasks named 1x, baseline allows 0x"]


def test_apps_are_exempt_and_a_move_out_must_be_locked_in(tmp_path):
    core = _core(tmp_path)
    (core / "domain" / "brex.py").write_text("u = 'https://api.brex.com'\n")
    base = scan(core)
    assert base["modules"] == ["domain/brex.py"]
    (core / "domain" / "app_plugins" / "brex").mkdir(parents=True)
    (core / "domain" / "brex.py").rename(
        core / "domain" / "app_plugins" / "brex" / "client.py")
    now = scan(core)
    assert grown(now, base) == [] and len(shrunk(now, base)) == 2


if __name__ == "__main__":
    now = scan()
    if "--write" not in sys.argv:
        print(json.dumps(now, indent=1, sort_keys=True))
        sys.exit(0)
    if BASELINE.exists() and (more := grown(now, json.loads(BASELINE.read_text()))):
        print("not written, the core grew:\n" + "\n".join(more) + _HINT)
        sys.exit(1)
    BASELINE.write_text(json.dumps(now, indent=1, sort_keys=True) + "\n")
    print("wrote", BASELINE.name)
