#!/usr/bin/env python3
"""Mint a signed `helix.invite-token/1` for local testing of the invite gate.

Token ISSUANCE for customers is OMO's job; this tool exists so a test (or a
loopback experiment) can mint a token from the company Ed25519 identity key and
reproduce the gate's proof. It stores nothing and publishes nothing.

    HELIX_IDENTITY_KEY=/etc/helix/identity/<company>.ed25519.key \
      python tools/mint_invite.py \
        --sid-id sid_eco-voice-reception \
        --card-id eco-voice-reception \
        --acting-hash sha256:<card acting_hash> \
        --ttl 300 [--token-id <id>] [--base64url]

The token JSON is printed to stdout. With ``--base64url`` the same JSON is
printed URL-safe encoded, ready for a caller link:

    https://<caller-page>/?npub=<npub>#invite=<base64url token>

The fragment form (``#invite=``) keeps the token out of Referer headers and
most server logs; ``?invite=`` is also accepted. Either way the token is
single-use and expires.

The key file must be mode 0600 (load_identity_key enforces it): a group- or
world-readable signing key is refused rather than used.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agent_voice import identity_binding as idb  # noqa: E402


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sid-id", required=True,
                    help="SID id the token is minted for (sid_<slug>)")
    ap.add_argument("--card-id", required=True,
                    help="CARD id the token is minted for")
    ap.add_argument("--acting-hash", required=True,
                    help="CARD acting_hash (sha256:<hex> or bare hex)")
    ap.add_argument("--identity-key",
                    default=os.environ.get(idb.IDENTITY_KEY_ENV, ""),
                    help="company Ed25519 key path (0600); default "
                         "HELIX_IDENTITY_KEY")
    ap.add_argument("--company", default=os.environ.get(idb.COMPANY_ENV, ""),
                    help="company slug for the default identity key path")
    ap.add_argument("--token-id", default=None,
                    help="token id (the replay-ledger key); default random")
    ap.add_argument("--purpose", default=idb.INVITE_PURPOSE_CALL,
                    help="signed purpose (only agent-voice-call is recognised)")
    ap.add_argument("--ttl", type=int, default=300,
                    help="seconds until expiry (default 300)")
    ap.add_argument("--expires", default=None,
                    help="expiry override: unix seconds or RFC 3339")
    ap.add_argument("--issued", default=None,
                    help="issued_at override: unix seconds or RFC 3339")
    ap.add_argument("--card-hash", default=None,
                    help="optional full card digest (bare hex or sha256:<hex>)")
    ap.add_argument("--base64url", action="store_true",
                    help="print the URL-safe token instead of JSON")
    args = ap.parse_args()

    try:
        key = idb.load_identity_key(args.identity_key or None,
                                    company=args.company or None)
    except idb.BindingError as e:
        print(f"identity key unusable: {e}", file=sys.stderr)
        return 2
    if key is None:
        print(f"no identity key: set {idb.IDENTITY_KEY_ENV} or --identity-key",
              file=sys.stderr)
        return 2

    try:
        token = idb.build_invite_token(
            token_id=args.token_id or secrets.token_hex(16),
            purpose=args.purpose,
            sid_id=args.sid_id,
            card_id=args.card_id,
            acting_hash=args.acting_hash,
            private_key=key,
            issued_at=(idb.parse_timestamp(args.issued, "issued_at")
                       if args.issued else None),
            expires_at=(idb.parse_timestamp(args.expires, "expires_at")
                        if args.expires else None),
            ttl_seconds=args.ttl,
            card_hash=args.card_hash)
    except idb.BindingError as e:
        print(f"cannot mint token: {e}", file=sys.stderr)
        return 2

    # Verify our own output before printing it, with the public half only:
    # a token the door would refuse is not a useful test vector.
    claims = idb.verify_invite_token(
        token, signer_pubkey_hex=idb.public_hex(key), now=token["issued_at"])
    raw = json.dumps(token, separators=(",", ":"), ensure_ascii=False).encode()
    print(f"# token_id={claims.token_id} sid={claims.sid_id} "
          f"card={claims.card_id} expires={claims.expires_at} "
          f"({idb.rfc3339(claims.expires_at)}) "
          f"signer={claims.signer_pubkey[:16]}... "
          f"body_sha256={idb.body_sha256(token)}", file=sys.stderr)
    print(_b64url(raw) if args.base64url else raw.decode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
