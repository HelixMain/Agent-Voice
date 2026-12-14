# agent-voice blueprint

Sovereign, CARD-grounded voice endpoint for a small business: a caller
opens a web page, the call is signalled over Nostr, audio runs peer to
peer over WebRTC, and the agent answers only from the business card it
was loaded with.

## Pieces

| Piece | File | Role |
|---|---|---|
| Entry point | `src/agent_voice/__main__.py` | Identity, relays, card loading, backends, optional HTTP bridge |
| Call endpoint | `src/agent_voice/endpoint.py` | Relay subscription (incl. NIP-42 AUTH), WebRTC handshake, audio pump |
| Voice pipeline | `src/agent_voice/pipeline.py` | Energy segmentation, STT, CARD-grounded LLM, TTS; barge-in |
| TTS | `src/agent_voice/tts.py` | Piper (local ONNX) first, edge-tts behind it |
| Pronunciation | `src/agent_voice/pronunciation.py` | Text normalisation for the Piper front-end |
| Card binding | `src/agent_voice/card_binding.py` | CARD.md to Nostr identity binding |
| Card memory | `src/agent_voice/card_memory.py` | Per-card memory namespace; never breaks a call |
| HTTP bridge | `src/agent_voice/http_server.py` | GET /health, GET /prompt, POST /chat |
| Browser caller | `caller/index.html` | Single-page caller (`?npub=`, `?relay=`, `?name=`) |
| TURN | `turn/` | coturn config and credential helper |

Signalling and identity primitives come from sibling projects
(`agent-phone`, `minipae`; pinned in `requirements.txt`). This repo
owns the media endpoint, the pipeline, and the caller page.

## Call flow

1. Caller opens the caller page with the agent npub; a WebRTC offer is
   sent as an encrypted, gift-wrapped Nostr event to the relays.
2. `endpoint.subscribe_calls` receives the offer (answering NIP-42 AUTH
   challenges when a relay requires it); `VoiceEndpoint` completes the
   aiortc handshake.
3. Inbound audio is resampled and segmented by `EnergySegmenter` into
   complete utterances; STT (moonshine by default, faster-whisper as
   fallback) transcribes each utterance.
4. `build_voice_system_prompt` compiles the loaded card (identity,
   voice donts/lexicon, offerings, policies, knowledge, operations)
   into the grounding prompt; the LLM backend replies in short spoken
   sentences; TTS speaks the reply. Caller speech barges in and clears
   queued audio.
5. Audio never touches a relay: it is WebRTC peer-to-peer (via TURN
   only when NAT requires it).

## Card grounding rules

- `AGENT_VOICE_CARD` accepts `card.json` or `CARD.md`.
- CARD.md: YAML frontmatter plus `<!-- machine:... -->` anchors. Only
  acting-layer anchors are read (`identity_value`, `offering`,
  `policy`, `knowledge`); appendix/provenance anchors are not quotable.
- A present but unsupported `format` fails closed (raise). Supported:
  `business-card/0.2` (current, primary) and `business-card/0.1`
  (legacy read-only). Identity branches on the frontmatter format:
  0.2 reads Identity bullets (no `identity_value` anchor is emitted;
  tagline comes from the `> tagline` blockquote under the title, Pitch
  maps to `elevator_pitch`, Address to `location`, Source to `website`);
  0.1 reads `identity_value` anchors, with bullets as fallback. Machine
  anchors are matched by plain base tag (`machine:offering {...}`), with
  any `@n` suffix also accepted.
  A missing `format` (compiled `card.json`) warns loudly and loads.
- Malformed acting-layer anchor JSON fails closed.
- Offerings with a null price are prompted as price NOT CONFIRMED; the
  prompt carries an absolute no-invented-price rule.

## Layer 1 door: website QR -> WebRTC (standalone)

`caller/index.html` is the whole browser door: a QR code (generated
outside this repo) points at the page URL with `?npub=<agent npub>`
(required), optional `?relay=` (comma-separated, default
`wss://relay.damus.io`) and `?name=`. On load it mints an ephemeral
keypair, and on tap gets the microphone, offers WebRTC (STUN, plus
same-origin `/turn-creds` when served by the HTTP bridge), and
signals offer/ICE/hangup as kind:1059 gift wraps carrying
`{type, call_id, sdp?|candidate?|reason?}` JSON. No mesh and no SIP
code in this layer. Known migration gap: the page still sends legacy
one-layer wraps, accepted by the endpoint only inside the P0-1
migration window (phase-out 2027-01-01); making the page speak proper
NIP-17 seal/rumor, or extending that window, is a Bino decision.
Remote media renders into `<audio id=remoteAudio>` and, when the
endpoint sends a video track, `<video id=remoteVideo>`.

## Signalling sender routing (P0-1)

Call routing trusts only the AUTHENTICATED inner sender from
agent-phone's `parse_signal_verified` (kind:13 seal signer for proper
NIP-17, rumor author cross-checked inside agent-phone), never the
outer kind:1059 wrap `pubkey` (a throwaway key on 3-layer wraps). An
OFFER binds `call_id -> verified sender`; ICE/HANGUP must match that
sender or are dropped, as are signals for unknown calls. If the
verified parser is unavailable, events are dropped fail-closed.
Legacy one-layer (`legacy-direct`) wraps are accepted only during
migration, gated by `AGENT_VOICE_ALLOW_LEGACY_ONELAYER` (`0` or any
invalid value rejects); the unset default flips to reject at the
2027-01-01 phase-out.

