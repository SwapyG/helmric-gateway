"""Self-contained Ed25519 signing for the gateway — no backend dependency.

The customer's gateway signs its own records with its own key, generated on first
boot on THEIR machine. An auditor verifies with the public key alone; the gateway
operator (us) never holds the private key. Same sovereignty rule as the rest of
the product: your infrastructure, your keys.

Record signing is canonical-JSON over the decision facts, so a verifier can
rebuild the exact bytes from the ledger row and check the signature offline.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

_KEY_PATH = Path(os.environ.get(
    "HELMRIC_GATEWAY_KEY", os.path.expanduser("~/.helmric-gateway/signing.key")))

_private: Ed25519PrivateKey | None = None


def _load_or_create() -> Ed25519PrivateKey:
    global _private
    if _private is not None:
        return _private
    if _KEY_PATH.exists():
        _private = serialization.load_pem_private_key(_KEY_PATH.read_bytes(), password=None)
    else:
        _KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
        _private = Ed25519PrivateKey.generate()
        pem = _private.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        _KEY_PATH.write_bytes(pem)
        _KEY_PATH.chmod(0o600)
    return _private


def canonicalize(doc: dict) -> bytes:
    """Must stay byte-identical to the offline verifier's canonicalize()."""
    return json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8")


def sign_record(doc: dict) -> str:
    """Sign the canonical form of a record dict; returns hex signature."""
    return _load_or_create().sign(canonicalize(doc)).hex()


def public_key_hex() -> str:
    pub: Ed25519PublicKey = _load_or_create().public_key()
    return pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()


def verify_record(doc: dict, signature_hex: str, pubkey_hex: str) -> bool:
    """Offline check — used by tests and the standalone verifier."""
    try:
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex))
        pub.verify(bytes.fromhex(signature_hex), canonicalize(doc))
        return True
    except Exception:
        return False
