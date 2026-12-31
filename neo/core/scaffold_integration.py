"""Integration scaffold generator — "add an integration on request".

Given a small :class:`IntegrationSpec`, generate the three pieces every Neo
integration needs, following the *existing* framework patterns (do NOT
reinvent them):

  (a) a flag-gated wrapper module ``neo/domain/<slug>.py`` in the shape of
      ``neo/domain/clickup.py`` / ``neo/domain/notion.py``:
      a ``<Name>Disabled`` exception + a config loader that reads
      ``<slug>_token.json`` gated by ``<slug>_enabled.flag`` from the creds
      dir, plus thin ``get(path)`` / ``post(path, json=...)`` helpers against
      ``api_base_url``.

  (b) an ``Integration(...)`` row spliced into ``REGISTRY`` in
      ``neo/core/integrations_registry.py`` (idempotent — skipped if a row
      with that slug already exists). For ``api_key`` / ``bearer`` specs we
      also generate + wire a ``_validate_<slug>(key)`` validator in the same
      shape as ``_validate_clickup`` / ``_validate_hubspot``. For ``oauth``
      specs we add a slug branch in ``refresh_oauth_token()`` + a
      ``_<slug>_refresh_form(...)`` helper in the shape of
      ``_notion_refresh_form``.

  (c) a test stub ``neo/tests/test_<slug>_integration.py`` asserting the
      registry row exists with the right kind and that the wrapper raises
      ``<Name>Disabled`` when the flag is absent (uses a tmp
      ``NEO_CREDS_DIR``).

HARD RULE: this generator writes CODE files ONLY. It NEVER creates, reads,
or writes anything under the credentials dir — provisioning (dropping the
token + ``*_enabled.flag``) is done by the super admin via terminal or the dashboard
connect / rotate-key flow. The generated wrapper *reads* those paths at
runtime; it does not create them.

CLI:

    python -m neo.core.scaffold_integration \\
        --slug foo --display-name "Foo" --kind api_key \\
        --category Productivity --api-base-url https://api.foo.example \\
        --validate-endpoint /v1/me --auth-header-style "Bearer {key}"

    python -m neo.core.scaffold_integration --from-json spec.json

After scaffolding, RESTART the process so the new wrapper + registry row
load (code-gen at runtime can't hot-reload the dataclass list), then drop
the token + flag via the normal connect / rotate-key flow.
"""
from __future__ import annotations

from neo.core.paths import venv_cmd as _venv_cmd  # noqa: E402

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from neo.core.paths import CODE_ROOT

# The canonical registry source lives beside this module in neo/core.
REGISTRY_FILE = Path(__file__).resolve().parent / "integrations_registry.py"
WRAPPER_DIR = Path(CODE_ROOT) / "neo" / "domain"
TESTS_DIR = Path(CODE_ROOT) / "neo" / "tests"

# Kinds the scaffolder knows how to generate. "bearer" is a thin alias of
# api_key whose auth header defaults to "Bearer {key}"; both register a
# validate_fn. "oauth" wires a refresh handler instead. "browser_session"
# has NO REST auth at all — it drives a logged-in browser via a captured
# storage-state file, so it gets a Playwright skeleton wrapper (not an HTTP
# client) and no validator / refresh handler.
API_KEY_KINDS = ("api_key", "bearer")
# identity_mode is REQUIRED on every new integration (model).
VALID_IDENTITY_MODES = ("personal", "org", "split")
BROWSER_KINDS = ("browser_session",)
VALID_KINDS = ("oauth", "api_key", "bearer", "browser_session")


class ScaffoldError(RuntimeError):
    """Raised on a bad spec or a refused (non-idempotent) overwrite."""


