"""Brex API wrapper for Neo.

Flag-gated like the other identity loaders in
the credentials dir (``neo.core.paths.creds_dir()``):

  - ``brex_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``BrexDisabled``.
  - ``brex_token.json`` — ``{"api_key": "bxt_...", "base_url":
    "https://platform.brexapis.com", ...}``.

Public surface (intentionally small, mirrors what Claude reaches for via
Bash + scripts):

  - ``list_card_transactions(start, end)``  → list of card txn dicts
  - ``list_cash_transactions(start, end)``  → list of cash txn dicts (all accounts)
  - ``find_vendor(name, start, end)``       → vendor-name substring filter, both card+cash
  - ``BrexClient``                          → lower-level paginated GET helper

The Brex API returns ISO timestamps and minor-unit amounts (cents). We
don't transform them — Claude is better at presenting numbers than we
are at guessing format.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from neo.core import turn_api
from neo.core.service_api import ServiceApi, Session, own_address
from neo.core.paths import creds_dir as _neo_creds_dir  # instance layout
from neo.core.paths import creds_dir_at_import as _creds_dir_at_import  # import-time: logs, never raises
CREDS_DIR = _creds_dir_at_import()
TOKEN_FILE = CREDS_DIR / "brex_token.json"
FLAG_FILE = CREDS_DIR / "brex_enabled.flag"


def _resolve(user: str | None, account: str | None) -> tuple[Path, Path]:
    """(token, flag) for the person this turn acts for — see clickup._resolve.

    Returns their own credential when they have connected one, the shared
    credential otherwise, so an org that has connected nothing per-person
    behaves exactly as before. The flag always sits beside its token.
    """
    from neo.core.connections import resolve_token_file
    tok = resolve_token_file(
        "brex", user=user, account=account, default=TOKEN_FILE,
    ) or TOKEN_FILE
    return tok, tok.parent / FLAG_FILE.name


class BrexDisabled(RuntimeError):
    """Raised when the ``brex_enabled.flag`` is missing."""


class BrexAuthError(RuntimeError):
    """Raised on 401/403 from Brex."""


@dataclass
class BrexConfig:
    api_key: str
    base_url: str
    account: str | None = None      # only in a turn, where api_key is ""

    @classmethod
    def load(
        cls, *, user: str | None = None, account: str | None = None,
    ) -> "BrexConfig":
        if turn_api.in_turn():
            return cls("", turn_api.need("brex", account, BrexDisabled)["base"], account)
        token_file, flag_file = _resolve(user, account)
        if not flag_file.exists():
            raise BrexDisabled(
                f"brex_enabled.flag missing at {flag_file} — Brex access "
                f"is not authorized. Connect Brex on the integrations page "
                f"to use your own token."
            )
        if not token_file.exists():
            raise BrexDisabled(
                f"brex_token.json missing at {token_file} — token not "
                f"provisioned."
            )
        data = json.loads(token_file.read_text())
        api_key = data.get("api_key") or data.get("token") or ""
        if not api_key:
            raise BrexDisabled(
                f"brex_token.json at {token_file} has no api_key field."
            )
        base_url = own_address(data.get("base_url"), "https://platform.brexapis.com",
                               "brexapis.com", BrexDisabled)
        return cls(api_key=api_key, base_url=base_url)


class BrexClient:
    """Bearer-token HTTP client with cursor pagination."""

    def __init__(self, cfg: BrexConfig | None = None, timeout: int = 30,
                 *, user: str | None = None, account: str | None = None):
        self.cfg = cfg or BrexConfig.load(user=user, account=account)
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.cfg.api_key}",
            "Accept": "application/json",
        }

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        """GET ``{base_url}{path}?<params>``. Returns parsed JSON.

        Drops params with value ``None`` so callers can pass optional
        fields cleanly.
        """
        qs = {k: v for k, v in params.items() if v is not None}
        url = f"{self.cfg.base_url}{path}"
        if qs:
            url = f"{url}?{urllib.parse.urlencode(qs)}"
        try:
            if turn_api.in_turn() and not self.cfg.api_key:
                return turn_api.fetch("brex", "GET", path, params=qs, account=self.cfg.account) or {}
            req = urllib.request.Request(url, headers=self._headers())
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode()[:500]
            if e.code in (401, 403):
                raise BrexAuthError(
                    f"Brex {e.code} on {path}: {body} — token may be "
                    f"expired or scoped too narrowly"
                )
            raise

    def paginate(
        self, path: str, item_key: str = "items", limit: int = 100,
        max_pages: int = 200, **params: Any,
    ) -> Iterator[dict[str, Any]]:
        """Yield all items across cursor-paginated pages.

        ``max_pages`` is a safety cap; Brex card-transactions can return
        thousands of pages over a multi-year window. If you hit it,
        raise the limit explicitly — silently truncating data would be
        worse than an exception.
        """
        cursor = None
        seen_pages = 0
        while True:
            seen_pages += 1
            if seen_pages > max_pages:
                raise RuntimeError(
                    f"Brex {path} exceeded {max_pages} pages — bump "
                    f"max_pages explicitly if you really want it all"
                )
            page = self.get(path, cursor=cursor, limit=limit, **params)
            for item in page.get(item_key) or []:
                yield item
            cursor = page.get("next_cursor")
            if not cursor:
                return


# ---- What the service needs to know (neo/domain/app_sends.py) -----------------


def _open(person: str, account: str | None) -> Session:
    cfg = BrexConfig.load(user=person, account=account)
    return Session("Brex", cfg.base_url, BrexClient(cfg)._headers(), (cfg.api_key,))


SERVICE_API = ServiceApi(open=_open, gives_keys=r".*/(pan|webhooks)")


# ---- Convenience: transaction queries ---------------------------------------


def _date(d: str | datetime) -> str:
    """Normalize to ``YYYY-MM-DD`` — Brex v2 transaction endpoints
    accept date-only (not ISO-8601 timestamp). Accepts a datetime, an
    ISO-8601 string, or a bare ``YYYY-MM-DD``."""
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d")
    return (d or "").split("T")[0]


def list_card_transactions(
    start: str | datetime,
    end: str | datetime,
    *,
    client: BrexClient | None = None,
    max_pages: int = 500,
) -> list[dict[str, Any]]:
    """Pull primary-card transactions in ``[start, end]``.

    Brex's filter is ``start_date`` / ``end_date`` (inclusive on both
    ends; ``YYYY-MM-DD`` only). Returns every transaction across all
    pages — for a 3-year window this can be a few thousand rows.
    """
    c = client or BrexClient()
    return list(c.paginate(
        "/v2/transactions/card/primary",
        start_date=_date(start),
        end_date=_date(end),
        max_pages=max_pages,
    ))


def list_cash_accounts(client: BrexClient | None = None) -> list[dict[str, Any]]:
    """All cash accounts (checking + savings + sub-accounts)."""
    c = client or BrexClient()
    return list(c.paginate("/v2/accounts/cash"))


def list_cash_transactions(
    start: str | datetime,
    end: str | datetime,
    *,
    account_id: str | None = None,
    client: BrexClient | None = None,
    max_pages: int = 500,
) -> list[dict[str, Any]]:
    """Pull cash (ACH/wire/check) transactions in ``[start, end]``.

    Brex partitions cash transactions per account. If ``account_id`` is
    given, query only that account; otherwise iterate every cash
    account and merge results. Each returned row keeps its native
    Brex fields plus an injected ``_brex_account_id`` for traceability.
    """
    c = client or BrexClient()
    accounts = (
        [{"id": account_id}] if account_id else list_cash_accounts(client=c)
    )
    out: list[dict[str, Any]] = []
    for acc in accounts:
        acc_id = acc["id"]
        for tx in c.paginate(
            f"/v2/transactions/cash/{acc_id}",
            start_date=_date(start),
            end_date=_date(end),
            max_pages=max_pages,
        ):
            tx["_brex_account_id"] = acc_id
            out.append(tx)
    return out


def find_vendor(
    name_substring: str,
    start: str | datetime,
    end: str | datetime,
    *,
    client: BrexClient | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Return all card + cash transactions where the vendor/description
    contains ``name_substring`` (case-insensitive).

    The matching is client-side because Brex's v2 transaction endpoints
    don't expose a server-side vendor filter. For a 3-year window this
    means we paginate everything once, then filter — slow but
    deterministic. Cache the raw lists if calling multiple times.
    """
    needle = name_substring.lower()
    c = client or BrexClient()
    card_all = list_card_transactions(start, end, client=c)
    cash_all = list_cash_transactions(start, end, client=c)

    def card_matches(tx: dict) -> bool:
        for k in ("merchant", "description"):
            v = tx.get(k)
            if isinstance(v, dict):
                v = v.get("raw_descriptor") or v.get("name") or ""
            if needle in (v or "").lower():
                return True
        return False

    def cash_matches(tx: dict) -> bool:
        for k in ("description", "originator_information", "counterparty"):
            v = tx.get(k)
            if isinstance(v, dict):
                v = " ".join(str(x) for x in v.values() if x)
            if needle in (v or "").lower():
                return True
        return False

    return {
        "card": [tx for tx in card_all if card_matches(tx)],
        "cash": [tx for tx in cash_all if cash_matches(tx)],
    }


