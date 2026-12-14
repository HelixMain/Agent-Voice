# Invite-token gate at the browser door

**Takeaway:** caller authentication says *who* is calling; this gate decides
*whether they may call*. With `AGENT_VOICE_REQUIRE_INVITE=1`, a cryptographically
verified npub that presents no valid single-use `helix.invite-token/1` is
refused before any answer, media, session or greeting exists.

## Why this is authorisation, not another authentication check

```
offer ──▶ verified sender? ──no──▶ no answer (counted: unverified_sender)
              │yes
              ▼
        valid invite? ──no──▶ refused: invite_absent | invite_expired | ...
              │yes             no peer, no session, no caller binding row
              ▼
        token matches this door's sid/card/acting_hash? ──no──▶ refused (own code)
              │yes
              ▼
        token id unused? ──no──▶ refused: invite_replayed
              │yes
              ▼
        answer + session (token id recorded as spent)
```

A leaked `?npub=` link is no longer enough to start a call once the gate is on.

## Environment

| Variable | Meaning |
|---|---|
| `AGENT_VOICE_REQUIRE_INVITE` | `1/true/yes/on` enforces the gate. **Default off.** `0/false/no/off` is explicit off. An unrecognised value fails closed (gate stays on). |
| `AGENT_VOICE_ALLOW_UNINVITED_CALLS` | Off switch while the gate is on: only honoured when **every relay is loopback** (`127.0.0.1`, `localhost`, `::1`). |
| `AGENT_VOICE_ALLOW_UNINVITED_ANYWHERE` | Explicit override that makes the off switch work on a public relay; logged loudly. |
| `AGENT_VOICE_SID_ID` | SID this endpoint answers as, when the card carries no `sid_id`. |
| `HELIX_IDENTITY_KEY` | Per-company Ed25519 key (`/etc/helix/identity/<company>.ed25519.key`, mode 0600). The **same pinned signer** used for the kind:0 binding record. |

**Why default off:** OMO owns token issuance, and no customer issuance path
exists yet. Defaulting to on would refuse every legitimate caller without
giving anyone a way to obtain a token. The gate is one env var away; flipping
the default is a product decision, not a code accident. Until then startup logs
this plainly: `… unset: any verified caller may open a call (authentication
only, no authorisation)`.

The off switch mirrors `AGENT_VOICE_VERIFY_BINDING`: a public relay plus the
off switch refuses to start unless the explicit override is set.

## Token shape and signing

```json
{"schema":"helix.invite-token/1","token_id":"...","purpose":"agent-voice-call",
 "sid_id":"sid_...","card_id":"...","acting_hash":"<bare 64-hex>",
 "issued_at":1797250000,"expires_at":1797250300,
 "signer_pubkey":{"alg":"ed25519","encoding":"hex","value":"<64-hex>"},
 "signature":"<128-hex>"}
```

- `purpose` is inside the signed body: a binding signature can never be
  replayed as an invite, or the reverse.
- Expiry is mandatory; timestamps are integer unix seconds; `token_id` is
  1..128 chars of `[A-Za-z0-9_.:-]` (the replay-ledger key).
- Signed by the company identity key, not the bundle key, so a bundle rotation
  does not invalidate live invites.
- The verifier reads a record and asks `verify_invite_token`
  (`src/agent_voice/identity_binding.py:580`). A token minted in the future by
  more than the 300 s clock skew is `invite_not_yet_valid`
  (`identity_binding.py:639`).

## Refusal codes

Each is counted in `VoiceEndpoint.refusal_counts`, logged with the sender and
sent to the caller as `reason="refused:<code>"` (the caller page turns it into
a plain sentence).

