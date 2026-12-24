"""Optional libsecp256k1 fast path for Nostr signing/ECDH.

minipae implements BIP-340 and NIP-44 in pure Python. That is correct but
costs ~300-650 ms per sign+warp on the shared VPS, and every call answer and
ICE decrypt ran it synchronously on the asyncio loop. When coincurve is
installed we swap the four curve primitives (pubkey derivation, Schnorr
sign/verify, ECDH conversation key) for libsecp256k1 equivalents. The wire
format is identical; the NIP-44 symmetric part still comes from minipae.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger(__name__)


def install() -> bool:
    if os.environ.get("AGENT_VOICE_FAST_CRYPTO", "1").strip().lower() in ("0", "false", "no"):
        return False
    try:
        import minipae
        from coincurve import PrivateKey, PublicKey, PublicKeyXOnly
    except Exception as e:
        log.info("fast nostr crypto unavailable, using minipae python: %s", e)
        return False
    if getattr(minipae, "_agent_voice_fast_crypto", False):
        return True

    def pubkey_from_secret(seckey: int) -> bytes:
        if not (1 <= seckey < minipae.N):
            raise ValueError("invalid secret key: must be in [1, n-1]")
        return PrivateKey(seckey.to_bytes(32, "big")).public_key.format(compressed=True)[1:]

    def schnorr_sign(msg: bytes, seckey: int, aux: bytes) -> bytes:
        if not (1 <= seckey < minipae.N):
            raise ValueError("invalid secret key: must be in [1, n-1]")
        return PrivateKey(seckey.to_bytes(32, "big")).sign_schnorr(msg, aux)

    def schnorr_verify(msg: bytes, pubkey: bytes, sig: bytes) -> bool:
        if len(pubkey) != 32 or len(sig) != 64:
            return False
        try:
            return PublicKeyXOnly(pubkey).verify(sig, msg)
        except Exception:
            return False

    def conversation_key(agent_seckey: bytes, owner_pubkey: bytes) -> bytes:
        if len(owner_pubkey) != 32:
            raise ValueError("invalid public key: not a valid curve point")
        try:
            # BIP-340 x-only pubkeys lift to even y.
            point = PublicKey(b"\x02" + owner_pubkey)
            shared = point.multiply(agent_seckey)
            x = shared.format(compressed=True)[1:]
        except Exception:
            raise ValueError("invalid public key: not a valid curve point")
        return minipae._hkdf_extract(x, b"nip44-v2")

    minipae.pubkey_from_secret = pubkey_from_secret
    minipae.schnorr_sign = schnorr_sign
    minipae.schnorr_verify = schnorr_verify
    minipae.conversation_key = conversation_key
    minipae._agent_voice_fast_crypto = True
    log.info("fast nostr crypto enabled (coincurve/libsecp256k1)")
    return True
