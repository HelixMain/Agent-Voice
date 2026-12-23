# Caller authentication (§7A) — agent-voice

**Takeaway:** a call now needs a cryptographically verified sender, that
same sender for every later signal on the call and on its session, and (where
the endpoint publishes one) a CARD binding that agrees with the loaded card.
Every doubt refuses with a code instead of silently proceeding.

## 1. Sender identity (cryptography, not claims)

`endpoint._handle_event` (`src/agent_voice/endpoint.py:470`) calls
`parse_signal_verified` before anything else. That walks the whole chain:

```
kind:1059 wrap  ──verify NIP-01 id + BIP-340 sig──▶  seal kind:13  ──verify sig──▶  rumor kind:14
      │                                                  │                              │
  throwaway key                                    SEAL SIGNER                     pubkey must equal
  (never the caller)                            = the caller identity                 the seal signer
```

Any failure (bad signature, not addressed to us, rumor author ≠ seal signer)
means no verified sender exists. The endpoint then:

- sends nothing (there is no key to encrypt a reply to),
- creates no peer connection, track, session or caller binding,
- counts the refusal under `unverified_sender`.

With `parse_signal_verified` unavailable (agent-phone too old) the endpoint
drops every event: fail closed, no guessing from the outer wrap key.

## 2. Call and session binding

The first verified offer owns the call id (`endpoint._handle_event`,
`callers` map). Every later signal must present the same pubkey:

| Signal | Different pubkey | No binding at all |
|---|---|---|
| answer | refused `wrong_sender` | refused `no_binding` |
| ICE | refused `wrong_sender`, candidate discarded | refused `no_binding` |
| hangup | refused `wrong_sender`, call stays up | refused `no_binding` |
| resume offer | refused `session_other_caller` | fresh session (no claim made) |

The session record keeps the binding (`SessionRecord.caller_pubkey`,
`caller_hex`, `identity_rule`), so a resume is judged against the session it
names, not just the current call. A refused resume is refused outright: it is
not downgraded into a new session for the stranger.

## 3. CARD identity binding

`card_binding.binding_state` answers one question about the endpoint's own
npub: *what does it publish about this CARD?* Four outcomes, deliberately
distinct:

| State | Meaning | Effect |
|---|---|---|
| `verified` | canonical record verifies (pinned signer, card id, acting hash, door) | calls allowed (`binding_verified`) |
| `legacy` | only the pre-contract carrier is published | allowed (`legacy_binding`); refused with `REQUIRE_ACTING_HASH=1` |
| `mismatch` | a claim names a **different** hash/card | refused `binding_mismatch`; startup exits 2 |
| `invalid` | record present and failing verification | refused `binding_invalid`; startup exits 2 |
| `unpinned` | record present, no pinned signer key here | refused `binding_unpinned`; startup exits 2 |
| `absent` | relays answered, nothing published | allowed, rule `nostr_only`, warning |
| `unreachable` | no relay could be asked | as `absent`, louder |

The canonical record and its bytes are described in
`docs/identity-binding.md` (OMO contract `9cf5108`).

A contradicting claim is fatal on its own. A missing claim is not, because
callers are still verified per signal; set `AGENT_VOICE_REQUIRE_ACTING_HASH=1`
to refuse that case too (`card_unbound` when the card has no hash,
`binding_unknown` when it cannot be checked).

The published shape is the one this repo already documents and publishes
(`agent_voice_binding.acting_hash` inside kind:0, see `card_binding.py`). If
Agent-Mesh or mesh-voice have diverged from that shape, it needs Bino's
decision: this repo did not inspect those repositories.

## 4. Refusal transport

A refusal is a HANGUP with `reason="refused:<code>"`. No new signal type, no
SDP, no session id, no card data. The browser caller maps the codes to plain
sentences and stops reconnecting (`caller/index.html`, `REFUSAL_TEXT`).
Refusals are also counted locally (`endpoint.refusal_counts`) and the last 50
kept in `endpoint.refusals` for inspection.

| Code | When |
|---|---|
| `unverified_sender` | wrap/seal signature, addressee or rumor author check failed |
| `wrong_sender` | answer/ICE/hangup/offer from a pubkey other than the bound caller |
| `no_binding` | signal for a call that never had a verified offer |
| `legacy_wrap` | one-layer wrap outside the migration window |
| `binding_mismatch` | published kind:0 names another CARD hash |
| `binding_invalid` | a canonical record fails signature/schema/expiry/door |
| `binding_unpinned` | a canonical record exists but no signer key is pinned |
| `card_unbound` | `REQUIRE_ACTING_HASH=1` and the card has no hash |
| `card_missing` | endpoint was constructed without a loaded CARD (defence in depth; startup already refuses missing CARD) |
| `binding_unknown` | `REQUIRE_ACTING_HASH=1` and the binding is absent/unreachable |
| `session_other_caller` | resume of a session by a different pubkey |

## 5. Environment

- `AGENT_VOICE_VERIFY_BINDING` — **default on**. `0/false/no/off` disables the
  kind:0 check and is accepted only when every relay is loopback
  (`127.0.0.1`, `localhost`, `::1`) or with `AGENT_VOICE_ALLOW_UNVERIFIED_BINDING=1`
  (which is logged loudly). Anything else refuses to start: an off switch is
  not allowed to look like an accident. An unrecognised value stays ON.
- `AGENT_VOICE_ALLOW_UNVERIFIED_BINDING=1` — the explicit override for a
  public relay. Per-signal caller identity is still verified.
- `AGENT_VOICE_REQUIRE_ACTING_HASH=1` — refuse calls when the CARD has no
  `acting_hash`, or when the published binding cannot be verified.
- `AGENT_VOICE_REQUIRE_INVITE=1` — enforce authorisation: a verified caller
  without a valid single-use `helix.invite-token/1` is refused. Default off
  until tokens are issued; see `docs/invite-gate.md`.

## 6. What this does not do (honest limits)

- **It doesn't decide who may call by itself.** Caller authentication is this
  document; **authorisation** is the invite gate (`docs/invite-gate.md`). With
  `AGENT_VOICE_REQUIRE_INVITE=1`, a verified npub that presents no valid
  `helix.invite-token/1` is refused. The gate defaults to off until OMO issues
  tokens, so an unconfigured endpoint still admits any verified caller.
- **Loopback relays** trust the local machine, so `VERIFY_BINDING=0` there is
  about developer speed, not production safety.
- **The binding check runs at startup**, not per call: a kind:0 changed
  mid-run is not re-fetched. Restart to re-check.

## 7. Tests

`tests/test_caller_auth.py` (14 tests) covers the identity rule matrix, the
off-switch guard, `binding_state` all four outcomes (including a relay handing
back someone else's kind:0), an unsigned offer getting no answer and no media,
ICE/hangup from a stranger being refused while the real call survives, a
second offer from another pubkey not stealing the call, the session record
carrying identity, a cross-identity resume refused without displacement, and
`mismatch`/`verified`/`card_unbound` gating actual calls.
`tests/test_session_recovery.py::test_resume_from_other_sender_fails_closed`
was updated to the stricter contract (refusal instead of a fresh session).
