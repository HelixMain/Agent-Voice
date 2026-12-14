"""CARD.md -> Nostr npub binding (GAP-2).

Proves that npub X represents the business in CARD.md Y.

The agent publishes a Nostr kind:0 metadata event whose content includes
the CARD.md's id + acting_hash (read from frontmatter — the compiler
computes it; we don't re-parse markdown). Verifiers fetch kind:0 and
check: this npub claims this card hash.

Since OMO contract `9cf5108` the kind:0 also carries the canonical signed
`record` (`helix.agent-identity-binding/1`, see `identity_binding.py`)
inside `content.agent_voice_binding.record`. The human fields stay for
readers that predate the contract; the record is what the mesh and telephone
doors can verify byte-for-byte, because a kind:0 event signature covers the
whole event and cannot be re-verified as an assertion about the triple.

CARD.md also gets a networks.voice entry (nostr-webrtc shape):
    networks:
      voice:
        protocol: nostr-webrtc
        public_key: <hex ed25519>
        relays: [wss://...]
        visibility: public
"""
from __future__ import annotations

import json
import logging

log = logging.getLogger(__name__)

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

try:
    import minipae
    HAS_MINIPAE = True
except ImportError:
    HAS_MINIPAE = False


def load_card_frontmatter(card_path: str) -> dict:
    """Parse the YAML frontmatter of a CARD.md file."""
    if not HAS_YAML:
        raise RuntimeError("pyyaml is required")
    with open(card_path) as f:
        text = f.read()
    if not text.startswith("---"):
        raise ValueError("CARD.md has no frontmatter")
    _, fm, _ = text.split("---", 2)
    return yaml.safe_load(fm)


def build_binding(card_path: str, npub: str, pubkey_hex: str,
                   relays: list[str], *, sid_id: str | None = None,
                   identity_key=None, issued_at: int | None = None,
                   expires_at: int | None = None,
                   card_hash: str | None = None) -> dict:
    """Create the binding content (not yet event-signed).

    Returns the kind:0 content dict. When `identity_key` (the company
    Ed25519 identity key, never the bundle key) and a SID id are available,
    the canonical signed `record` is added alongside the human fields.
    """
    fm = load_card_frontmatter(card_path)
    card_id = fm.get("id")
    acting_hash = fm.get("acting_hash")
    if not card_id or not acting_hash:
        raise ValueError("CARD.md frontmatter missing id or acting_hash")
    from .identity_binding import (BindingError, build_binding_record,
                                   normalize_acting_hash, normalize_card_hash,
                                   sid_id_from_card)
    bare_hash = normalize_acting_hash(acting_hash)   # D4: sha256: stays in CARD.md
    content = {
        "name": fm.get("title", card_id),
        "about": f"Sovereign voice agent for {card_id}. "
                 f"Verify: CARD.md acting_hash {bare_hash[:16]}...",
        "agent_voice_binding": {
            "card_id": card_id,
            "card_version": fm.get("version"),
            "acting_hash": bare_hash,
            "protocol": "nostr-webrtc",
            "npub": npub,
            "pubkey": pubkey_hex,
            "relays": relays,
        },
    }
    sid = sid_id or sid_id_from_card(fm)
    # Full card digest: `card_hash` on the card, or CARD.md's `hash:` (which
    # carries the sha256: prefix; stripped, contract D4). `card_id` keeps the
    # id, `card_hash` pins the exact bytes: one field never does both (D9).
    digest = card_hash or fm.get("card_hash") or fm.get("hash")
    try:
        digest = normalize_card_hash(digest) if digest else None
    except BindingError as e:
        log.warning("card digest unusable, publishing without card_hash: %s", e)
        digest = None
    if identity_key is not None and sid:
        record = build_binding_record(
            sid_id=sid, card_id=str(card_id), acting_hash=bare_hash,
            card_hash=digest,
            pubkey_value=npub, private_key=identity_key, door="browser",
            issued_at=issued_at, expires_at=expires_at,
            carrier={"kind": "nostr-kind0",
                     "ref": "kind:0 content.agent_voice_binding"})
        content["agent_voice_binding"]["record"] = record
        log.info("canonical binding record attached (sid %s, card %s, door browser)",
                 sid, card_id)
    elif sid is None:
        log.warning("no SID id for this card: the canonical binding record is "
                    "not published (set sid_id on the card or AGENT_VOICE_SID_ID)")
    else:
        log.info("no company identity key available: publishing the human "
                 "kind:0 only (set %s to publish the canonical record)",
                 "HELIX_IDENTITY_KEY")
    return content


def sign_binding(content: dict, seckey: bytes) -> dict:
    """Sign the binding as a Nostr kind:0 metadata event."""
    if not HAS_MINIPAE:
        raise RuntimeError("minipae is required")
    return minipae.sign_event(0, json.dumps(content), [], seckey)


