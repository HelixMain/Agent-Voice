#!/usr/bin/env python3
"""Publish the CARD binding as Nostr kind:0, with the canonical record (D1).

The human fields (`agent_voice_binding.card_id/acting_hash/npub/...`) stay as
they are for readers that predate OMO contract 9cf5108. Alongside them this
tool attaches the canonical signed `record` (`helix.agent-identity-binding/1`)
so the mesh and telephone doors can verify the same bytes.

    HELIX_IDENTITY_KEY=/etc/helix/identity/<company>.ed25519.key \
    AGENT_VOICE_SECKEY=<nostr 32-byte hex> \
    AGENT_VOICE_SID_ID=sid_eco-voice-reception \
      python tools/publish_binding.py --card CARD.md \
        --relays wss://relay.primal.net [--dry-run] [--expires 2027-01-01T00:00:00Z]

Nothing here is required to answer calls: a missing identity key or SID id
publishes the human kind:0 only and says so.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agent_voice import identity_binding as idb  # noqa: E402
from agent_voice.card_binding import (build_binding, load_card_frontmatter,  # noqa: E402
                                      publish_binding, sign_binding)


def _nostr_identity():
    from agent_phone import Identity
    raw = os.environ.get("AGENT_VOICE_SECKEY", "").strip()
    if not raw:
        state = Path(os.environ.get("AGENT_VOICE_STATE", "") or ".") / "seckey"
        if state.exists():
            raw = state.read_text().strip()
    if not raw:
        raise SystemExit("set AGENT_VOICE_SECKEY (or AGENT_VOICE_STATE with a "
                         "seckey file) to sign the kind:0 event")
    return Identity(bytes.fromhex(raw))


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--card", required=True, help="CARD.md with frontmatter")
    ap.add_argument("--relays", required=True,
                    help="comma-separated relay URLs to publish to")
    ap.add_argument("--sid-id", default=os.environ.get("AGENT_VOICE_SID_ID", ""),
                    help="SID id (sid_<slug>); colon form is normalised")
    ap.add_argument("--company", default=os.environ.get(idb.COMPANY_ENV, ""),
                    help="company slug for the default identity key path")
    ap.add_argument("--identity-key", default=os.environ.get(idb.IDENTITY_KEY_ENV, ""),
                    help="path to the company Ed25519 identity key (0600)")
    ap.add_argument("--expires", default=None,
                    help="optional expiry: unix seconds or RFC 3339 (converted "
                         "at this boundary; the record itself is integer seconds)")
    ap.add_argument("--issued", default=None,
                    help="optional issued_at override (unix seconds or RFC 3339)")
    ap.add_argument("--dry-run", action="store_true",
                    help="build and print, publish nothing")
    args = ap.parse_args()

    relays = [r.strip() for r in args.relays.split(",") if r.strip()]
    identity = _nostr_identity()

    company_key = None
    try:
        company_key = idb.load_identity_key(args.identity_key or None,
                                            company=args.company or None)
    except idb.BindingError as e:
        print(f"identity key unusable: {e}", file=sys.stderr)
        return 2

    sid_id = None
    if args.sid_id:
        try:
            sid_id = idb.normalize_sid_id(args.sid_id)
        except idb.BindingError as e:
            print(f"--sid-id unusable: {e}", file=sys.stderr)
            return 2
    else:
        sid_id = idb.sid_id_from_card(load_card_frontmatter(args.card))

    try:
        expires_at = idb.parse_timestamp(args.expires, "expires_at") if args.expires else None
        issued_at = idb.parse_timestamp(args.issued, "issued_at") if args.issued else None
    except idb.BindingError as e:
        print(f"timestamp unusable: {e}", file=sys.stderr)
        return 2
    content = build_binding(args.card, identity.npub, identity.pubkey_hex,
                            relays, sid_id=sid_id, identity_key=company_key,
                            issued_at=issued_at, expires_at=expires_at)
    record = content["agent_voice_binding"].get("record")
    if record is None:
        print("publishing the human kind:0 only: no canonical record "
              "(need a company identity key and a SID id)", file=sys.stderr)
    else:
        print(f"record: schema={record['schema']} sid={record['sid_id']} "
              f"card={record['card_id']} door={record['door']} "
              f"issued_at={record['issued_at']} "
              f"({idb.rfc3339(record['issued_at'])}) "
              f"card_hash={(record.get('card_hash') or '(none)')[:16]} "
              f"signer={record['signer_pubkey']['alg']}/"
              f"{record['signer_pubkey']['encoding']}:"
              f"{record['signer_pubkey']['value'][:16]}... "
              f"body_sha256={idb.body_sha256(record)}")

    event = sign_binding(content, identity.seckey)
    if args.dry_run:
        print(json.dumps({"content": content, "event_id": event.get("id")},
                         indent=2, ensure_ascii=False))
        return 0

    await publish_binding(event, relays)
    print(f"published kind:0 {event.get('id')} to {len(relays)} relay(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
