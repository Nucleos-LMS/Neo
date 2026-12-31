"""Claude seat tokens: one cleaning rule, one live check, one at-rest seal.

Every path that stores a seat token (the setup wizard, Settings > Claude seat,
anything else that calls ``Storage.set_seat_token``) goes through ``prepare``,
because ``set_seat_token`` calls it. Nothing else may decide what a valid
token looks like.

WHY (first real install). The person ran ``claude setup-token`` in
Terminal, which wrapped the 108-character token onto two lines; the browser
turned that newline into a SPACE, and the save path only stripped the ends.
The token was stored with a space at character 80 — and even without it,
Anthropic answered 401 "OAuth access token is invalid." The save said
"connected", and the person found out only when every thread failed
silently. So:

1. ``clean`` removes ALL whitespace anywhere in the token (spaces, tabs,
   CR/LF, NBSP, zero-width characters). A real token contains none, so this
   can only ever repair a paste, never damage a token.
2. ``check_shape`` requires ``sk-ant-oat01-`` + url-safe characters, and
   says plainly when what was pasted is an API key instead.
3. ``validate_live`` spends ONE minimal request (smallest Haiku, 1 output
   token) to ask Anthropic whether the token works. 401/403 refuses the
   save. A network error, timeout or 5xx saves anyway and says it could not
   be verified — an air-gapped or firewalled box must still be able to save.
   ``NEO_SEAT_VALIDATE=off`` turns the live check off.
4. ``seal`` / ``unseal`` encrypt the stored token with the credential
   vault's Fernet key (neo.core.vault), so ``user_seat_auth.token`` is
   ciphertext at rest. No new crypto: the vault's key and Fernet.

The token itself is never logged, echoed back, or put in an error message.
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import Callable, Optional

log = logging.getLogger("seat_token")

PREFIX = "sk-ant-oat01-"
_SHAPE = re.compile(r"^sk-ant-oat01-[A-Za-z0-9_-]+$")

# Whitespace a paste can carry that str.split() alone misses: zero-width
# space/joiners, word joiner, BOM. \s already covers NBSP and the Unicode
# space separators in Python 3.
_INVISIBLE = re.compile(r"[\s\u200b\u200c\u200d\u2060\ufeff]+")

REJECTED_MSG = ("Anthropic rejected this token (invalid or revoked). Run "
                "`claude setup-token` again and paste it on one line.")
UNVERIFIED_MSG = ("Saved, but it could not be verified with Anthropic right "
                  "now (no response). If turns fail, run `claude setup-token` "
                  "again and paste the new token here.")
API_KEY_MSG = ("That is an Anthropic API key, not a Claude seat token. A seat "
               "token comes from `claude setup-token` and starts with "
               "sk-ant-oat01-.")
SHAPE_MSG = ("That does not look like a Claude seat token. Run `claude "
             "setup-token` and paste the whole token (it starts with "
             "sk-ant-oat01-) on one line.")

VALIDATE_TIMEOUT = 8.0

# Outcomes of a live check.
OK = "ok"
REJECTED = "rejected"
UNVERIFIED = "unverified"
SKIPPED = "skipped"


class SeatTokenError(ValueError):
    """A token that must not be stored. ``str(e)`` is safe to show a person:
    it never contains the token."""


def clean(token: str | None) -> str:
    """The token with every whitespace / invisible character removed."""
    return _INVISIBLE.sub("", token or "")


def check_shape(token: str) -> None:
    """Raise SeatTokenError unless ``token`` (already cleaned) is a seat
    token. The API-key case gets its own message — it is the most common
    wrong paste and the fix is different."""
    if token.startswith("sk-ant-api"):
        raise SeatTokenError(API_KEY_MSG)
    if not _SHAPE.match(token):
        raise SeatTokenError(SHAPE_MSG)


def _validation_enabled() -> bool:
    return (os.environ.get("NEO_SEAT_VALIDATE") or "").strip().lower() not in (
        "off", "0", "false", "no")


def _validate_model() -> str:
    """The smallest model, via the one place model ids are chosen
    (intelligence.model_for; NEO_SEAT_VALIDATE_MODEL overrides). Routes are
    not consulted: a token save must not open the DB, and the check has to
    reach Anthropic, so a non-Claude answer falls back to the fast default."""
    from neo.core import intelligence
    m = intelligence.model_for("seat_validate", "fast", consult_routes=False)
    return m if m.startswith("claude") else intelligence.FAST_MODEL


def _http_post(url: str, headers: dict, body: bytes, timeout: float) -> int:
    """POST and return the HTTP status. Raises on transport failure."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return int(resp.status)
    except urllib.error.HTTPError as e:
        return int(e.code)


