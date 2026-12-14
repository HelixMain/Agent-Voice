# Canonical identity binding, browser door (contract D1 + D7)

**Takeaway:** the kind:0 metadata still carries the human fields, and now also
carries the canonical signed `record` (`helix.agent-identity-binding/1`) that
the mesh and telephone doors can verify byte-for-byte. Invite tokens
(`helix.invite-token/1`) are defined here and enforced at the browser door
when `AGENT_VOICE_REQUIRE_INVITE=1` (see `docs/invite-gate.md`).

Contract: OMO `agent-os/contracts/agent-identity-binding.{json,md}`, drafted
at `9cf5108` and amended at `f54d536` (integer unix timestamps, key object for
`signer_pubkey`, optional `card_hash`). This repo only reads that contract; it
is not edited from here.

## What is published

```
kind:0 content
├── name / about                     ← humans, unchanged
└── agent_voice_binding
    ├── card_id, card_version, protocol, npub, pubkey, relays   ← pre-contract, kept
    ├── acting_hash                  ← now bare hex (was sha256:...)
    └── record                       ← NEW: helix.agent-identity-binding/1
        {schema, sid_id, card_id, [card_hash], acting_hash,
         pubkey{alg,encoding,value}, door:"browser",
         issued_at, [expires_at],               ← integer unix seconds
         signer_pubkey{alg:"ed25519", encoding:"hex", value},
         signature,
         carrier{kind:"nostr-kind0", ref}}
```

Amended shape (contract `f54d536`, not negotiable per door):

- **timestamps are integers** (unix seconds). RFC 3339 admits offsets and
  fractional seconds, which two honest implementations canonicalise
  differently; an integer has exactly one spelling inside a signed body. A
  friendly date string is accepted only at the tool boundary
  (`--expires "2027-01-01T00:00:00Z"`), converted before signing.
- **`signer_pubkey` is a key object** `{alg:"ed25519", encoding:"hex", value}`
  like every other key, not a bare hex string.
- **`card_hash` is separate from `card_id`**: the id names the card, the
  digest pins its exact bytes (bare hex, `sha256:` stripped on read). One
  field never carries both.

A kind:0 event signature covers the whole event, so it can never be
re-verified as an assertion about `(sid_id, card_id, acting_hash)`. The
`record` has its own Ed25519 signature over exactly these bytes:

```python
body = json.dumps(record_without_signature_and_carrier,
                  sort_keys=True, separators=(",", ":"), ensure_ascii=False)
```

`carrier` sits outside the signature, so moving the record to another carrier
does not require re-signing an identity. Numbers/booleans keep one spelling by
design (no floats in the record).

## Which key signs it

The **company identity key**, `HELIX_IDENTITY_KEY` (default
`/etc/helix/identity/<company>.ed25519.key`, mode 0600). Never
`HELIX_BUNDLE_KEY`: bundle rotation must not invalidate live bindings, and a
binding leak must not hand over the publishing key. A key file readable by
group or others is refused (`identity_key_permissions`), not used.

The Nostr secp256k1 key stays the company's **channel** identity and appears
as `pubkey` (`secp256k1-xonly` + `bech32`, the npub). It does not sign the
record.

## Publishing it

```bash
HELIX_IDENTITY_KEY=/etc/helix/identity/<company>.ed25519.key \
AGENT_VOICE_SECKEY=<nostr 32-byte hex> \
AGENT_VOICE_SID_ID=sid_eco-voice-reception \
  ../../.venv/bin/python tools/publish_binding.py \
    --card /path/CARD.md --relays wss://relay.primal.net \
    [--expires "2027-01-01T00:00:00Z"] [--dry-run]
```

Without a company key or a SID id the tool publishes the human kind:0 only
and says which piece is missing; the endpoint logs the same thing at startup.
Nothing here is required to answer calls.

## Verification states (what the endpoint does with its own binding)

`card_binding.binding_state(..., expected_card_id=..., signer_pubkey_hex=...)`
returns one state, and verification also cross-checks `card_hash` when the
reader knows the card digest, and `caller_auth.verdict` turns it into the call rule:

| State | Meaning | Calls |
|---|---|---|
| `verified` | record verifies: pinned signer, card id and acting hash cross-checked, door `browser`, not expired | allowed, rule `binding_verified` |
| `legacy` | no record; only the pre-contract carrier matches | allowed, rule `legacy_binding` (refused when `AGENT_VOICE_REQUIRE_ACTING_HASH=1`) |
| `mismatch` | a claim names another acting hash or card id | refused `binding_mismatch`, startup exits 2 |
| `invalid` | record present but fails verification (signature, schema, expiry, door) | refused `binding_invalid`, startup exits 2 |
| `unpinned` | record present, reader has no pinned signer key | refused `binding_unpinned`, startup exits 2 |
| `absent` | relays answered, nothing published | `nostr_only` unless the hash is required |
| `unreachable` | no relay could be asked | as `absent`, louder |

The important line: a record that exists and does not verify is **never**
downgraded to the weaker pre-contract carrier.

## Two normalisations the contract requires (D4, D5)

- `acting_hash`: bare lowercase 64-hex in records and JSON; `sha256:` only in
  CARD.md frontmatter, stripped on read. Comparison happens on the bare form.
- `sid_id`: `sid_<slug>` (underscore). Older registries use
  `sid:<slug>`; that form is normalised at the boundary with a warning, and
  `strict=True` refuses it. Our own session-management doc used the colon
  form for the SID/card/version display string; the canonical record uses
  `sid_...` and the mapping is `sid:eco-voice` → `sid_eco-voice`.

## Invite tokens (`helix.invite-token/1`, D7)

Defined and tested here; enforced at the browser door by
`src/agent_voice/invite_gate.py` (see `docs/invite-gate.md`):

```
{schema:"helix.invite-token/1", token_id, purpose:"agent-voice-call",
 sid_id, card_id, acting_hash, issued_at, expires_at, signer_pubkey, signature}
```

- `purpose` is **inside** the signed body, so a binding signature cannot be
  replayed as an invite and an invite cannot be read as a binding (tested both
  ways).
- Signed by the same company identity key; expiry is mandatory (no
  "valid forever" invite); timestamps and the signer field follow the same
  amended shapes as a binding record.
- With `AGENT_VOICE_REQUIRE_INVITE=1`, a verified caller presenting no valid
  token gets no answer, media, session or binding row. Default is **off**
  until OMO issues tokens; the gate and its honest limits are in
  `docs/invite-gate.md`.

## Open items for Bino

1. Provision `HELIX_IDENTITY_KEY` per company (path + 0600) so records can
   actually be published; until then deployments stay in `legacy`.
2. Decide when `legacy` becomes refused by default (today it needs
   `AGENT_VOICE_REQUIRE_ACTING_HASH=1`); a phase-out date must be a recorded
   decision, not a silent default.
3. Invite issuance for customers and a revocation list: OMO's job. This repo
   only mints local test tokens (`tools/mint_invite.py`) and verifies at the
   door; replay is refused in-process only (no durable ledger yet).
4. Mesh and telephone doors need the same `record` published (their diffs
   D2/D3); this repo cannot check or change them.