| Code | Meaning |
|---|---|
| `invite_absent` | the offer carries no `invite` object |
| `invite_malformed` | not an object, wrong schema, bad field shape, or a binding record dressed as an invite |
| `invite_invalid_signature` | signature does not verify over the canonical body |
| `invite_expired` | checked at call time against the verifier's clock |
| `invite_not_yet_valid` | `issued_at` is more than 300 s ahead |
| `invite_wrong_purpose` | signed for something other than `agent-voice-call` |
| `invite_unpinned_signer` | signed by a key other than the pinned company key, or no pin configured |
| `invite_replayed` | this `token_id` was already spent by this process |
| `invite_wrong_sid` | token names another SID |
| `invite_wrong_card` | token names another CARD id |
| `invite_wrong_acting_hash` | token was minted for another CARD version |
| `invite_ledger_full` | 4096 live token ids held; fail closed rather than evict an unspent one |

## Where it is checked

- Gate decisions: `src/agent_voice/invite_gate.py:231` (`InviteGate.admit`).
- Identity match: `invite_gate.py:253` (sid), `:257` (card), `:261` (acting hash).
- Replay ledger check/mark: `invite_gate.py:265` and `:275`.
- Door enforcement, **before** the caller binding row is written:
  `src/agent_voice/endpoint.py:498`, with `self.callers[sig.call_id]` only set at
  `endpoint.py:515` after the gate allows.
- Startup wiring: `src/agent_voice/__main__.py:418` (gate on) and `:433`
  (gate off). Startup refuses to run a required gate without a card id, SID id,
  acting hash and pinned company signer.
- Caller page: `caller/index.html:42` decodes `?invite=` or `#invite=`
  (base64url JSON) and `:200` sends it beside the offer. The fragment form
  keeps the token out of the Referer header and most server logs.

## Single use and resume

A token id is spent when a **fresh** call is admitted. If the peer later drops,
a resume offer (`reason="resume:<session_id>"`) from the same verified caller of
a session that was invite-admitted does **not** need a second token
(`endpoint.py:792`); otherwise a single-use token would make reconnection
recovery impossible. A stranger's resume is still refused by the existing
`session_other_caller` rule.

## Honest limits

- **No issuance.** `tools/mint_invite.py` mints local test tokens only.
  Customer issuance, delivery and billing stay OMO's job; this repo has no
  issuance endpoint and no token store.
- **No revocation list.** Expiry is the only revocation. A stolen token works
  until it expires or is spent.
- **Replay ledger is in-process only.** It is bounded (4096 ids), pruned by
  token expiry, and lost on restart. A still-unexpired token can be replayed
  once after a process restart. Durable replay state needs new storage, which is
  a decision above this repo, so the limit is named rather than hidden.
- **No rate limiting.** Refusals are counted, not throttled.
- **No per-caller concurrency limit.** One valid token admits one call; a
  caller can hold many tokens if issuance gives them many.
- **The caller link carries the token.** Anyone who sees the link before the
  call can spend it; single use and a short expiry bound the window. Prefer the
  `#invite=` fragment form, which is not sent to servers or in Referer headers.
- **Authorisation is per fresh call, not per token lifetime.** A call already
  admitted keeps running after its token expires; expiry is checked at admission.

## Reproducing the proof

```bash
# 1. Mint a token from the company identity key (0600) for one local call.
HELIX_IDENTITY_KEY=/path/to/company.ed25519.key \
  python tools/mint_invite.py \
    --sid-id sid_invite-test --card-id invite-test \
    --acting-hash "$(printf 'ab%.0s' {1..32})" \
    --ttl 300 --base64url

# 2. Open the caller page with ?npub=<agent npub>&invite=<that base64url>.

# 3. Run the gate suite (unit + real gift-wrap endpoint calls).
python -m pytest tests/test_invite_gate.py -q
```

`tests/test_invite_gate.py` covers: the default-off policy and loopback-only
off switch; valid token admitted once; absent, malformed, expired,
not-yet-valid, wrong signature, wrong purpose, unpinned signer, foreign
sid/card/acting hash and replayed tokens; the bounded/pruned ledger; refusal
leaving no peer, session, track or caller binding; gate-off behaviour; and a
resume of an admitted session without a second token.