# ---- CLI smoke test ---------------------------------------------------------


def _main() -> int:
    """python3 -m neo.domain.app_plugins.brex  → verifies token + prints one card txn.

    Doesn't fetch a 3-year window — that's intentional: this is a
    sanity check, not the full reconciliation.
    """
    cfg = BrexConfig.load()
    c = BrexClient(cfg)
    me = c.get("/v2/users/me")
    print(f"OK as {me.get('first_name')} {me.get('last_name')} "
          f"<{me.get('email')}>  role={me.get('user_role')}")
    accts = list_cash_accounts(c)
    print(f"cash accounts: {len(accts)}")
    for a in accts:
        bal = a.get("current_balance") or {}
        amt = bal.get("amount", 0)
        cur = bal.get("currency", "USD")
        # Brex amounts are in minor units (cents for USD).
        formatted = f"${amt / 100:,.2f}" if cur == "USD" else f"{amt} {cur}"
        print(f"  - {a.get('name')}  status={a.get('status')}  "
              f"balance={formatted}")
    sample_page = c.get("/v2/transactions/card/primary", limit=1)
    sample = sample_page.get("items") or []
    print(f"sample card txn count={len(sample)}")
    if sample:
        tx = sample[0]
        m = tx.get("merchant") or {}
        amt = (tx.get("amount") or {}).get("amount", 0)
        cur = (tx.get("amount") or {}).get("currency", "USD")
        formatted = f"${amt / 100:,.2f}" if cur == "USD" else f"{amt} {cur}"
        print(f"  most recent: {tx.get('posted_at_date') or tx.get('posted_at')} "
              f"{formatted} @ {m.get('raw_descriptor') or '(no merchant)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