@dataclass
class IntegrationSpec:
    """The small spec that drives code generation.

    ``kind`` is one of "oauth", "api_key", "bearer". For api_key/bearer the
    ``validate_endpoint`` + ``auth_header_style`` power the generated
    ``_validate_<slug>`` function. For oauth the ``token_endpoint`` /
    ``refresh_endpoint`` power the refresh form.
    """

    slug: str
    display_name: str
    kind: str
    # REQUIRED (identity/gating model): whose identity the
    # integration acts under — "personal" (a specific human's credential,
    # per-user vault only), "org" (one org credential, policy-gated +
    # attributed), or "split" (both legs). The scaffolder REFUSES a spec
    # without it, and integrations_registry raises at import if a row
    # lacks it — so it can't be skipped.
    identity_mode: str = ""
    category: str = "Other"
    icon: str = ""
    api_base_url: str = ""
    token_endpoint: str = ""     # oauth: token mint endpoint
    refresh_endpoint: str = ""   # oauth: refresh endpoint (defaults to token_endpoint)
    validate_endpoint: str = ""  # api_key/bearer: GET that 200s when key is valid
    # e.g. "Bearer {key}", "{key}", "Basic {b64(key:)}"
    auth_header_style: str = "Bearer {key}"
    key_help: str = ""
    key_url: str = ""

    def __post_init__(self) -> None:
        self.slug = _norm_slug(self.slug)
        if not self.slug:
            raise ScaffoldError("slug is required")
        if not self.display_name:
            raise ScaffoldError("display_name is required")
        if self.kind not in VALID_KINDS:
            raise ScaffoldError(
                f"kind must be one of {VALID_KINDS}, got {self.kind!r}"
            )
        self.identity_mode = (self.identity_mode or "").strip().lower()
        if self.identity_mode not in VALID_IDENTITY_MODES:
            raise ScaffoldError(
                "identity_mode is REQUIRED and must be one of "
                f"{VALID_IDENTITY_MODES}, got {self.identity_mode!r}. "
                "Declare whose identity this integration acts under: "
                "personal (a specific human's credential; per-user vault "
                "only), org (one org credential; policy-gated + attributed), "
                "or split (both)."
            )
        if self.kind in API_KEY_KINDS and not self.auth_header_style:
            self.auth_header_style = "Bearer {key}"
        if self.kind == "oauth" and not self.refresh_endpoint:
            self.refresh_endpoint = self.token_endpoint

    # ----- derived names ---------------------------------------------------

    @property
    def class_stem(self) -> str:
        """PascalCase stem used for the wrapper's exception/config/client.

        ``foo_bar`` -> ``FooBar``.
        """
        return "".join(p.capitalize() for p in self.slug.split("_") if p)

    @property
    def is_api_key(self) -> bool:
        return self.kind in API_KEY_KINDS

    @property
    def is_browser(self) -> bool:
        return self.kind in BROWSER_KINDS

    @property
    def registry_kind(self) -> str:
        """The ``kind`` written into the Integration row. "bearer" collapses
        to "api_key" — the registry only knows oauth/api_key/service_account
        (+ browser_session), and bearer is an api_key with a Bearer header."""
        return "api_key" if self.kind == "bearer" else self.kind


