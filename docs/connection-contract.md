# OpenBot connection contract — agent-voice

The contract OpenBot (main connection layer) integrates against.
Environment variable **names only** — values are deployment secrets
and are never recorded here or in this repo.

## Identity and card

- `AGENT_VOICE_SECKEY` — endpoint identity key (or state-file fallback)
- `AGENT_VOICE_STATE` — state directory for the persisted identity
- `AGENT_VOICE_CARD` — card source (compiled JSON or CARD.md), **required**.
  Missing, unreadable, empty, unsupported or no-`identity.name` cards refuse
  startup with exit 2 and a named error (no fabricated greeting). A directly
  constructed endpoint without a card refuses offers with `refused:card_missing`.
  Expected for the caller-door contract to be meaningful: a known CARD loaded
  for the agent npub; the caller page has no card fallback.
- `AGENT_VOICE_REQUIRE_ACTING_HASH` — refuse startup without a CARD
  `acting_hash`; also refuses calls when the published binding cannot be
  verified (`card_unbound` / `binding_unknown`)
- `AGENT_VOICE_VERIFY_BINDING` — kind:0 acting-hash binding check at startup.
  **Default on.** `0/false/no/off` is accepted only for loopback relays or
  with `AGENT_VOICE_ALLOW_UNVERIFIED_BINDING=1` (logged loudly); otherwise
  the endpoint refuses to start. See `docs/caller-authentication.md`
- `AGENT_VOICE_ALLOW_UNVERIFIED_BINDING` — the explicit override that lets
  `VERIFY_BINDING=0` run against a public relay

## Transport (Nostr signalling)

- `AGENT_VOICE_RELAYS` — comma-separated signalling relay URLs
  (default `wss://nos.lol,wss://relay.primal.net,wss://relay.damus.io`, matching the shipped caller page)
- `AGENT_VOICE_SESSION_GRACE_SECONDS` — how long a dropped peer's session
  is held for a reconnect (default `120`; `0` or any invalid value
  disables recovery, fail closed)
- `AGENT_VOICE_ALLOW_LEGACY_ONELAYER` — legacy one-layer wrap gate:
  `0`/invalid rejects immediately; unset is migration-default accept
  until the phase-out date below, then rejects; explicit `1` remains an
  operator opt-in until the legacy path is removed

## HTTP bridge (loopback only)

- `AGENT_VOICE_HTTP_PORT` — bridge port; bridge binds 127.0.0.1 only
- `AGENT_VOICE_HTTP_BRIDGE` — `loopback` | `off`; invalid fails closed

Health: `GET /health` on the bridge port returns
`{status, card_id, backend}`. Also present: `GET /prompt`,
`POST /chat` (see `http_server.py`). No health route exists when the
bridge is off; liveness is then the process itself.

## Session recovery (caller <-> endpoint)

A call is bound to a session, not to one peer connection:

- the answer carries `reason: "session:<session_id>"`
- a reconnect sends a fresh offer (new call id) with
  `reason: "resume:<session_id>"` from the same key; the endpoint
  continues that session (same id, same conversation, no new greeting)
- any doubt fails closed to a brand-new session: unknown id, different
  sender, expired grace window, or recovery disabled
- an explicit hangup ends the session immediately, no grace window
- the caller page keeps the microphone and retries up to 3 times

Session-management proposal for OpenBot: `docs/session-management-contract.md`.

## Caller page (Layer 1 door)

`caller/index.html` query parameters: `?npub=` is **required** (the
agent's npub; missing gives `Missing ?npub= in URL` and malformed/non-npub
gives `Invalid ?npub= in URL`, both disabling the Call button),
`?relay=` optional comma-separated relay list (default
`wss://nos.lol,wss://relay.primal.net,wss://relay.damus.io`), `?name=` optional display name. A valid npub
that no endpoint answers fails closed after 20 s with
`No answer — unknown or unreachable business (check ?npub= and relay)`
and tears down the peer connection; a load without a CARD cannot start an
endpoint. The page mints an ephemeral keypair per load, offers a
`recvonly` video transceiver alongside microphone audio, and places a
WebRTC call. Remote audio renders to `#remoteAudio`; when the endpoint
sends video, `#avatarTile` becomes visible containing `#remoteVideo`, an
HTML `AI` badge and `AI avatar` caption, and hides again on hangup.

## Legacy wrap phase-out

Legacy one-layer (`legacy-direct`) gift wraps are accepted only
inside the migration window. **Phase-out date: 2027-01-01** — after
this date the unset default rejects them (code-enforced in
`endpoint._legacy_onelayer_authorized`). The window is not extended
silently; any change is a recorded decision in this repo.

## Media, speech, avatar (capability env)

- `AGENT_VOICE_ICE_SERVERS` — ICE server URL list for WebRTC
- `AGENT_VOICE_VIDEO` — `off` (default) | `test` | `camera` | `avatar` |
  `placeholder` (aliases `mock`, `mocked`). `placeholder` attaches a local
  320x240, max 12 fps talking orb driven by outbound speech amplitude, with
  a visible `AI` badge baked into frames and shown on the caller tile. It
  needs only numpy/aiortc (zero network/model/credits/credentials) and does
  not replace the optional SID avatar renderer; Nuance Mira was not used.
- `AGENT_VOICE_AVATAR_SOURCE` — `module:attribute` frame-source spec. Two
  factory shapes are accepted, told apart by signature: zero-argument
  (`sid_render_adapters.delivery:source_from_env`, a rendered clip served by
  SID under `sid-render/delivery/1`) or one genome argument
  (`sid_character_engine:make_avatar_frame_source`, genome bound from the
  call's CARD). Any source must expose
  `next_frame(width, height, pts, fps) -> (H, W, 3) uint8 RGB`
- `SID_CLIP_URL`, `SID_CLIP_TOKEN` — read by SID's own source (not by
  agent-voice): the loopback clip URL and its per-clip bearer token
- `AGENT_VOICE_BACKEND` — agent backend selector (`echo` for tests)
- `AGENT_VOICE_STT_BACKEND`, `AGENT_VOICE_STT_MODEL`,
  `AGENT_VOICE_MOONSHINE_ARCH`, `AGENT_VOICE_SILENCE_RMS`,
  `AGENT_VOICE_BARGE_IN`, `AGENT_VOICE_GREETING`,
  `AGENT_VOICE_PRONUNCIATION` — speech pipeline tuning
- `AGENT_VOICE_TTS`, `AGENT_VOICE_TTS_VOICE`, `AGENT_VOICE_PIPER_VOICE`
  — TTS engine/voice selection
- `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` — OpenAI-compatible LLM

## Memory (minipae env, read by the memory library, not agent-voice)

- `NIPAE_NSEC`, `NIPAE_OWNER`, `NIPAE_RELAYS` — memory substrate
  identity/owner/relays (`NIPAE_OWNER`: pubkey hex is the documented
  form; npub also accepted by the current library)
- `NIPAE_NAMESPACE` — **not read by anything**; the memory namespace
  derives from the CARD id (`mem/card/<card_id>/`). Do not rely on it.

## Proof limits

Live proofs are same-host two-client calls; cross-network /
two-device media proof remains blocked on a second device.
`tools/caller_page_proof.py` additionally proves the shipped page in
headless Chromium against a real endpoint over `wss://relay.primal.net`
(known-CARD greeting/STT/reply, decoded avatar tile with AI label and
movement, clean hangup, and missing/invalid/unknown npub refusals). That
proof uses `AGENT_VOICE_BACKEND=echo`; CARD grounding of the reply prompt
is covered by unit tests and the live CARD-derived greeting, not by a live
paid LLM call.
