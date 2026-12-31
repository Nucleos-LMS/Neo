"""Google Workspace Admin wrapper for Neo — user + license offboarding.

Rides the same secondary-Google-identity machinery as youtube.py:

  - ``google_admin_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``GoogleAdminDisabled``.
  - ``oauth_tokens_google_admin.json`` — OAuth token blob written by the
    connect flow at ``/auth/google/connect/google_admin``
    (``_persist_google_connect_token`` in neo/web/routes/auth.py). Must be
    consented by a Workspace SUPER-ADMIN; a non-admin grant produces tokens
    whose Admin SDK calls 403.

Scopes (see GOOGLE_CONNECT_TARGETS): admin.directory.user.READONLY +
apps.licensing. Directory writes (suspend / delete users) are deliberately
NOT in scope — this wrapper can enumerate users and add/remove LICENSES
only, which keeps the accounts alive (Cloud Identity) while freeing seats.

GUARDRAIL — every mutation is gated on ``confirm=True`` and is only ever run
after the human has approved the specific user list in chat. Neo never
removes a license on its own.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from neo.core.paths import creds_dir as _paths_creds_dir  # NEO_CREDS_DIR > NEO_DATA > config
from typing import Any


def _creds_dir() -> Path:
    return _paths_creds_dir()


TOKEN_FILENAME = "oauth_tokens_google_admin.json"
FLAG_FILENAME = "google_admin_enabled.flag"

# License Manager product ids (productId → human label).
PRODUCTS = {
    "Google-Apps": "Google Workspace",
    "Google-Vault": "Google Vault",
}

# Common Workspace skuIds → human labels (fallback: raw skuId).
SKU_NAMES = {
    "1010020027": "Business Starter",
    "1010020028": "Business Standard",
    "1010020025": "Business Plus",
    "1010020026": "Enterprise Standard",
    "1010020020": "Enterprise Plus",
    "1010060001": "Enterprise Essentials",
    "1010060003": "Enterprise Essentials Plus",
    "1010020030": "Frontline Starter",
    "Google-Apps-For-Business": "G Suite Basic",
    "Google-Apps-Unlimited": "G Suite Business",
    "Google-Apps-Lite": "G Suite Lite",
    "Google-Vault": "Google Vault",
    "Google-Vault-Former-Employee": "Google Vault Former Employee",
}


def _token_file() -> Path:
    return _creds_dir() / TOKEN_FILENAME


def _flag_file() -> Path:
    return _creds_dir() / FLAG_FILENAME


def _credential_paths(user: str | None = None) -> tuple[Path, Path]:
    """``(token, flag)`` for the person this call is for.

    It asks the same question as every other shared sign-in: their own one, or
    the organization's when its rule allows them. A refusal is raised, also
    when nobody is named.
    """
    from neo.core.connections import named_person, resolve_token_file
    token = resolve_token_file(
        "google_admin", user=named_person("google_admin", user), default=_token_file()) or _token_file()
    return token, token.parent / FLAG_FILENAME


class GoogleAdminDisabled(RuntimeError):
    """Raised when the flag is missing or the token isn't provisioned."""


class GoogleAdminError(RuntimeError):
    """Raised on an Admin SDK / License Manager API failure."""


class GoogleAdminAuthError(GoogleAdminError):
    """Raised when the token can't be refreshed / is unauthorized (401/403)."""


