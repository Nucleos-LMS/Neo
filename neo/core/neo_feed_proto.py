"""Wire protocol shared by the update-feed publisher and its instances.

One place defines what an instance signs, so the server's verifier and the
client's signer cannot drift. Pure functions, no I/O, no DB.

Request auth (every feed call after redeem):
    X-Neo-Instance:  <instance_id>
    X-Neo-Timestamp: <unix seconds>   (accepted within ±SKEW_SECS)
    X-Neo-Nonce:     <16-64 hex chars, fresh per request>   (optional, see below)
    X-Neo-Signature: base64(ed25519_sign(canonical(method, path, ts, body, nonce)))
    canonical = "<METHOD>\\n<path>\\n<ts>\\n<sha256hex(body)>[\\n<nonce>]"

Replay: the publisher remembers every accepted (instance, nonce) — or, for a
nonce-less request from an older client, (instance, signature) — for the skew
window and refuses a second use (401 ``replayed``). The nonce is inside the
signature, so it cannot be swapped or stripped; it exists so two identical
requests in the same second (ed25519 is deterministic) stay distinct.

Redeem proves possession of the key it registers:
    proof = base64(ed25519_sign(b"neo-redeem\\n" + invite))
"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

SKEW_SECS = 300
HDR_INSTANCE = "X-Neo-Instance"
HDR_TS = "X-Neo-Timestamp"
HDR_SIG = "X-Neo-Signature"
HDR_NONCE = "X-Neo-Nonce"
NONCE_RE = re.compile(r"^[0-9a-f]{16,64}$")
HDR_POINTER_SIG = "X-Neo-Pointer-Signature"

CHANNELS = ("stable", "beta")
ARTIFACT_RE = re.compile(r"^neo-[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]+(\+local\.[0-9]+)?"
                         r"\.tar\.(zst|gz)(\.sig)?$")
INSTANCE_ID_RE = re.compile(r"^inst_[0-9a-f]{24}$")


def b64e(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def b64d(s: str) -> bytes:
    return base64.b64decode(s.encode("ascii"), validate=True)


def canonical(method: str, path: str, ts: str, body: bytes, nonce: str = "") -> bytes:
    parts = [method.upper(), path, str(ts), hashlib.sha256(body or b"").hexdigest()]
    if nonce:
        parts.append(nonce)
    return "\n".join(parts).encode("utf-8")


def redeem_message(invite: str, email: str = "") -> bytes:
    """What a code redeem's proof signs. With ``email`` the box also binds the
    admin address it will mail the setup link to (the feed's link relay only
    ever mails that address); without it, the original two-line form."""
    msg = b"neo-redeem\n" + invite.encode("utf-8")
    if email:
        msg += b"\n" + email.encode("utf-8")
    return msg


def redeem_email_message(email: str) -> bytes:
    """What an email redeem's proof signs: possession of the new key, bound to
    the address whose pending invite it claims."""
    return b"neo-redeem-email\n" + email.encode("utf-8")


def new_private_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def private_bytes(key: Ed25519PrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption())


def load_private(raw: bytes) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(raw)


def public_b64(key: Ed25519PrivateKey) -> str:
    return b64e(key.public_key().public_bytes(serialization.Encoding.Raw,
                                              serialization.PublicFormat.Raw))


def parse_public(pub_b64: str) -> Ed25519PublicKey:
    raw = b64d(pub_b64)
    if len(raw) != 32:
        raise ValueError("ed25519 public key must be 32 bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


def sign(key: Ed25519PrivateKey, msg: bytes) -> str:
    return b64e(key.sign(msg))


def verify(pub_b64: str, msg: bytes, sig_b64: str) -> bool:
    try:
        parse_public(pub_b64).verify(b64d(sig_b64), msg)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False
    except Exception:  # noqa: BLE001 — binascii errors etc. are just "invalid"
        return False


def new_nonce() -> str:
    return secrets.token_hex(16)


def sign_request(key: Ed25519PrivateKey, instance_id: str, method: str, path: str,
                 body: bytes, ts: int, nonce: str | None = None) -> dict[str, str]:
    """Signed headers. A fresh nonce is minted unless one is given; pass
    ``nonce=""`` to sign the legacy nonce-less form."""
    nonce = new_nonce() if nonce is None else nonce
    h = {HDR_INSTANCE: instance_id, HDR_TS: str(int(ts)),
         HDR_SIG: sign(key, canonical(method, path, str(int(ts)), body, nonce))}
    if nonce:
        h[HDR_NONCE] = nonce
    return h