def _norm_slug(name: str) -> str:
    """Lowercase, underscore-separated, alnum+underscore only."""
    s = (name or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    return s


def slug_from_display_name(display_name: str) -> str:
    return _norm_slug(display_name)


# ---------------------------------------------------------------------------
# (a) Wrapper module
# ---------------------------------------------------------------------------


def _render_auth_header_expr(auth_header_style: str) -> str:
    """Turn an auth-header-style template into a Python expression string that,
    given a local variable ``key``, produces the header value.

    Supported forms:
      - "Bearer {key}"       -> f"Bearer {key}"
      - "{key}"              -> key                       (raw token)
      - "Basic {b64(key:)}"  -> "Basic " + base64(f"{key}:")   (Dropbox-Sign style)
      - "token {key}"        -> f"token {key}"            (generic prefix)
    """
    style = (auth_header_style or "").strip()
    if "{b64(key:)}" in style:
        prefix = style.replace("{b64(key:)}", "").strip()
        # base64 of "<key>:" — the HTTP-Basic-with-empty-password shape.
        return (
            f'"{prefix} " + base64.b64encode(f"{{key}}:".encode()).decode()'
        )
    if style == "{key}":
        return "key"
    # Generic "<prefix> {key}" (Bearer, token, etc). Use an f-string.
    return f'f"{style}"'


def render_wrapper(spec: IntegrationSpec) -> str:
    """Render the ``neo/domain/<slug>.py`` wrapper source."""
    if spec.is_browser:
        return render_browser_wrapper(spec)

    name = spec.class_stem
    auth_expr = _render_auth_header_expr(spec.auth_header_style)
    base_url = spec.api_base_url.rstrip("/")

    if spec.is_api_key:
        load_key = (
            "        api_key = data.get(\"api_key\") or data.get(\"token\") or \"\"\n"
            "        if not api_key:\n"
            f"            raise {name}Disabled(\n"
            f"                f\"{spec.slug}_token.json at {{TOKEN_FILE}} has no api_key field.\"\n"
            "            )\n"
        )
        cfg_fields = "    api_key: str\n    base_url: str\n"
        cfg_return = (
            "        return cls(\n"
            "            api_key=api_key,\n"
            "            base_url=base_url.rstrip(\"/\"),\n"
            "        )\n"
        )
        header_block = (
            "    def _headers(self) -> dict[str, str]:\n"
            "        key = self.cfg.api_key\n"
            f"        return {{\n"
            f"            \"Authorization\": {auth_expr},\n"
            "            \"Accept\": \"application/json\",\n"
            "            \"Content-Type\": \"application/json\",\n"
            "        }\n"
        )
        token_shape = (
            f"``{spec.slug}_token.json`` — ``{{\"api_key\": \"...\", "
            f"\"base_url\": \"{base_url}\"}}``."
        )
    else:  # oauth
        load_key = (
            "        access_token = data.get(\"access_token\") or data.get(\"token\") or \"\"\n"
            "        if not access_token:\n"
            f"            raise {name}Disabled(\n"
            f"                f\"{spec.slug}_token.json at {{TOKEN_FILE}} has no "
            "access_token field. Complete the OAuth flow first.\"\n"
            "            )\n"
        )
        cfg_fields = "    access_token: str\n    base_url: str\n"
        cfg_return = (
            "        return cls(\n"
            "            access_token=access_token,\n"
            "            base_url=base_url.rstrip(\"/\"),\n"
            "        )\n"
        )
        header_block = (
            "    def _headers(self) -> dict[str, str]:\n"
            "        return {\n"
            "            \"Authorization\": f\"Bearer {self.cfg.access_token}\",\n"
            "            \"Accept\": \"application/json\",\n"
            "            \"Content-Type\": \"application/json\",\n"
            "        }\n"
        )
        token_shape = (
            f"``{spec.slug}_token.json`` — the OAuth token blob "
            f"(``access_token`` + ``refresh_token`` + ``expires_at``)."
        )

    load_value_field = "access_token" if not spec.is_api_key else "api_key"

    return f'''"""{spec.display_name} API wrapper for Neo (auto-scaffolded).

Flag-gated like the other identity loaders in the credentials dir
(``clickup.py`` / ``brex.py`` / ``notion.py`` pattern):

  - ``{spec.slug}_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``{spec.class_stem}Disabled``.
  - {token_shape}

The credentials dir is ``paths.creds_dir()`` and
is overridable via the ``NEO_CREDS_DIR`` env var (the test
suite uses this to isolate from production paths).

PROVISIONING: this wrapper only READS the token + flag. Drop them via the
dashboard connect / rotate-key flow (or by terminal, done by a super admin) — never
from code.
"""
from __future__ import annotations

import base64  # noqa: F401  (used by Basic-auth header styles)
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from neo.core import net_reach


def _creds_dir() -> Path:
    """Credentials dir, honoring the test-only env override.

    Resolved per call (not cached) so a mid-test env override stays
    effective — same contract as integrations_registry.creds_dir().
    """
    return __import__("neo.core.paths", fromlist=["creds_dir"]).creds_dir()


# Bare filenames — resolved against _creds_dir() on every access so a
# mid-test env override stays effective. Do NOT hardcode the absolute path.
TOKEN_FILENAME = "{spec.slug}_token.json"
FLAG_FILENAME = "{spec.slug}_enabled.flag"
# Manifest the SECRET_CARD writer keeps: filenames it created from a card a
# HUMAN submitted in their authenticated browser. That submission IS the
# authorization — Neo can't write creds files itself, so a manifest entry
# proves human intent the same way a terminal-made flag does.
CARD_MANIFEST_FILENAME = ".card_written.json"


def _token_file() -> Path:
    return _creds_dir() / TOKEN_FILENAME


def _flag_file() -> Path:
    return _creds_dir() / FLAG_FILENAME


def _card_manifest() -> Path:
    return _creds_dir() / CARD_MANIFEST_FILENAME


def _card_provisioned(fname: str) -> bool:
    try:
        return fname in json.loads(_card_manifest().read_text())
    except Exception:  # noqa: BLE001 — missing/corrupt manifest -> not proven
        return False


# Back-compat module-level handles (resolved once at import). Prefer the
# _token_file()/_flag_file() callables inside logic so tests that flip the
# env var mid-run stay correct.
TOKEN_FILE = _token_file()
FLAG_FILE = _flag_file()

DEFAULT_BASE_URL = "{base_url}"


class {spec.class_stem}Disabled(RuntimeError):
    """Raised when ``{spec.slug}_enabled.flag`` is missing or token absent."""


class {spec.class_stem}AuthError(RuntimeError):
    """Raised on 401/403 from {spec.display_name}."""


@dataclass
class {spec.class_stem}Config:
{cfg_fields}
    @classmethod
    def load(cls, user: str | None = None) -> "{spec.class_stem}Config":
        """The one shared sign-in, for ``user`` (else the turn's person).
        Refused when its sharing rule says no, and when nobody is named."""
        from neo.core.connections import shared_file_denial
        denied = shared_file_denial("{spec.slug}", user)
        if denied:
            raise {spec.class_stem}Disabled(denied)
        flag = _flag_file()
        TOKEN_FILE = _token_file()
        # Authorized when EITHER the terminal-made flag exists OR the token was
        # provisioned through a human-submitted vault card (the card manifest
        # proves it). Adding a connection via the "+ Add connection" card flow
        # is the human act the flag used to represent — no terminal step needed.
        if not flag.exists() and not _card_provisioned(TOKEN_FILENAME):
            raise {spec.class_stem}Disabled(
                f"{spec.display_name} access is not authorized: no "
                f"{spec.slug}_enabled.flag at {{flag}} and {spec.slug}_token.json "
                f"wasn't provisioned via a vault card. Enter the credential "
                f"through Neo's connection card (or create the flag from "
                f"terminal)."
            )
        if not TOKEN_FILE.exists():
            raise {spec.class_stem}Disabled(
                f"{spec.slug}_token.json missing at {{TOKEN_FILE}} — token "
                f"not provisioned."
            )
        data = json.loads(TOKEN_FILE.read_text())
        base_url = data.get("base_url") or DEFAULT_BASE_URL
{load_key}{cfg_return}

class {spec.class_stem}Client:
    """Thin token/api-key HTTP client for {spec.display_name}."""

    def __init__(self, cfg: {spec.class_stem}Config | None = None, timeout: int = 30,
                 *, user: str | None = None):
        self.cfg = cfg or {spec.class_stem}Config.load(user)
        self.timeout = timeout

{header_block}
    def get(self, path: str, **params: Any) -> dict[str, Any]:
        """GET ``{{base_url}}{{path}}?<params>``. Returns parsed JSON."""
        qs = {{k: v for k, v in params.items() if v is not None}}
        url = f"{{self.cfg.base_url}}{{path}}"
        if qs:
            url = f"{{url}}?{{urllib.parse.urlencode(qs)}}"
        req = urllib.request.Request(url, headers=self._headers())
        return self._send(req, path)

    def post(self, path: str, json: dict[str, Any] | None = None) -> dict[str, Any]:
        """POST ``{{base_url}}{{path}}`` with a JSON body. Returns parsed JSON."""
        import json as _json
        url = f"{{self.cfg.base_url}}{{path}}"
        data = _json.dumps(json).encode() if json is not None else None
        req = urllib.request.Request(
            url, data=data, headers=self._headers(), method="POST",
        )
        return self._send(req, path)

    def _send(self, req: "urllib.request.Request", path: str) -> dict[str, Any]:
        try:
            with net_reach.urlopen(req, timeout=self.timeout) as r:
                body = r.read().decode()
                return json.loads(body) if body else {{}}
        except urllib.error.HTTPError as e:
            body = e.read().decode()[:500]
            if e.code in (401, 403):
                raise {spec.class_stem}AuthError(
                    f"{spec.display_name} {{e.code}} on {{path}}: {{body}} — "
                    f"token may be expired or scoped too narrowly"
                )
            raise


def _main() -> int:
    """python3 -m neo.domain.{spec.slug} — verifies the token loads."""
    from neo.core.connections import command_line_person
    cfg = {spec.class_stem}Config.load(command_line_person())
    print(f"OK: {spec.display_name} config loaded (base_url={{cfg.base_url}})")
    print(f"    token value present: {{bool(cfg.{load_value_field})}}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
'''


def render_browser_wrapper(spec: IntegrationSpec) -> str:
    """Render a Playwright browser-automation skeleton for a browser_session
    integration.

    Unlike the HTTP wrappers there is NO API to hit — access is a logged-in
    browser session captured once into ``<slug>_session.json`` (Playwright
    storage-state), flag-gated by ``<slug>_enabled.flag``. The generated
    module gives you: the flag-gate + session loader, a headed
    ``capture_session()`` you run ONCE locally to log in, a launch context
    manager, and DRAFT-FIRST stubs (a read ``search`` + a ``draft_*`` that
    returns a dict + a ``commit_*`` gated behind ``confirm=True``). Fill in
    the selectors for your target site.
    """
    name = spec.class_stem
    return f'''"""{spec.display_name} browser-automation wrapper for Neo (auto-scaffolded).

There is NO REST API here — this integration drives a LOGGED-IN BROWSER
SESSION via Playwright. Access is gated exactly like the other wrappers:

  - ``{spec.slug}_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``{name}Disabled``.
  - ``{spec.slug}_session.json`` — a Playwright storage-state blob (cookies +
    localStorage) captured ONCE by logging in via ``capture_session()``.

DRAFT-FIRST DISCIPLINE (do not remove): read/search is free, but anything
that POSTS, MESSAGES, or otherwise mutates state on the target site must be a
``draft_*`` (returns a dict, no browser action) that a human approves before
a ``commit_*`` (gated behind ``confirm=True``) runs it. No bulk actions;
``_human_pause()`` between steps to stay human-paced.

PROVISIONING: run ``python3 -m neo.domain.{spec.slug} capture`` on a machine
WITH A DISPLAY, log in when the window opens, and it saves the session +
flag. This wrapper otherwise only READS them.
"""
from __future__ import annotations

import json
import os
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from neo.domain import browser_door


def _creds_dir() -> Path:
    return __import__("neo.core.paths", fromlist=["creds_dir"]).creds_dir()


SESSION_FILENAME = "{spec.slug}_session.json"
FLAG_FILENAME = "{spec.slug}_enabled.flag"


def _session_file() -> Path:
    return _creds_dir() / SESSION_FILENAME


def _flag_file() -> Path:
    return _creds_dir() / FLAG_FILENAME


class {name}Disabled(RuntimeError):
    """Raised when the flag is missing or no session has been captured."""


class {name}NotInstalled(RuntimeError):
    """Raised when Playwright (or its browser) isn't installed in the venv."""


@dataclass
class {name}Config:
    session_file: str

    @classmethod
    def load(cls, user: str | None = None) -> "{name}Config":
        """The one shared sign-in, for ``user`` (else the turn's person).
        Refused when its sharing rule says no, and when nobody is named."""
        from neo.core.connections import shared_file_denial
        denied = shared_file_denial("{spec.slug}", user)
        if denied:
            raise {name}Disabled(denied)
        flag = _flag_file()
        session = _session_file()
        if not flag.exists():
            raise {name}Disabled(
                f"{spec.slug}_enabled.flag missing at {{flag}} — "
                f"{spec.display_name} access is not authorized. Capture a "
                f"session first (python3 -m neo.domain.{spec.slug} capture)."
            )
        if not session.exists():
            raise {name}Disabled(
                f"{spec.slug}_session.json missing at {{session}} — no "
                f"logged-in session captured yet."
            )
        return cls(session_file=str(session))


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright  # noqa: WPS433
    except ImportError as e:
        raise {name}NotInstalled(
            "Playwright isn't installed in Neo's venv. Install it "
            "locally (NOT auto-installed — it downloads a browser): "
            "{_venv_cmd("pip")} install playwright && "
            "{_venv_cmd("playwright")} install chromium"
        ) from e
    return sync_playwright


class {name}Client:
    """Playwright client backed by the captured session. Use as a context
    manager so the browser is always closed::

        with {name}Client() as c:
            hits = c.search("dining table")
    """

    def __init__(self, cfg: {name}Config | None = None, headless: bool = True,
                 *, user: str | None = None):
        self.cfg = cfg or {name}Config.load(user)
        self.headless = headless
        self._pw = None
        self._browser = None
        self._context = None
        self.page = None

    def __enter__(self) -> "{name}Client":
        sync_playwright = _require_playwright()
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(**browser_door.launch(headless=self.headless))
        self._context = self._browser.new_context(storage_state=self.cfg.session_file)
        self.page = self._context.new_page()
        return self

    def __exit__(self, *exc: Any) -> None:
        for closer in (self._context, self._browser):
            try:
                if closer:
                    closer.close()
            except Exception:
                pass
        if self._pw:
            try:
                self._pw.stop()
            except Exception:
                pass

    @staticmethod
    def _human_pause(lo: float = 0.8, hi: float = 2.4) -> None:
        """Sleep a randomized human-like interval between actions."""
        time.sleep(random.uniform(lo, hi))

    # ----- READ (free) -----------------------------------------------------

    def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Read-only search. TODO: navigate + scrape result cards for
        {spec.display_name}. Returns a list of result dicts."""
        raise NotImplementedError("implement search() selectors for {spec.display_name}")

    # ----- DRAFT (no browser action) --------------------------------------

    def draft_action(self, **fields: Any) -> dict[str, Any]:
        """Build a draft dict a human approves before commit_action runs it.
        Pure — touches no browser, sends nothing."""
        return {{"kind": "{spec.slug}_action", "status": "draft", **fields}}

    # ----- COMMIT (gated) --------------------------------------------------

    def commit_action(self, draft: dict[str, Any], confirm: bool = False) -> dict[str, Any]:
        """Execute an approved draft against {spec.display_name}. Refuses
        unless ``confirm=True`` — Neo must never call this on its own."""
        if not confirm:
            raise {name}Disabled(
                "commit_action requires confirm=True — this mutates "
                "{spec.display_name}; a human must approve the draft first."
            )
        raise NotImplementedError("implement commit_action() for {spec.display_name}")


def capture_session(headless: bool = False) -> str:
    """Open a browser, let the human log in, then save the storage-state +
    flag so the wrapper can reuse the session. RUN THIS LOCALLY (needs a
    display). Writes to the creds dir — the ONE provisioning step."""
    sync_playwright = _require_playwright()
    session = _session_file()
    session.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        context = browser.new_context()
        page = context.new_page()
        print("Log in to {spec.display_name} in the window, then press Enter here...")
        input()
        context.storage_state(path=str(session))
        browser.close()
    _flag_file().write_text("")
    return str(session)


def _main(argv: list[str] | None = None) -> int:
    import sys
    args = argv if argv is not None else sys.argv[1:]
    if args and args[0] == "capture":
        path = capture_session()
        print(f"OK: saved session to {{path}} and created the enable flag.")
        return 0
    from neo.core.connections import command_line_person
    cfg = {name}Config.load(command_line_person())
    print(f"OK: {spec.display_name} session loaded ({{cfg.session_file}})")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
'''


# ---------------------------------------------------------------------------
# (b) Registry splice
# ---------------------------------------------------------------------------


def _registry_has_slug(text: str, slug: str) -> bool:
    return bool(re.search(rf'slug\s*=\s*["\']{re.escape(slug)}["\']', text))


def _render_registry_row(spec: IntegrationSpec) -> str:
    """Render the ``Integration(...)`` block to splice into REGISTRY."""
    lines = [
        "    Integration(",
        f'        slug="{spec.slug}",',
        f'        display_name="{spec.display_name}",',
        f'        kind="{spec.registry_kind}",',
        f'        identity_mode="{spec.identity_mode}",',
        f'        category="{spec.category}",',
    ]
    if spec.icon:
        lines.append(f'        icon="{spec.icon}",')
    if spec.is_browser:
        # Browser sessions store a Playwright storage-state blob, not a token.
        lines.append(f'        token_file="{spec.slug}_session.json",')
        lines.append(f'        flag_file="{spec.slug}_enabled.flag",')
        lines.append(
            '        actions=("pause", "enable", "disconnect"),'
        )
        lines.append(
            f'        note="Logged-in browser session (Playwright). Capture it '
            f'once with: python3 -m neo.domain.{spec.slug} capture",'
        )
        lines.append("    ),")
        return "\n".join(lines) + "\n"
    lines.append(f'        token_file="{spec.slug}_token.json",')
    lines.append(f'        flag_file="{spec.slug}_enabled.flag",')
    if spec.is_api_key:
        lines.append(f"        validate_fn=_validate_{spec.slug},")
        lines.append(
            '        actions=("rotate_key", "pause", "enable", "disconnect"),'
        )
        if spec.key_help:
            lines.append(f'        key_help={_pyrepr(spec.key_help)},')
        if spec.key_url:
            lines.append(f'        key_url="{spec.key_url}",')
    else:  # oauth
        lines.append(
            f'        oauth_client_file="{spec.slug}_oauth_client.json",'
        )
        lines.append(f'        start_route="/auth/{spec.slug}/start",')
        lines.append(
            '        actions=("connect", "refresh", "pause", "enable", "disconnect"),'
        )
    lines.append("    ),")
    return "\n".join(lines) + "\n"


def _pyrepr(s: str) -> str:
    """A safe double-quoted Python string literal for a help blurb."""
    return json.dumps(s)


def _render_validator(spec: IntegrationSpec) -> str:
    """Render a ``_validate_<slug>(key)`` function mirroring _validate_hubspot."""
    endpoint = spec.api_base_url.rstrip("/") + (spec.validate_endpoint or "/")
    style = (spec.auth_header_style or "Bearer {key}").strip()
    if "{b64(key:)}" in style:
        prefix = style.replace("{b64(key:)}", "").strip()
        header_expr = (
            "    auth = base64.b64encode(f\"{key}:\".encode()).decode()\n"
            f"    headers = {{\"Authorization\": \"{prefix} \" + \"Basic \".replace(\"Basic \", \"\") + f\"{{auth}}\"}}\n"
        )
        # Simpler/cleaner: build the Basic header directly.
        header_line = (
            "    auth = base64.b64encode(f\"{key}:\".encode()).decode()\n"
            f'    headers = {{"Authorization": f"{prefix} {{auth}}"}}\n'
        )
    elif style == "{key}":
        header_line = '    headers = {"Authorization": key}\n'
    else:
        header_line = f'    headers = {{"Authorization": f"{style}"}}\n'

    return (
        f"def _validate_{spec.slug}(key: str) -> tuple[bool, str]:\n"
        f'    """Auto-scaffolded validator for {spec.display_name} — a GET to\n'
        f"    {endpoint} that returns 200 when the key is valid.\"\"\"\n"
        f"{header_line}"
        f'    status, body = _http_get_with_auth("{endpoint}", headers=headers)\n'
        f"    return (status == 200, _safe_error(status, body))\n"
    )


def _render_refresh_form(spec: IntegrationSpec) -> str:
    """Render a ``_<slug>_refresh_form(...)`` mirroring _notion_refresh_form."""
    endpoint = spec.refresh_endpoint or spec.token_endpoint or ""
    return (
        f"def _{spec.slug}_refresh_form(\n"
        "    integration: Integration, token: dict[str, Any], refresh_token: str,\n"
        ") -> tuple[str, dict[str, str], dict[str, str]]:\n"
        f'    """Auto-scaffolded OAuth refresh form for {spec.display_name}.\n'
        "    Basic-auth (client_id:client_secret) + form body, standard\n"
        '    refresh_token grant — same shape as _notion_refresh_form."""\n'
        "    cfg = _read_json(integration.oauth_client_path) or {}\n"
        f'    endpoint = cfg.get("token_endpoint") or "{endpoint}"\n'
        "    auth = base64.b64encode(\n"
        "        f\"{cfg.get('client_id','')}:{cfg.get('client_secret','')}\".encode()\n"
        "    ).decode()\n"
        "    form = {\n"
        '        "grant_type": "refresh_token",\n'
        '        "refresh_token": refresh_token,\n'
        "    }\n"
        '    headers = {"Authorization": f"Basic {auth}"}\n'
        "    return endpoint, form, headers\n"
    )


def splice_registry(text: str, spec: IntegrationSpec) -> tuple[str, bool]:
    """Return (new_text, changed). Idempotent: skips if slug already present.

    For api_key/bearer: inserts ``_validate_<slug>`` before the
    ``_safe_error`` helper and the row into REGISTRY.
    For oauth: inserts a slug branch into ``refresh_oauth_token`` + a
    ``_<slug>_refresh_form`` helper and the row into REGISTRY.
    """
    if _registry_has_slug(text, spec.slug):
        return text, False

    new_text = text

    # --- api_key/bearer: validator ----------------------------------------
    if spec.is_api_key:
        validator = _render_validator(spec)
        anchor = "def _safe_error(status: int, body: str) -> str:"
        if anchor not in new_text:
            raise ScaffoldError(
                "could not find _safe_error anchor to insert validator before"
            )
        new_text = new_text.replace(
            anchor, validator + "\n\n" + anchor, 1,
        )

    # --- oauth: refresh dispatch branch + form helper ---------------------
    if spec.kind == "oauth":
        # 1. dispatch branch inside refresh_oauth_token — insert before the
        #    trailing ``else:`` that raises "No refresh handler".
        dispatch_anchor = (
            '    else:\n'
            '        raise RefreshError(f"No refresh handler registered for {slug}")'
        )
        if dispatch_anchor not in new_text:
            raise ScaffoldError(
                "could not find refresh_oauth_token dispatch else-branch"
            )
        branch = (
            f'    elif slug == "{spec.slug}":\n'
            f"        endpoint, form, headers = _{spec.slug}_refresh_form(\n"
            "            integration, token, refresh_token,\n"
            "        )\n"
        )
        new_text = new_text.replace(
            dispatch_anchor, branch + dispatch_anchor, 1,
        )
        # 2. the _<slug>_refresh_form helper — insert right after
        #    _notion_refresh_form (find the end of that function by the next
        #    top-level ``# ---`` banner that follows it).
        form_helper = _render_refresh_form(spec)
        notion_marker = (
            "# ---------------------------------------------------------------------------\n"
            "# Action: api-key rotate (validate against provider, then write)"
        )
        if notion_marker in new_text:
            new_text = new_text.replace(
                notion_marker, form_helper + "\n\n" + notion_marker, 1,
            )
        else:
            raise ScaffoldError(
                "could not find anchor to insert oauth refresh form helper"
            )

    # --- the REGISTRY row -------------------------------------------------
    row = _render_registry_row(spec)
    # Insert before the closing ``]`` of the REGISTRY list. We locate the
    # ``REGISTRY: list[Integration] = [`` opener and match its closing
    # bracket at column 0 (``\n]``).
    open_marker = "REGISTRY: list[Integration] = ["
    open_idx = new_text.find(open_marker)
    if open_idx == -1:
        raise ScaffoldError("could not find REGISTRY opener")
    # The list closes at the first line that is exactly ``]`` after the opener.
    close_idx = new_text.find("\n]\n", open_idx)
    if close_idx == -1:
        raise ScaffoldError("could not find REGISTRY closing bracket")
    new_text = (
        new_text[: close_idx + 1]  # include the newline before ``]``
        + row
        + new_text[close_idx + 1:]
    )
    return new_text, True


# ---------------------------------------------------------------------------
# (c) Test stub
# ---------------------------------------------------------------------------


def render_test_stub(spec: IntegrationSpec) -> str:
    return f'''"""Auto-scaffolded contract test for the {spec.display_name} integration.

Pins:
  - the REGISTRY row exists with kind={spec.registry_kind!r}
  - the wrapper raises {spec.class_stem}Disabled when the flag is absent
    (using a tmp NEO_CREDS_DIR — never the real creds dir)
"""
from __future__ import annotations

import importlib

import pytest


@pytest.fixture
def creds(monkeypatch, tmp_path):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    return d


def test_registry_row_exists_with_kind(creds):
    from neo.core import integrations_registry as reg
    importlib.reload(reg)
    integ = reg.get_integration("{spec.slug}")
    assert integ is not None, "{spec.slug} missing from REGISTRY"
    assert integ.kind == "{spec.registry_kind}"


def test_wrapper_disabled_without_flag(creds):
    from neo.domain import {spec.slug} as wrapper
    importlib.reload(wrapper)
    from neo.core.connections import AUTOMATION_PRINCIPAL
    with pytest.raises(wrapper.{spec.class_stem}Disabled, match="authorized|flag"):
        wrapper.{spec.class_stem}Config.load(AUTOMATION_PRINCIPAL())


def test_wrapper_refuses_when_nobody_is_named(creds):
    from neo.domain import {spec.slug} as wrapper
    importlib.reload(wrapper)
    with pytest.raises(wrapper.{spec.class_stem}Disabled, match="saying who"):
        wrapper.{spec.class_stem}Config.load("")
'''


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def scaffold(
    spec: IntegrationSpec | dict[str, Any],
    *,
    overwrite: bool = False,
    registry_file: Path | None = None,
    wrapper_dir: Path | None = None,
    tests_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate the 3 pieces for ``spec``. Returns a summary dict.

    Idempotent: an existing wrapper/test file is skipped unless
    ``overwrite=True``; the registry splice is skipped if a row with the
    slug already exists. NEVER touches the credentials dir.
    """
    if isinstance(spec, dict):
        spec = IntegrationSpec(**spec)

    w_dir = wrapper_dir or WRAPPER_DIR
    reg_file = registry_file or REGISTRY_FILE
    t_dir = tests_dir or TESTS_DIR

    wrapper_path = w_dir / f"{spec.slug}.py"
    test_path = t_dir / f"test_{spec.slug}_integration.py"

    written: list[str] = []
    skipped: list[str] = []

    # (a) wrapper
    if wrapper_path.exists() and not overwrite:
        skipped.append(str(wrapper_path))
    else:
        wrapper_path.write_text(render_wrapper(spec))
        written.append(str(wrapper_path))

    # (b) registry splice
    reg_text = reg_file.read_text()
    new_reg, changed = splice_registry(reg_text, spec)
    if changed:
        reg_file.write_text(new_reg)
        written.append(f"{reg_file} (REGISTRY row + wiring)")
    else:
        skipped.append(f"{reg_file} (row for {spec.slug} already present)")

    # (c) test stub
    if test_path.exists() and not overwrite:
        skipped.append(str(test_path))
    else:
        test_path.write_text(render_test_stub(spec))
        written.append(str(test_path))

    return {
        "slug": spec.slug,
        "kind": spec.kind,
        "written": written,
        "skipped": skipped,
        "next_steps": _next_steps(spec),
    }


def _next_steps(spec: IntegrationSpec) -> list[str]:
    steps = [
        "RESTART the services (neo-sessions / neo-web / neo) so the new wrapper + "
        "registry row load — runtime code-gen can't hot-reload the "
        "Integration dataclass list.",
    ]
    if spec.is_api_key:
        steps.append(
            f"On /integrations, use 'Add key' on the {spec.display_name} card "
            f"(or drop {spec.slug}_token.json + {spec.slug}_enabled.flag by "
            "terminal). Rotating the key validates it and creates the flag."
        )
    else:
        steps.append(
            f"Wire the OAuth start/callback route at /auth/{spec.slug}/start, "
            f"then Connect from /integrations. Drop {spec.slug}_oauth_client.json "
            f"+ {spec.slug}_token.json + {spec.slug}_enabled.flag via that flow."
        )
    steps.append(
        f"Run: {_venv_cmd()} -m pytest "
        f"neo/tests/test_{spec.slug}_integration.py -q"
    )
    return steps


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m neo.core.scaffold_integration",
        description="Scaffold a new Neo integration (wrapper + registry row + test).",
    )
    p.add_argument("--from-json", help="Path to a JSON file with the spec fields.")
    p.add_argument("--slug")
    p.add_argument("--display-name")
    p.add_argument("--kind", choices=VALID_KINDS)
    p.add_argument(
        "--identity-mode", choices=VALID_IDENTITY_MODES, default="",
        help="REQUIRED: whose identity the integration acts under — "
             "personal | org | split.",
    )
    p.add_argument("--category", default="Other")
    p.add_argument("--icon", default="")
    p.add_argument("--api-base-url", default="")
    p.add_argument("--token-endpoint", default="")
    p.add_argument("--refresh-endpoint", default="")
    p.add_argument("--validate-endpoint", default="")
    p.add_argument("--auth-header-style", default="Bearer {key}")
    p.add_argument("--key-help", default="")
    p.add_argument("--key-url", default="")
    p.add_argument(
        "--overwrite", action="store_true",
        help="Overwrite an existing wrapper/test file (registry splice stays idempotent).",
    )
    return p


def _spec_from_args(args: argparse.Namespace) -> IntegrationSpec:
    if args.from_json:
        data = json.loads(Path(args.from_json).read_text())
        return IntegrationSpec(**data)
    if not args.slug or not args.display_name or not args.kind:
        raise ScaffoldError(
            "--slug, --display-name, and --kind are required "
            "(or use --from-json)"
        )
    return IntegrationSpec(
        slug=args.slug,
        display_name=args.display_name,
        kind=args.kind,
        identity_mode=args.identity_mode,
        category=args.category,
        icon=args.icon,
        api_base_url=args.api_base_url,
        token_endpoint=args.token_endpoint,
        refresh_endpoint=args.refresh_endpoint,
        validate_endpoint=args.validate_endpoint,
        auth_header_style=args.auth_header_style,
        key_help=args.key_help,
        key_url=args.key_url,
    )


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        spec = _spec_from_args(args)
        result = scaffold(spec, overwrite=args.overwrite)
    except ScaffoldError as e:
        print(f"scaffold error: {e}", file=sys.stderr)
        return 2

    print(f"Scaffolded integration: {result['slug']} (kind={result['kind']})")
    if result["written"]:
        print("\nFiles written / updated:")
        for w in result["written"]:
            print(f"  + {w}")
    if result["skipped"]:
        print("\nSkipped (already present — idempotent):")
        for s in result["skipped"]:
            print(f"  = {s}")
    print("\nNext steps:")
    for i, step in enumerate(result["next_steps"], 1):
        print(f"  {i}. {step}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
