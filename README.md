# agent-voice

Sovereign agent voice stack: a Nostr-signalled WebRTC voice endpoint
with a CARD-grounded call pipeline and a browser caller. Companion to
[agent-phone](https://github.com/HelixMain/Agent-phone),
which owns identity and signalling primitives.

See [docs/blueprint.md](docs/blueprint.md) for the full design,
configuration, and known limits.

## How a call works

1. Caller opens `caller/index.html?npub=<agent npub>` in a browser.
   A QR-scan landing auto-opens the live-call panel and attempts to start
   the call automatically (`?autocall=0` opts out). Browsers still require
   microphone permission and may require one user gesture: when permission
   or a device blocks the automatic attempt, a one-tap Start gate appears
   and the same call starts on that tap. Missing or malformed `?npub=`
   refuses immediately; an unknown valid npub rings for 20 seconds and
   then fails closed with a clear status.
2. A WebRTC offer is sent as an encrypted, gift-wrapped Nostr event
   via the configured relays (default `wss://nos.lol,wss://relay.primal.net,wss://relay.damus.io`).
3. `agent_voice.endpoint` answers, completes the aiortc handshake, and
   streams audio peer-to-peer (audio never touches a relay).
4. `agent_voice.pipeline` answers from the loaded business card only and
   speaks the reply, with barge-in. Two voice lanes are kept strictly
   separate (see [Voice lanes](#voice-lanes)):
   - **QR/WebRTC lane** (default, `AGENT_VOICE_LANE=qr`): with
     `AGENT_VOICE_QR_BACKEND=gemini_live`, caller audio streams to a
     server-side Gemini Live session grounded in the public CARD, with
     transcript events, turn timings, server-reported barge-in and Piper
     fallback. The browser never receives the provider key. Cartesia is
     never selected in this lane.
   - **SIP/managed lane** (`AGENT_VOICE_LANE=managed`): Cartesia Colby
     (`sonic-2`) first with Piper fallback. No managed-lane runtime is
     activated by the QR service.
5. With `AGENT_VOICE_VIDEO=placeholder`, the same call optionally carries a
   free, local, AI-labelled animated orb tile driven by the agent's outbound
   speech amplitude (no model, network request or credits). In the browser,
   the caller page mounts a self-hosted 3D talking avatar (MIT
   `interviewflowai/talking-avatar`, vendored under
   `caller/vendor/talking-avatar/`) in the `AI avatar` tile: it lip-syncs the
   remote WebRTC agent audio in the browser (`attachStream`), preserves
   Listening/Thinking/Speaking states and the visible `AI` badge, and plays
   the audio itself (the `<audio>` fallback is paused so the voice is never
   doubled). The server-side orb/video and the local orb remain the honest
   fallback when WebGL 2 or any avatar asset fails.
6. In the Gemini Live QR lane, the agent can call two CARD-bounded tools:
   `navigate_caller` (route to a confirmed `website`, `menu`, `booking`,
   or owner `contact` destination) and `end_call` (optional confirmed
   destination after a goodbye). Targets are built only from the public
   CARD (`identity.website`, `menu_url`, `booking_url`/`booking.url`,
   `identity.email`, offerings -> `#plans`). Actions travel as
   `{"type":"action",...}` over the same encrypted WebRTC transcript data
   channel; `end_call` sends a terminal Nostr hangup after queued goodbye
   audio. Missing destinations (e.g. a booking URL absent from the CARD)
   are never invented — the agent reports the gap and offers confirmed
   contact/website instead. Doors and the CARD menu stay visible below.

An optional HTTP bridge (`AGENT_VOICE_HTTP_PORT`) exposes
`GET /health`, `GET /prompt`, and `POST /chat` for callers that cannot
use WebRTC.

## The card

Set `AGENT_VOICE_CARD` to a `card.json` or a `CARD.md`. It is required:
startup refuses with exit 2 when the value is unset, missing, unreadable,
unsupported, empty, or has no `identity.name` (no invented greeting).

- CARD.md machine anchors (`identity_value`, `offering`, `policy`,
  `knowledge`) are parsed into the same acting-layer card used for
  prompt grounding; Voice/Operations bullets supply tone, donts,
  lexicon, hours, and channel.
- A present, unsupported `format` fails closed. Supported:
  `business-card/0.2` (current) and `business-card/0.1` (legacy).
  Identity branches on format: 0.2 reads Identity bullets (it emits
  no `identity_value` anchor; tagline is the blockquote under the
  title, Pitch maps to `elevator_pitch`); 0.1 reads
  `identity_value` anchors. Machine anchors use plain base tags
  (`machine:offering {...}`).
  Malformed acting-layer anchor JSON also fails closed. A missing
  `format` warns loudly (the compiled `card.json` case).
- Offerings with null prices are never quoted; the prompt says the
  price is not confirmed.

## Layout

```
src/agent_voice/
    __main__.py       Entry point: identity, relays, card, backends
    endpoint.py       Relay subscription + WebRTC media endpoint
    pipeline.py       Segmentation, STT, CARD-grounded LLM, TTS glue
    gemini_live.py    QR/WebRTC Gemini Live session + Vault key-file resolver
    caller_actions.py CARD-bounded agent navigation/end-call tools
    lead_hook.py      Lead detection + loopback-first webhook delivery
    tts.py            Piper (local) TTS with lane-gated Cartesia/edge fallback
    pronunciation.py  Piper text normalisation
    card_binding.py   CARD.md to Nostr identity binding
    card_memory.py    Per-card memory (never breaks a call)
    http_server.py    Optional HTTP chat bridge
caller/index.html     Browser caller page (no install, no build)
caller/vendor/talking-avatar/  Self-hosted MIT 3D talking avatar subset + licences
caller/qr/            Canonical auto=1 QR PNG served by the caller page
turn/                 coturn config + credential helper
voices/               Bundled Piper voice model
deploy/zeroclaw/      Example deploy config
docs/blueprint.md     Design blueprint
docs/evidence/        Committed proof artefacts (caller live proof)
tests/                pytest suite + standalone smoke tests
tools/check_pronunciation.py  Phoneme check (needs the Piper model)
tools/caller_page_proof.py    Live browser proof: known CARD + avatar + refusals
LICENSE-DECISION.md           License decision record (proprietary)
```

## Run

Install the runtime dependencies (`requirements.txt`; sibling repos are
pinned to commits):

```bash
python3 -m pip install -r requirements.txt
```

then:

```bash
export PYTHONPATH=src
export AGENT_VOICE_CARD=/path/to/CARD.md   # or card.json
export AGENT_VOICE_RELAYS=wss://...,wss://...   # optional
export LLM_BASE_URL=... LLM_API_KEY=... LLM_MODEL=...  # for the LLM backend
python3 -m agent_voice
```

Key environment variables: `AGENT_VOICE_SECKEY`, `AGENT_VOICE_STATE`,
`AGENT_VOICE_RELAYS`, `AGENT_VOICE_CARD`, `AGENT_VOICE_BACKEND`
(`deepseek` or `echo`), `AGENT_VOICE_HTTP_PORT`, `AGENT_VOICE_HTTP_BRIDGE` (`loopback`|`off`, invalid fails closed),
`AGENT_VOICE_STT_BACKEND`, `AGENT_VOICE_STT_MODEL`,
`AGENT_VOICE_VIDEO` (`off` default, `placeholder` free AI-labelled orb),
`AGENT_VOICE_ICE_SERVERS` (default `stun:stun.l.google.com:19302`). Full list in
[docs/blueprint.md](docs/blueprint.md#configuration-environment).

### Voice lanes

- **QR/WebRTC** (`AGENT_VOICE_LANE=qr`, default): `AGENT_VOICE_QR_BACKEND=gemini_live`
  enables server-side Gemini Live (`AGENT_VOICE_GEMINI_LIVE_MODEL`, default
  `gemini-3.8-live`; `AGENT_VOICE_GEMINI_LIVE_VOICE`, default `Kore`) with
  CARD grounding, input/output transcripts, turn timing logs and Piper
  fallback if setup/audio fails. `AGENT_VOICE_QR_BACKEND=legacy` keeps the
  local STT→LLM→Piper path. `AGENT_VOICE_TTS=cartesia` is refused in this lane
  even when `CARTESIA_API_KEY` exists.
- **SIP/managed** (`AGENT_VOICE_LANE=managed|sip|layer3`): Cartesia Colby
  (`18f8d87b-0da9-4efa-b504-4580e303f7db`, `sonic-2`) is selected first when
  the NostLink Vault key file (`AGENT_VOICE_CARTESIA_KEY_FILE`, mode `0600`)
  or `CARTESIA_API_KEY` is present, with Piper fallback. The QR/WebRTC lane
  never reads the Vault file or selects Cartesia. This TTS lane is not wired
  into the live QR HTTP/WebRTC service; the FreeSWITCH SIP gateway still lacks
  an agent-voice media bridge.

Provider keys stay server-side and out of git/systemd values:

- `AGENT_VOICE_GEMINI_KEY_FILE` points at a regular, mode-`0600` NostLink
  Vault secret file (for example
  `/var/lib/openbot/.config/OpenBot/agent-api-keys/.vault/GEMINI_AI_STUDIO`).
  It takes precedence over env `GEMINI_AI_STUDIO`, `GEMINI_AI_STUDIO2`, and
  legacy `GEMINI_API_KEY`. The key is never returned by `/health`, logged, or
  sent to the browser.
- `GET /health` reports only `qr_backend`, `qr_backend_configured` (bool) and
  `qr_model` alongside the existing status/card/backend fields.
- Lead capture: `AGENT_VOICE_LEAD_HOOK_URL` may point at a loopback HTTP
  endpoint by default (remote URLs require
  `AGENT_VOICE_LEAD_HOOK_ALLOW_REMOTE=1`). Payloads carry caller-provided
  contact details; logs record only reason/category/card/status, never PII.

## Tests

A clean runtime install does **not** include the test runner. Install the
declared dev extra once (this is what the clean-install check does):

```bash
python3 -m pip install -e '.[dev]'   # pytest + pytest-asyncio from pyproject
```

Then:

```bash
export PYTHONPATH=src
python3 -m pytest tests/
python3 tests/test_pronunciation.py     # standalone smoke, no model needed
python3 -m unittest tests.test_card_md_grounding_unittest
```

The avatar-delivery tests skip by name with the reason when SID's optional
`sid-render-adapters` package is absent; audio-only calls are unaffected.
The built-in `AGENT_VOICE_VIDEO=placeholder` orb needs only aiortc/numpy and
is covered by `tests/test_placeholder_avatar.py`. The browser 3D talking
avatar (self-hosted bundle, model and Rocketbox GLB) is covered by
`tests/test_talking_avatar.py`; its MIT, Microsoft Rocketbox and three.js
notices live in `caller/vendor/talking-avatar/`.

Live browser proof (needs Playwright in its own Python environment, a Chrome
executable and a runtime venv with the repo requirements):

```bash
PLAYWRIGHT_BROWSERS_PATH=/path/to/browsers python tools/caller_page_proof.py \
  --endpoint-python /path/to/runtime/venv/bin/python \
  --mic-file /path/to/spoken-question-with-silence.wav \
  --screenshot-dir /tmp/av-proof-evidence \
  --json-out /tmp/av-proof-evidence/proof.json
```

It exits 0 only when the known-CARD call connects, greets from the card,
hears/answers the spoken question, displays the `AI`-labelled avatar tile
with moving decoded frames, hangs up cleanly, and missing/invalid/unknown
npub fail closed. Last measured run is recorded in `docs/browser-matrix.md`
and `docs/evidence/2026-12-23-caller-avatar/`.

## Status

Phase 1 in progress. Card grounding tests pass locally; live-call
validation depends on reaching the configured relays from the host
running the agent. Repository stewardship and interface coordination
are handled via Bino (see `business/AGENT-CHECKLIST.md` in the parent
workspace).

## License

Proprietary — all rights reserved by HelixMain. See [`LICENSE`](LICENSE) and
[`LICENSE-DECISION.md`](LICENSE-DECISION.md).