async def publish_binding(event: dict, relays: list[str]) -> None:
    """Publish the signed kind:0 event to relays."""
    if not HAS_MINIPAE:
        raise RuntimeError("minipae is required")
    for relay in relays:
        try:
            ok = await minipae.publish(relay, event)
            log.info(f"binding published to {relay}: {ok.get('ok')}")
        except Exception as e:
            log.warning(f"publish to {relay} failed: {e}")


async def binding_state(npub_hex: str, expected_hash: str,
                        relays: list[str], *,
                        expected_card_id: str | None = None,
                        signer_pubkey_hex: str | None = None,
                        door: str = "browser") -> str:
    """What does this npub publish about its CARD, on any relay?

    Returns one of:

    - ``"verified"``     a canonical record verifies (pinned signer, card id
      and acting_hash cross-checked against the caller's own values)
    - ``"legacy"``       no record, but the pre-contract carrier names this
      acting_hash (interim: readable, weaker, refused when strict)
    - ``"mismatch"``     a claim names another CARD hash or card id (the npub
      says it acts for someone else: never a warning)
    - ``"invalid"``      a record is present but fails verification
      (signature, schema, expired, other door): corrupt or hostile
    - ``"unpinned"``     a record is present and the reader has no pinned
      signer key, so it cannot be checked: fail closed rather than fall back
    - ``"absent"``       relays answered, nothing published
    - ``"unreachable"``  no relay could be asked (offline, no AUTH, error)

    The distinction matters: only a *contradicting* claim is fail-closed on
    its own. ``verify_binding`` keeps its old boolean shape for callers that
    only want "is there a matching claim".
    """
    if not HAS_MINIPAE:
        raise RuntimeError("minipae is required")
    from .identity_binding import (BindingError, normalize_acting_hash,
                                   validate_record, verify_record)

    try:
        wanted = normalize_acting_hash(expected_hash)
    except BindingError:
        wanted = expected_hash  # legacy callers pass a raw hash; compare as-is

    answered = False
    mismatch = False
    legacy = False
    invalid: str | None = None
    unpinned = False

    for relay in relays:
        try:
            events = await minipae.query_authenticated(
                relay, [npub_hex], None, kinds=[0])
        except Exception as e:
            log.warning(f"verify via {relay} failed: {e}")
            continue
        answered = True
        for ev in events or []:
            if ev.get("pubkey") not in (None, npub_hex):
                continue  # relay handed us someone else's metadata
            try:
                content = json.loads(ev.get("content", "{}"))
            except json.JSONDecodeError:
                continue
            carrier_binding = content.get("agent_voice_binding")
            if not isinstance(carrier_binding, dict):
                continue

            record = carrier_binding.get("record")
            if isinstance(record, dict):
                if not signer_pubkey_hex:
                    try:
                        validate_record(record)
                    except BindingError as e:
                        invalid = e.code
                        continue
                    unpinned = True
                    continue
                record_card = expected_card_id or str(carrier_binding.get("card_id") or "")
                try:
                    verify_record(record, signer_pubkey_hex=signer_pubkey_hex,
                                  card_id=record_card, acting_hash=wanted,
                                  door=door)
                    log.info("canonical binding record verified via %s "
                             "(sid %s, card %s, door %s)", relay,
                             record.get("sid_id"), record.get("card_id"), door)
                    return "verified"
                except BindingError as e:
                    if e.code in ("acting_hash", "card_id"):
                        log.warning("binding on %s contradicts this card: %s",
                                    relay, e)
                        mismatch = True
                    else:
                        log.warning("binding record on %s is not verifiable: %s",
                                    relay, e)
                        invalid = e.code
                    continue

            # Pre-contract carrier: matches the acting hash, no record.
            carrier_hash = carrier_binding.get("acting_hash")
            if carrier_hash == wanted or carrier_hash == expected_hash:
                legacy = True
            elif carrier_hash:
                log.warning("binding on %s names acting_hash %s..., not ours",
                            relay, str(carrier_hash)[:16])
                mismatch = True

    if invalid is not None:
        return "invalid"
    if mismatch:
        return "mismatch"
    if legacy:
        return "legacy"
    if unpinned:
        return "unpinned"
    return "absent" if answered else "unreachable"


async def verify_binding(npub_hex: str, expected_hash: str,
                         relays: list[str], **kwargs) -> bool:
    """Fetch npub's kind:0 from relays; is there a matching claim?

    True for a verified canonical record or the pre-contract carrier. Use
    ``binding_state`` when the difference matters (it does for call
    admission: see docs/caller-authentication.md).
    """
    state = await binding_state(npub_hex, expected_hash, relays, **kwargs)
    return state in ("verified", "legacy")


def voice_network_entry(pubkey_hex: str, relays: list[str]) -> dict:
    """networks.voice entry for CARD.md (nostr-webrtc shape)."""
    return {
        "protocol": "nostr-webrtc",
        "public_key": pubkey_hex,
        "relays": relays,
        "visibility": "public",
    }