@dataclass
class GoogleAdminConfig:
    access_token: str
    refresh_token: str | None
    client_id: str | None
    client_secret: str | None
    token_uri: str
    scopes: list[str]
    expires_at: int | None
    account: str | None
    # The file this was read from; a renewed token goes back to the same one.
    path: Path | None = None

    @classmethod
    def load(cls, user: str | None = None) -> "GoogleAdminConfig":
        token_file, flag = _credential_paths(user)
        if not flag.exists():
            raise GoogleAdminDisabled(
                f"Google Workspace Admin access is not authorized: no "
                f"{FLAG_FILENAME} at {flag}. Connect it from the integrations "
                f"dashboard (/auth/google/connect/google_admin) with a "
                f"Workspace super-admin account."
            )
        if not token_file.exists():
            raise GoogleAdminDisabled(
                f"{TOKEN_FILENAME} missing at {token_file} — complete the "
                f"/auth/google/connect/google_admin flow."
            )
        try:
            data = json.loads(token_file.read_text())
        except (OSError, json.JSONDecodeError) as e:
            raise GoogleAdminDisabled(f"{TOKEN_FILENAME} unreadable: {e}") from e
        access_token = data.get("access_token") or data.get("token") or ""
        if not access_token and not data.get("refresh_token"):
            raise GoogleAdminDisabled(
                f"{TOKEN_FILENAME} has neither access_token nor refresh_token — "
                f"reconnect Google Workspace Admin to re-grant."
            )
        scope = data.get("scope") or data.get("scopes") or ""
        scopes = scope.split() if isinstance(scope, str) else list(scope)
        return cls(
            access_token=access_token,
            refresh_token=data.get("refresh_token"),
            client_id=data.get("client_id"),
            client_secret=data.get("client_secret"),
            token_uri=data.get("token_uri") or "https://oauth2.googleapis.com/token",
            scopes=scopes,
            expires_at=data.get("expires_at"),
            account=data.get("account"),
            path=token_file,
        )