def validate_live(token: str, *, post: Callable[..., int] | None = None,
                  timeout: float = VALIDATE_TIMEOUT) -> str:
    """Ask Anthropic once whether this seat token works.

    Returns OK, REJECTED (401/403), UNVERIFIED (network error, timeout, 5xx,
    or any other status — fail open) or SKIPPED (NEO_SEAT_VALIDATE=off).
    ``post`` is injectable so tests never touch the network."""
    if not _validation_enabled():
        return SKIPPED
    post = post or _http_post
    # The endpoint lives INSIDE this function on purpose: it is the one call
    # the router does not decide, and the invariant test pins the exception
    # to this function, not to the file.
    url = "https://api.anthropic.com/v1/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    body = json.dumps({
        "model": _validate_model(), "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
    }).encode()
    try:
        status = int(post(url, headers, body, timeout))
    except Exception as e:  # noqa: BLE001 — transport failure = fail open
        log.warning("seat token check: no answer from Anthropic: %s",
                    type(e).__name__)
        return UNVERIFIED
    if status in (401, 403):
        return REJECTED
    if 200 <= status < 300:
        # THE ONE CALL THE ROUTER DOES NOT DECIDE: it tests a
        # CANDIDATE seat that is not stored yet, so there is no decision to
        # ask for — the credential under test IS the subject. It still goes
        # on THE ledger: one row, paid by the candidate seat, usage unseen
        # (unpriced — never $0). The token itself is never recorded.
        _record_validation_spend()
        return OK
    # 400 (e.g. a retired model id), 429 and 5xx all say nothing reliable
    # about the TOKEN. Save it and say it is unverified.
    log.warning("seat token check: Anthropic answered %s; saving unverified",
                status)
    return UNVERIFIED


def _record_validation_spend() -> None:
    try:
        from neo.core import spawn_options  # noqa: WPS433 — lazy
        spawn_options.record_api_spend(
            purpose="seat_validate", model=_validate_model(),
            engine="seat_validate", payer="seat:candidate", unpriced=True)
    except Exception:  # noqa: BLE001 — accounting never fails a save
        pass


Validator = Optional[Callable[[str], str]]


def prepare(token: str | None, *, validator: Validator = validate_live) -> tuple[str, str]:
    """Clean + shape-check + live-check one token. Returns
    ``(clean_token, outcome)``; raises SeatTokenError for a token that must
    not be stored. ``validator=None`` skips the live check (a caller that has
    already validated this exact token this request)."""
    tok = clean(token)
    if not tok:
        raise SeatTokenError("Paste the token from `claude setup-token`.")
    check_shape(tok)
    outcome = SKIPPED if validator is None else validator(tok)
    if outcome == REJECTED:
        raise SeatTokenError(REJECTED_MSG)
    return tok, outcome


def note_for(outcome: str) -> str | None:
    """What a UI should say after a successful save, or None."""
    return UNVERIFIED_MSG if outcome == UNVERIFIED else None


# --------------------------------------------------------------------------- #
# At rest                                                                      #
# --------------------------------------------------------------------------- #

SEALED_PREFIX = "fernet:v1:"


def is_sealed(stored: str | None) -> bool:
    return bool(stored) and str(stored).startswith(SEALED_PREFIX)


def _fernet():
    """The vault's Fernet, keyed by its master key — or None when no key is
    usable. Creates the key (0600) when the credentials directory exists but
    the key does not; never creates the directory and never writes the
    vault's enable flag (that authorises the VAULT UI, not this seal)."""
    try:
        from cryptography.fernet import Fernet
        from neo.core import vault
    except Exception:  # noqa: BLE001
        return None
    key = vault._key_file()
    try:
        if not key.exists():
            if not key.parent.is_dir():
                return None
            fd = os.open(str(key), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(Fernet.generate_key())
        return Fernet(key.read_bytes().strip())
    except FileExistsError:
        try:
            return Fernet(key.read_bytes().strip())
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001 — unreadable / malformed key
        return None


def seal(token: str) -> str:
    """Ciphertext for storage. Falls back to the plaintext token only when
    no vault key can be read or created — logged as an ERROR, and the next
    read re-seals it once a key is available."""
    f = _fernet()
    if f is None:
        log.error("seat token stored UNENCRYPTED: the vault master key is not "
                  "readable or creatable (vault.%s in the credentials dir)",
                  "vault_master.key")
        return token
    return SEALED_PREFIX + f.encrypt(token.encode()).decode()


def unseal(stored: str | None) -> str | None:
    """The plaintext token, or None when a sealed value cannot be decrypted
    (wrong/rotated key, corrupt row). Plaintext legacy rows pass through."""
    if not stored:
        return None
    if not is_sealed(stored):
        return stored
    f = _fernet()
    if f is None:
        return None
    try:
        return f.decrypt(stored[len(SEALED_PREFIX):].encode()).decode()
    except Exception:  # noqa: BLE001 — InvalidToken and friends
        return None
