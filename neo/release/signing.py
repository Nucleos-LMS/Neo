"""Ed25519 signing for Neo release artifacts and feed channel pointers.

ONE definition of "signed", shared by the builder (tools/neo_release.py), the
updater (B) and the feed (C), so the three can never drift on what the bytes
mean:

    message   = sha256(file bytes)  -- the raw 32-byte digest
    signature = Ed25519(private_key, message)
    .sig file = base64(signature) + "\\n"   (ASCII, one line)

Keys are PEM: private = PKCS8 (unencrypted, file mode 0600), public =
SubjectPublicKeyInfo. Instances pin the public key at $NEO_ETC/publisher.pub.

No DB, no network, no Neo imports: CI runs this exactly as a box does.
"""
from __future__ import annotations

import base64
import hashlib
import os
import stat
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

CHUNK = 1 << 20


class SigningError(Exception):
    """A key or signature problem the caller must refuse on."""


def sha256_file(path: str | os.PathLike) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- keys

def generate_keypair(out_dir: str | os.PathLike, name: str = "publisher") -> dict:
    """Write <name>.key (0600, never overwritten) and <name>.pub.

    Returns paths + the public key fingerprint. The private key is NEVER
    returned or printed.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    key_path = out / f"{name}.key"
    pub_path = out / f"{name}.pub"
    if key_path.exists() or pub_path.exists():
        raise SigningError(f"refusing to overwrite an existing key in {out}")
    priv = Ed25519PrivateKey.generate()
    pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    # O_EXCL + 0600 at creation: the key is never world-readable, not even
    # for the instant between write and chmod.
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, pem)
    finally:
        os.close(fd)
    os.chmod(key_path, 0o600)
    pub_pem = public_pem(priv.public_key())
    pub_path.write_bytes(pub_pem)
    os.chmod(pub_path, 0o644)
    return {"private_key": str(key_path), "public_key": str(pub_path),
            "fingerprint": fingerprint(pub_pem)}


def public_pem(pub: Ed25519PublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.PEM,
                            serialization.PublicFormat.SubjectPublicKeyInfo)


def fingerprint(pub_pem: bytes) -> str:
    """Short, printable id for a public key (sha256 of its raw bytes)."""
    pub = load_public_key_bytes(pub_pem)
    raw = pub.public_bytes(serialization.Encoding.Raw,
                           serialization.PublicFormat.Raw)
    return "ed25519:" + hashlib.sha256(raw).hexdigest()[:16]


def load_private_key(path: str | os.PathLike, *, check_mode: bool = True) -> Ed25519PrivateKey:
    p = Path(path)
    if not p.is_file():
        raise SigningError(f"signing key not found: {p}")
    if check_mode:
        mode = stat.S_IMODE(p.stat().st_mode)
        if mode & 0o077:
            raise SigningError(
                f"signing key {p} is mode {oct(mode)}; it must be 0600 "
                "(chmod 600 it) — a group/world-readable key is a leaked key")
    try:
        key = serialization.load_pem_private_key(p.read_bytes(), password=None)
    except Exception as exc:  # noqa: BLE001 — never echo key material
        raise SigningError(f"could not load signing key {p}: {type(exc).__name__}") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise SigningError(f"{p} is not an ed25519 private key")
    return key


def load_public_key_bytes(data: bytes) -> Ed25519PublicKey:
    try:
        key = serialization.load_pem_public_key(data)
    except Exception as exc:  # noqa: BLE001
        raise SigningError(f"could not load public key: {type(exc).__name__}") from None
    if not isinstance(key, Ed25519PublicKey):
        raise SigningError("public key is not ed25519")
    return key


def load_public_key(path: str | os.PathLike) -> Ed25519PublicKey:
    p = Path(path)
    if not p.is_file():
        raise SigningError(f"public key not found: {p}")
    return load_public_key_bytes(p.read_bytes())


# ---------------------------------------------------------------- sign / verify

def sign_digest(key: Ed25519PrivateKey, hex_digest: str) -> str:
    sig = key.sign(bytes.fromhex(hex_digest))
    return base64.b64encode(sig).decode("ascii")


def sign_file(key: Ed25519PrivateKey, path: str | os.PathLike,
              sig_path: str | os.PathLike | None = None) -> dict:
    """Sign a file; write <path>.sig. Returns {sha256, sig, sig_path}."""
    digest = sha256_file(path)
    sig = sign_digest(key, digest)
    sp = Path(sig_path) if sig_path else Path(str(path) + ".sig")
    sp.write_text(sig + "\n")
    return {"sha256": digest, "sig": sig, "sig_path": str(sp)}


def verify_digest(pub: Ed25519PublicKey, hex_digest: str, sig_b64: str) -> bool:
    try:
        pub.verify(base64.b64decode(sig_b64.strip(), validate=True),
                   bytes.fromhex(hex_digest))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def verify_file(pub: Ed25519PublicKey, path: str | os.PathLike,
                sig: str | None = None, sig_path: str | os.PathLike | None = None) -> bool:
    """True iff the signature (inline, or from <path>.sig) covers this file."""
    if sig is None:
        sp = Path(sig_path) if sig_path else Path(str(path) + ".sig")
        if not sp.is_file():
            return False
        sig = sp.read_text()
    return verify_digest(pub, sha256_file(path), sig)


def verify_bytes(pub: Ed25519PublicKey, data: bytes, sig_b64: str) -> bool:
    return verify_digest(pub, sha256_bytes(data), sig_b64)
