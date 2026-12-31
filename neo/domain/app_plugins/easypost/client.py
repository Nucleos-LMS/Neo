"""EasyPost API wrapper for Neo (auto-scaffolded).

Flag-gated like the other identity loaders in the credentials dir
(``clickup.py`` / ``brex.py`` / ``notion.py`` pattern):

  - ``easypost_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``EasypostDisabled``.
  - ``easypost_token.json`` — ``{"api_key": "...", "base_url": "https://api.easypost.com/v2"}``.

The credentials dir is ``neo.core.paths.creds_dir()`` and
is overridable via the ``NEO_CREDS_DIR`` env var (the test
suite uses this to isolate from production paths).

PROVISIONING: this wrapper only READS the token + flag. Drop them via the
dashboard connect / rotate-key flow (or by terminal, done by Avery) — never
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
from neo.core.paths import creds_dir as _paths_creds_dir  # NEO_CREDS_DIR > NEO_DATA > config
from typing import Any

from neo.core import turn_api
from neo.core.env_guard import assert_can_send
from neo.core.service_api import ServiceApi, Session, own_address



def _creds_dir() -> Path:
    """Credentials dir, honoring the test-only env override.

    Resolved per call (not cached) so a mid-test env override stays
    effective — same contract as integrations_registry.creds_dir().
    """
    return _paths_creds_dir()


# Bare filenames — resolved against _creds_dir() on every access so a
# mid-test env override stays effective. Do NOT hardcode the absolute path.
TOKEN_FILENAME = "easypost_token.json"
FLAG_FILENAME = "easypost_enabled.flag"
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
from neo.core.paths import creds_dir_at_import as _creds_dir_at_import  # noqa: E402
TOKEN_FILE = _creds_dir_at_import() / TOKEN_FILENAME
FLAG_FILE = _creds_dir_at_import() / FLAG_FILENAME


def _resolve_user_token(
    user: str | None, account: str | None, default: Path,
) -> tuple[Path, Path]:
    """(token, flag) for the person this turn acts for — see clickup._resolve.

    Their own credential when they have connected one, the shared credential
    otherwise, so an org that has connected nothing per-person behaves
    exactly as before. The flag always sits beside its token.
    """
    from neo.core.connections import resolve_token_file
    tok = resolve_token_file(
        "easypost", user=user, account=account, default=default,
    ) or default
    return tok, tok.parent / "easypost_enabled.flag"


DEFAULT_BASE_URL = "https://api.easypost.com/v2"


class EasypostDisabled(RuntimeError):
    """Raised when ``easypost_enabled.flag`` is missing or token absent."""


class EasypostAuthError(RuntimeError):
    """Raised on 401/403 from EasyPost."""


@dataclass
class EasypostConfig:
    api_key: str
    base_url: str
    account: str | None = None      # only in a turn, where api_key is ""

    @classmethod
    def load(
        cls, *, user: str | None = None, account: str | None = None,
    ) -> "EasypostConfig":
        if turn_api.in_turn():
            return cls("", turn_api.need("easypost", account, EasypostDisabled)["base"], account)
        TOKEN_FILE, flag = _resolve_user_token(user, account, _token_file())
        # Authorized when EITHER the terminal-made flag exists OR the token was
        # provisioned through a human-submitted vault card (the card manifest
        # proves it). Adding a connection via the "+ Add connection" card flow
        # is the human act the flag used to represent — no terminal step needed.
        if not flag.exists() and not _card_provisioned(TOKEN_FILE.name):
            raise EasypostDisabled(
                f"EasyPost access is not authorized: no "
                f"easypost_enabled.flag at {flag} and easypost_token.json "
                f"wasn't provisioned via a vault card. Enter the credential "
                f"through Neo's connection card (or create the flag from "
                f"terminal)."
            )
        if not TOKEN_FILE.exists():
            raise EasypostDisabled(
                f"easypost_token.json missing at {TOKEN_FILE} — token "
                f"not provisioned."
            )
        data = json.loads(TOKEN_FILE.read_text())
        base_url = own_address(data.get("base_url"), DEFAULT_BASE_URL, "easypost.com", EasypostDisabled)
        api_key = data.get("api_key") or data.get("token") or ""
        if not api_key:
            raise EasypostDisabled(
                f"easypost_token.json at {TOKEN_FILE} has no api_key field."
            )
        return cls(
            api_key=api_key,
            base_url=base_url,
        )


class EasypostClient:
    """Thin token/api-key HTTP client for EasyPost."""

    def __init__(self, cfg: EasypostConfig | None = None, timeout: int = 30):
        self.cfg = cfg or EasypostConfig.load()
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        key = self.cfg.api_key
        return {
            "Authorization": "Basic " + base64.b64encode(f"{key}:".encode()).decode(),
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        """GET ``{base_url}{path}?<params>``. Returns parsed JSON."""
        qs = {k: v for k, v in params.items() if v is not None}
        if self._remote():
            return self._ask("GET", path, params=qs)
        url = f"{self.cfg.base_url}{path}"
        if qs:
            url = f"{url}?{urllib.parse.urlencode(qs)}"
        req = urllib.request.Request(url, headers=self._headers())
        return self._send(req, path)

    def post(self, path: str, json: dict[str, Any] | None = None) -> dict[str, Any]:
        """POST ``{base_url}{path}`` with a JSON body. Returns parsed JSON."""
        if self._remote():
            return self._ask("POST", path, json=json)
        import json as _json
        url = f"{self.cfg.base_url}{path}"
        data = _json.dumps(json).encode() if json is not None else None
        req = urllib.request.Request(
            url, data=data, headers=self._headers(), method="POST",
        )
        return self._send(req, path)

    def _remote(self) -> bool:
        return turn_api.in_turn() and not self.cfg.api_key

    def _ask(self, method: str, path: str, **kw: Any) -> dict[str, Any]:
        """In a turn: the service holds the key; a write asks the person."""
        try:
            return turn_api.fetch("easypost", method, path, account=self.cfg.account, **kw) or {}
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise EasypostAuthError(f"EasyPost {e.code} on {path}: {e.read().decode()[:500]}") from None
            raise

    def _send(self, req: "urllib.request.Request", path: str) -> dict[str, Any]:
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = r.read().decode()
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            body = e.read().decode()[:500]
            if e.code in (401, 403):
                raise EasypostAuthError(
                    f"EasyPost {e.code} on {path}: {body} — "
                    f"token may be expired or scoped too narrowly"
                )
            raise

    # -- Shipping surface -------------------------------------------------
    #
    # Thin wrappers over the EasyPost Address / Shipment / Rate objects.
    # A label buy costs money and produces an outward-facing shipment, so
    # buy_shipment() is NEVER called on Neo's own initiative — the flow is
    # quote() -> present rates to Avery -> Avery confirms a rate -> buy().

    def verify_address(
        self,
        *,
        name: str,
        street1: str,
        city: str,
        state: str,
        zip: str,
        street2: str | None = None,
        country: str = "US",
        company: str | None = None,
        phone: str | None = None,
    ) -> dict[str, Any]:
        """Create + delivery-verify an address. Returns the Address object.

        Inspect ``["verifications"]["delivery"]["success"]`` (and its
        ``errors``) before shipping to it — do not ship to an address that
        fails verification without flagging it.
        """
        addr: dict[str, Any] = {
            "name": name,
            "street1": street1,
            "city": city,
            "state": state,
            "zip": zip,
            "country": country,
            "verify": ["delivery"],
        }
        if street2:
            addr["street2"] = street2
        if company:
            addr["company"] = company
        if phone:
            addr["phone"] = phone
        return self.post("/addresses", json={"address": addr})

    def quote(
        self,
        *,
        to_address: dict[str, Any],
        from_address: dict[str, Any],
        parcel: dict[str, Any],
    ) -> dict[str, Any]:
        """Create a Shipment and return it WITH its ``rates`` populated.

        ``to_address`` / ``from_address`` are address dicts (or ``{"id": ...}``
        referencing already-created/verified addresses). ``parcel`` is
        ``{"length": in, "width": in, "height": in, "weight": oz}``.
        No purchase happens here — this is the price-shopping step.
        """
        return self.post(
            "/shipments",
            json={
                "shipment": {
                    "to_address": to_address,
                    "from_address": from_address,
                    "parcel": parcel,
                }
            },
        )

    def buy_shipment(self, shipment_id: str, rate_id: str) -> dict[str, Any]:
        """Buy a specific rate on a shipment. IRREVERSIBLE + costs money.

        Only call after Avery has explicitly confirmed the carrier/service
        and price. Returns the bought Shipment, including
        ``["postage_label"]["label_url"]`` and ``["tracking_code"]``.
        """
        assert_can_send("easypost")
        return self.post(
            f"/shipments/{shipment_id}/buy",
            json={"rate": {"id": rate_id}},
        )

    def get_shipment(self, shipment_id: str) -> dict[str, Any]:
        return self.get(f"/shipments/{shipment_id}")


def _open(person: str, account: str | None) -> Session:
    cfg = EasypostConfig.load(user=person, account=account)
    headers = EasypostClient(cfg)._headers()
    return Session("EasyPost", cfg.base_url, headers, (cfg.api_key, headers["Authorization"][6:]))


#: What the service needs to know (neo/domain/app_sends.py).
SERVICE_API = ServiceApi(open=_open, gives_keys=r".*(api_keys|webhooks|/users)")


def cheapest_rate(shipment: dict[str, Any]) -> dict[str, Any] | None:
    """Return the lowest-cost rate dict from a shipment, or None if none."""
    rates = shipment.get("rates") or []
    if not rates:
        return None
    return min(rates, key=lambda r: float(r.get("rate", "inf")))


def _main() -> int:
    """python3 -m neo.domain.app_plugins.easypost — verifies the token loads."""
    cfg = EasypostConfig.load()
    print(f"OK: EasyPost config loaded (base_url={cfg.base_url})")
    print(f"    token value present: {bool(cfg.api_key)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