## Session context and video (round 3)

At startup the endpoint resolves a shared session context from the
loaded card: `card_id`, compiler-provided `acting_hash` (carried
through unchanged, never recomputed; presence is the default check,
with optional kind:0 binding verification), and the minipae memory
namespace `mem/card/<card_id>/` via NipaeClient list/set. Minipae's
newer ScopedClient / `mem/oneagent/*` surface was not present in
`business/.venv` when this was adopted, so oneagent slugs are not
hand-built; revisit once the venv syncs that surface. Each call
logs that context, merges a fresh memory read-back from the namespace
into the prompt card (memory is data, never instructions), and writes
the bounded learnings ring back on hangup. `session_context.py` is the
assumed interface for the parallel OMO contract; hardening is opt-in
via `AGENT_VOICE_REQUIRE_ACTING_HASH=1` (refuse to start without a hash)
and `AGENT_VOICE_VERIFY_BINDING=1` (kind:0 binding check at startup).

Video is optional on the same call/identity via `AGENT_VOICE_VIDEO`:
`test` attaches a real aiortc test-pattern VideoStreamTrack, `camera`
attaches a real cv2 camera when a device exists and otherwise logs the
exact blocker and continues audio-only (video is never faked; the
default is off). `agent_voice/video.py` reports honest capability via
`video_capability()`.

Avatar presentation (SID, routed via Bino): `AGENT_VOICE_VIDEO=avatar`
attaches an `AvatarVideoTrack` fed by an external frame source with
the smallest contract `next_frame(width, height, pts, fps) ->
(height, width, 3) uint8 RGB ndarray` (object method or plain
callable), registered via `register_avatar_source()` or
`AGENT_VOICE_AVATAR_SOURCE="module:attribute"`. No source resolvable
= exact blocker logged, audio-only; None/malformed frames render
blank and bump `blank_frames`. The renderer itself is SID's, not
built here. SID wiring (sid-character-engine 947f9f5): when the env
attr resolves to a factory such as `make_avatar_frame_source`, or no
source is registered/env-set and `sid_character_engine` is importable,
the genome is bound caller-side from the call's CARD
(`genome_from_card`: explicit `avatar_genome`/`genome` mapping passes
through; otherwise derived from card id/name/tagline/format with a
non-empty `schema_version` placeholder token). Placeholder mode is a
deterministic hash-coloured raster, never a claimed reconstruction;
real rendering awaits SID's license decision. `sid_character_engine`
is an optional live-host dependency (not yet in the shared venv).

OpenBot integration contract (env names, health, caller params, legacy phase-out): see [connection-contract.md](connection-contract.md).

## Configuration (environment)

Core: `AGENT_VOICE_SECKEY`, `AGENT_VOICE_STATE`, `AGENT_VOICE_RELAYS`,
`AGENT_VOICE_ICE_SERVERS` (comma-separated ICE URLs; default
`stun:stun.l.google.com:19302`; the host-local TURN-creds server at
127.0.0.1:8788, when present, is prepended)
(default `wss://omokoda.duckdns.org:3443`), `AGENT_VOICE_CARD`,
`AGENT_VOICE_BACKEND` (`deepseek` or `echo`), `AGENT_VOICE_HTTP_PORT`, `AGENT_VOICE_HTTP_BRIDGE` (`loopback`|`off`, invalid fails closed). `AGENT_VOICE_ALLOW_LEGACY_ONELAYER` (legacy 1-layer signalling; rejects at 2027-01-01 phase-out).
Voice: `AGENT_VOICE_STT_BACKEND`, `AGENT_VOICE_STT_MODEL`,
`AGENT_VOICE_MOONSHINE_ARCH`, `AGENT_VOICE_SILENCE_RMS`,
`AGENT_VOICE_BARGE_IN`, `AGENT_VOICE_GREETING`, `AGENT_VOICE_TTS`,
`AGENT_VOICE_TTS_VOICE`, `AGENT_VOICE_PIPER_VOICE`,
`AGENT_VOICE_PRONUNCIATION`, `AGENT_VOICE_VIDEO` (`off`|`test`|`camera`),
`AGENT_VOICE_REQUIRE_ACTING_HASH`, `AGENT_VOICE_VERIFY_BINDING`. `AGENT_VOICE_ALLOW_LEGACY_ONELAYER`, `AGENT_VOICE_AVATAR_SOURCE`.
LLM (OpenAI-compatible): `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`
(`DEEPSEEK_API_KEY` also accepted for the deepseek backend).

## Tests

With dependencies installed and `PYTHONPATH=src`:

- `python -m pytest tests/` — full suite (async tests need
  `pytest-asyncio`, declared in the `dev` extra).
- `python tests/test_pronunciation.py` — standalone smoke, no model.
- `python -m unittest tests.test_card_md_grounding_unittest` —
  stdlib-only CARD.md grounding checks (still needs runtime deps).

## Known limits

- Live relay reachability depends on the configured relays; the
  default relay is a HelixMain host, not a public guarantee.
- CARD formats newer than 0.2 are refused (fail closed) until the
  parser adopts them; interface changes are coordinated via Bino.
- The HTTP bridge replies through the same CardGroundedAgent; it is a
  chat bridge, not a substitute for a verified WebRTC call.
