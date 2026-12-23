# agent-voice

Sovereign agent voice stack: a Nostr-signalled WebRTC voice endpoint
with a CARD-grounded call pipeline and a browser caller. Companion to
[agent-phone](https://github.com/HelixMain/Agent-phone),
which owns identity and signalling primitives.

See [docs/blueprint.md](docs/blueprint.md) for the full design,
configuration, and known limits.

## How a call works

1. Caller opens `caller/index.html?npub=<agent npub>` in a browser.
   Missing or malformed `?npub=` refuses immediately; an unknown valid
   npub rings for 20 seconds and then fails closed with a clear status.
2. A WebRTC offer is sent as an encrypted, gift-wrapped Nostr event
   via the configured relays (default `wss://relay.primal.net`).
3. `agent_voice.endpoint` answers, completes the aiortc handshake, and
   streams audio peer-to-peer (audio never touches a relay).
4. `agent_voice.pipeline` segments speech, transcribes it (moonshine
   by default), answers from the loaded business card only, and speaks
   the reply (Piper first, edge-tts behind it), with barge-in.
5. With `AGENT_VOICE_VIDEO=placeholder`, the same call carries a free,
   local, AI-labelled animated orb tile driven by the agent's outbound
   speech amplitude (no model, network request or credits).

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
    tts.py            Piper (local) TTS with edge-tts fallback
    pronunciation.py  Piper text normalisation
    card_binding.py   CARD.md to Nostr identity binding
    card_memory.py    Per-card memory (never breaks a call)
    http_server.py    Optional HTTP chat bridge
caller/index.html     Browser caller page (no install, no build)
turn/                 coturn config + credential helper
voices/               Bundled Piper voice model
deploy/zeroclaw/      Example deploy config
docs/blueprint.md     Design blueprint
docs/evidence/        Committed proof artefacts (caller live proof)
tests/                pytest suite + standalone smoke tests
tools/check_pronunciation.py  Phoneme check (needs the Piper model)
tools/caller_page_proof.py    Live browser proof: known CARD + avatar + refusals
LICENSE.DECISION-OWED.md      Open license decision flag (no license chosen)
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
is covered by `tests/test_placeholder_avatar.py`.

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

**Decision owed.** This repo currently has no `LICENSE` file and the legacy
line `Private — HelixMain IP.` remains unresolved. No license has been chosen
by this change. Bino/owner must decide the license text and whether to remove
or replace that notice; see [LICENSE.DECISION-OWED.md](LICENSE.DECISION-OWED.md).
Do not treat this README or the repository as granting a license until that
decision is recorded.
