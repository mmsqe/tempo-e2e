"""T15's post-quantum key types: SLH-DSA-SHAKE-128s (TIP-1190, ``0x06``) and ML-DSA-65 (TIP-1193, ``0x0a``).
Each signs a role's 32-byte digest in FIPS pure mode with an empty context, wherever a classical key signs it."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

from dilithium_py.ml_dsa import ML_DSA_65
from eth_utils import to_checksum_address
from slhdsa import KeyPair, shake_128s


@dataclass(frozen=True)
class PqKey:
    prefix: bytes  # the signature type byte
    key_type: int  # its AccountKeychain SignatureType
    verify_gas: int
    domain: bytes  # of its address derivation
    public_key: bytes
    sign_digest: Callable[[bytes], bytes]

    @property
    def address(self) -> str:
        return to_checksum_address(hashlib.shake_256(self.domain + self.public_key).digest(32)[12:])

    def sign(self, digest: bytes) -> bytes:
        """``prefix || public key || signature``, the encoding every role takes."""
        return self.prefix + self.public_key + self.sign_digest(digest)


def slh_dsa_key() -> PqKey:
    pair = KeyPair.gen(shake_128s)
    return PqKey(b"\x06", 4, 128_000, b"tempo:slh-dsa:shake-128s:address:v1", pair.pub.digest(), pair.sign_pure)


def ml_dsa_key() -> PqKey:
    public, secret = ML_DSA_65.keygen()
    domain = b"tempo:ml-dsa-65:address:v1"
    return PqKey(b"\x0a", 5, 40_000, domain, public, lambda digest: ML_DSA_65.sign(secret, digest))
