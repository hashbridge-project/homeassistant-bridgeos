"""SCRAM-SHA-256 admin proof derivation for BridgeOS.

Pure standard-library implementation (``hashlib`` / ``hmac`` only) so it can be
unit-tested without Home Assistant or any third-party package installed. The
derivation matches the BridgeOS firmware and web client bit-for-bit:

    salted      = PBKDF2-HMAC-SHA256(password, salt, iterations, dklen=32)
    client_key  = HMAC-SHA256(salted, "BridgeOS Client Key")
    stored_key  = SHA256(client_key)
    sig         = HMAC-SHA256(stored_key, "<scheme>:<user>:<nonce>")
    proof       = client_key XOR sig        (sent as lowercase hex)

The plaintext password never leaves this module: only ``proof`` is transmitted.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass

from .const import AUTH_KDF, AUTH_SCHEME, CLIENT_KEY_LABEL, DEFAULT_USERNAME

_HEX32 = re.compile(r"^[a-f0-9]{32}$")
_HEX64 = re.compile(r"^[a-f0-9]{64}$")
_VIEWER_KEY = re.compile(r"^[a-f0-9]{64}$", re.IGNORECASE)

MAX_ITERATIONS = 1_000_000


class AuthContractError(ValueError):
    """The challenge document did not match the expected auth contract."""


@dataclass(frozen=True)
class Challenge:
    """A parsed and validated ``POST /v1/auth/challenge`` response."""

    scheme: str
    kdf: str
    user: str
    salt: str
    nonce: str
    challenge_id: str
    iterations: int

    @classmethod
    def from_dict(cls, data: dict, *, expected_scheme: str = AUTH_SCHEME,
                  expected_user: str = DEFAULT_USERNAME) -> "Challenge":
        """Validate a raw challenge document, mirroring the web client checks."""
        if not isinstance(data, dict):
            raise AuthContractError("challenge is not an object")
        scheme = data.get("scheme")
        user = data.get("user")
        salt = data.get("salt")
        nonce = data.get("nonce")
        challenge_id = data.get("challenge_id")
        iterations = data.get("iterations")
        if scheme != expected_scheme:
            raise AuthContractError("unexpected auth scheme")
        if data.get("kdf") != AUTH_KDF:
            raise AuthContractError("unexpected kdf")
        if user != expected_user:
            raise AuthContractError("unexpected challenge user")
        if not isinstance(salt, str) or not _HEX32.match(salt):
            raise AuthContractError("bad salt")
        if not isinstance(nonce, str) or not _HEX64.match(nonce):
            raise AuthContractError("bad nonce")
        if not isinstance(challenge_id, str) or not _HEX32.match(challenge_id):
            raise AuthContractError("bad challenge_id")
        if (not isinstance(iterations, int) or isinstance(iterations, bool)
                or iterations < 1 or iterations > MAX_ITERATIONS):
            raise AuthContractError("bad iteration count")
        return cls(scheme, AUTH_KDF, user, salt, nonce, challenge_id, iterations)


def derive_client_key(password: str, salt: bytes, iterations: int) -> bytes:
    """``HMAC-SHA256(PBKDF2(password, salt, iterations), "BridgeOS Client Key")``."""
    if not isinstance(password, str) or len(password) > 1024:
        raise AuthContractError("invalid password")
    if not (1 <= iterations <= MAX_ITERATIONS):
        raise AuthContractError("invalid iteration count")
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt,
                                 iterations, dklen=32)
    return hmac.new(salted, CLIENT_KEY_LABEL.encode("utf-8"),
                    hashlib.sha256).digest()


def compute_proof(password: str, challenge: Challenge) -> str:
    """Return the lowercase-hex client proof for ``challenge``."""
    client_key = derive_client_key(password, bytes.fromhex(challenge.salt),
                                    challenge.iterations)
    stored_key = hashlib.sha256(client_key).digest()
    msg = f"{challenge.scheme}:{challenge.user}:{challenge.nonce}".encode("utf-8")
    sig = hmac.new(stored_key, msg, hashlib.sha256).digest()
    proof = bytes(a ^ b for a, b in zip(client_key, sig))
    return proof.hex()


def build_verify_body(challenge: Challenge, proof_hex: str) -> dict:
    """The ``POST /v1/auth/verify`` body for a cookie session."""
    return {
        "challenge_id": challenge.challenge_id,
        "proof": proof_hex,
        "transport": "cookie",
    }


def is_valid_viewer_key(key: str) -> bool:
    """A viewer API key is exactly 64 hex characters."""
    return isinstance(key, str) and bool(_VIEWER_KEY.match(key.strip()))