class GoogleAdminClient:
    """Thin Admin SDK Directory (read-only) + License Manager client."""

    def __init__(self, cfg: GoogleAdminConfig | None = None, *, user: str | None = None):
        self.cfg = cfg or GoogleAdminConfig.load(user)
        self._directory = None
        self._licensing = None
        self._reports = None

    # ---- credentials / services ---------------------------------------
    def _credentials(self):
        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
        except ImportError as e:  # noqa: BLE001
            raise GoogleAdminError(
                "google-auth / google-api-python-client not installed in the "
                "Neo's venv"
            ) from e

        creds = Credentials(
            token=self.cfg.access_token or None,
            refresh_token=self.cfg.refresh_token,
            token_uri="https://oauth2.googleapis.com/token",    # never the stored one: the key goes there
            client_id=self.cfg.client_id,
            client_secret=self.cfg.client_secret,
            scopes=self.cfg.scopes or None,
        )
        now = int(time.time())
        stale = (not self.cfg.access_token) or (
            self.cfg.expires_at is not None and int(self.cfg.expires_at) <= now + 60
        )
        if stale and self.cfg.refresh_token:
            try:
                creds.refresh(Request())
            except Exception as e:  # noqa: BLE001
                raise GoogleAdminAuthError(
                    f"Google Workspace Admin token refresh failed: {e} — "
                    f"reconnect from the integrations dashboard"
                ) from e
            self._persist_refreshed(creds)
        return creds

    def _persist_refreshed(self, creds) -> None:
        path = self.cfg.path or _token_file()
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return
        data["access_token"] = creds.token
        if getattr(creds, "expiry", None) is not None:
            data["expires_at"] = int(creds.expiry.timestamp())
        data["issued_at"] = int(time.time())
        data.pop("last_refresh_error", None)
        try:
            from neo.core import integrations_registry as _reg  # type: ignore
            _reg._atomic_write_token(path, data)
        except Exception:  # noqa: BLE001 — fall back to a plain write
            try:
                path.write_text(json.dumps(data, indent=2))
            except OSError:
                pass

    def _build(self, api: str, version: str):
        try:
            from googleapiclient.discovery import build
        except ImportError as e:  # noqa: BLE001
            raise GoogleAdminError(
                "googleapiclient not installed in Neo's venv"
            ) from e
        return build(api, version, credentials=self._credentials(),
                     cache_discovery=False)

    def directory(self):
        if self._directory is None:
            self._directory = self._build("admin", "directory_v1")
        return self._directory

    def licensing(self):
        if self._licensing is None:
            self._licensing = self._build("licensing", "v1")
        return self._licensing

    def reports(self):
        if self._reports is None:
            self._reports = self._build("admin", "reports_v1")
        return self._reports

    @staticmethod
    def _raise_for(e, what: str):
        from googleapiclient.errors import HttpError
        if isinstance(e, HttpError) and e.resp.status in (401, 403):
            raise GoogleAdminAuthError(
                f"{what} unauthorized ({e.resp.status}): {e}. The connected "
                f"account may not be a Workspace super-admin."
            ) from e
        raise GoogleAdminError(f"{what} failed: {e}") from e

    # ---- reads ---------------------------------------------------------
    def list_users(self, show_deleted: bool = False) -> list[dict[str, Any]]:
        """All users in the Workspace domain (paginated), trimmed to the
        fields that matter for offboarding decisions."""
        from googleapiclient.errors import HttpError
        users: list[dict[str, Any]] = []
        token = None
        try:
            while True:
                resp = self.directory().users().list(
                    customer="my_customer", maxResults=500,
                    orderBy="email", pageToken=token,
                    showDeleted=str(show_deleted).lower(),
                ).execute()
                for u in resp.get("users", []):
                    users.append({
                        "id": u.get("id"),
                        "email": u.get("primaryEmail"),
                        "name": (u.get("name") or {}).get("fullName"),
                        "isAdmin": u.get("isAdmin", False),
                        "suspended": u.get("suspended", False),
                        "archived": u.get("archived", False),
                        "lastLoginTime": u.get("lastLoginTime"),
                        "orgUnitPath": u.get("orgUnitPath"),
                        "creationTime": u.get("creationTime"),
                    })
                token = resp.get("nextPageToken")
                if not token:
                    break
        except HttpError as e:
            self._raise_for(e, "users.list")
        return users

    def list_license_assignments(
        self, product_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Every license assignment for the given products (default: all in
        PRODUCTS). Returns {email, product_id, sku_id, sku_name} rows."""
        from googleapiclient.errors import HttpError
        rows: list[dict[str, Any]] = []
        # customerId accepts the primary domain name for this call.
        domain = (self.cfg.account or "").split("@")[-1] or "my_customer"
        for pid in product_ids or list(PRODUCTS):
            token = None
            try:
                while True:
                    resp = self.licensing().licenseAssignments().listForProduct(
                        productId=pid, customerId=domain,
                        maxResults=500, pageToken=token,
                    ).execute()
                    for item in resp.get("items", []):
                        sku = item.get("skuId", "")
                        rows.append({
                            "email": item.get("userId"),
                            "product_id": item.get("productId", pid),
                            "sku_id": sku,
                            "sku_name": SKU_NAMES.get(sku, sku),
                        })
                    token = resp.get("nextPageToken")
                    if not token:
                        break
            except HttpError as e:
                if e.resp.status == 404:
                    continue  # product not used by this customer
                self._raise_for(e, f"licenseAssignments.listForProduct({pid})")
        return rows

    # ---- mutations (confirm-gated) --------------------------------------
    def remove_license(
        self, email: str, product_id: str, sku_id: str, *, confirm: bool = False,
    ) -> dict[str, Any]:
        """Unassign one license from one user. The ACCOUNT SURVIVES — the user
        loses the Workspace services tied to that SKU (Gmail/Drive data on
        that SKU is eventually purged by Google, so preserve data first).

        Refuses without ``confirm=True``; callers only pass it after the
        human has approved this specific removal in chat.
        """
        if not confirm:
            raise GoogleAdminError(
                f"remove_license({email}, {sku_id}) requires confirm=True — "
                f"only after explicit human approval of this exact removal."
            )
        from googleapiclient.errors import HttpError
        try:
            self.licensing().licenseAssignments().delete(
                productId=product_id, skuId=sku_id, userId=email,
            ).execute()
        except HttpError as e:
            self._raise_for(e, f"licenseAssignments.delete({email}, {sku_id})")
        return {"email": email, "product_id": product_id, "sku_id": sku_id,
                "removed": True}
