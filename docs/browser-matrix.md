# Browser compatibility matrix — agent-voice media path

Measured 2026-12-14 on this host with `tools/browser_matrix.py` (real
browsers via Playwright, real aiortc answerer, real Opus/G722 audio).
Re-run it before claiming this still holds.

```
PLAYWRIGHT_BROWSERS_PATH=<browsers> python tools/browser_matrix.py --json out.json
```

## Result

| Engine | Mic capture | Codec negotiated | Audio received (RTP) | Audio playback | Verdict |
|---|---|---|---|---|---|
| Chromium 160 (headless) | yes, fake device | G722/8000 | 115 packets | yes, analyser RMS 0.177, `<audio>` clock advancing | PASS |
| Firefox 162 (headless) | yes, fake device | G722/8000 | 164 packets | yes, `<audio>` clock advancing (analyser silent: no audio device headless) | PASS |
| Safari / WebKit | not run | — | — | — | not tested: no WebKit build installed here |
| Mobile Chrome / Firefox | not run | — | — | — | blocked-physical: needs a real device |

Codec note: the browser offers Opus first, but aiortc's answer lists G722
before Opus, so **G722 is what actually gets negotiated** in both engines.
Fine on a wired link, worth revisiting for narrowband/telephone audio.

The shipped caller page (`caller/index.html`) also loads in both engines:
its `nostr-tools` ES-module import resolves from the CDN and the page
reaches its ready state. Placing a real call from the page still needs a
relay and an endpoint (covered by the live two-client tests, not here).

## Shipped caller page matrix (§7A, measured 2026-12-14)

`tools/caller_page_matrix.py` runs the **shipped** `caller/index.html`
(not the harness above) in each engine against a real `VoiceEndpoint`
subprocess over a live public relay (`wss://relay.primal.net`,
backend=echo, invite gate in its current default state). Per engine:
page ready → click Call → microphone → connected → remote audio
measured in-page (RMS on the received stream + element clock) →
endpoint STT transcript in that engine's window → hangup.

| Engine | Page ready | Mic | Connected | Greeting heard in page | Spoken reply (STT→TTS) | Hangup | Verdict |
|---|---|---|---|---|---|---|---|
| Chromium (Playwright 1259) | yes | fake-audio file (spoken phrase) | yes | yes — RMS bursts, max 0.34, clock +40.0s | yes — endpoint heard the phrase 8×, spoke 8 replies | clean (`Call ended`) | **PASS** |
| Firefox (Playwright 1586) | yes | fake device (cannot play a speech file) | yes | not measurable by RMS — AudioContext stayed `suspended` headless (max RMS 0), but track `live`/unmuted and element clock advanced 40.07s | **not proven** — endpoint heard 0 utterances (fake mic sends no speech) | clean (`Call ended`) | **PARTIAL** |
| WebKit (Playwright) | — | — | — | — | — | — | **NOT RUN** — no build installed on this host (launch error: `Executable doesn't exist at .../webkit-2405/pw_run.sh`) |
| Safari (real) | — | — | — | — | — | — | **NOT RUN** — no Safari/macOS here |
| Mobile Chrome/Firefox | — | — | — | — | — | — | **BLOCKED-PHYSICAL** — needs a real device |

Console/page errors: Chromium 1×404 from the probe's static server
(favicon/`/turn-creds`; the page falls back to STUN-only by design),
Firefox none. Neither run had a page error or endpoint traceback.

Run it yourself:

```
AGENT_VOICE_PYTHON=<venv with requirements+dev installed> \
PLAYWRIGHT_BROWSERS_PATH=<playwright browsers> \
python tools/caller_page_matrix.py --mic-file <spoken-phrase.wav> --json-out result.json
```

Honest notes from the measured runs:

- First combined run: Firefox stayed `Ringing…` because the public
  relay dropped the endpoint's subscription mid-call; Firefox's offer
  was published into the gap and missed, and on reconnect the relay
  replayed the previous (Chromium) call's offer, which the endpoint
  answered as a fresh zombie session. Re-run alone, Firefox connected
  normally. The replay-after-reconnect behaviour is recorded here as
  an observed hazard of relay redelivery, not fixed by this matrix.
- The endpoint logs one harmless `no_binding` refusal per call for the
  page's own hangup arriving just after pc teardown.
- Firefox greeting audibility rests on the element clock + live track,
  not RMS: headless Firefox suspends AudioContext with no audio
  device, so the analyser tap reads 0 even while media plays. A real
  Firefox on a real machine remains unproven for audible greeting.

## Shipped caller page live proof with placeholder avatar (measured 2026-12-23)

Command (endpoint runtime `/opt/helixmain/venv/bin/python`, Playwright
`/tmp/av-pw-venv/bin/python`, Chrome for Testing 160.0.8195.19):

```bash
cd /opt/helixmain/from-sandbox/repos/agent-voice
PLAYWRIGHT_BROWSERS_PATH=/root/.cache/ms-playwright \
  /tmp/av-pw-venv/bin/python tools/caller_page_proof.py \
  --endpoint-python /opt/helixmain/venv/bin/python \
  --mic-file /tmp/av-mic-question-spaced.wav \
  --screenshot-dir /tmp/av-proof-evidence \
  --state-dir /tmp/av-proof-state \
  --json-out /tmp/av-proof-evidence/proof.json \
  --listen-seconds 5 --reply-timeout 110
```

Recorded caller base:
`http://127.0.0.1:41117/caller/index.html?npub=npub1n4fd57ng7jg63j7hhngjc6377y007qm8gxsp69q5csf5kcx2s4rqdeqdk8&relay=wss://relay.primal.net`
(loopback server was stopped after the proof; the command above reproduces
it with a fresh ephemeral port). Endpoint config: known Santino's Pizza CARD
fixture, `AGENT_VOICE_VIDEO=placeholder`, `AGENT_VOICE_BACKEND=echo`,
`AGENT_VOICE_STT_BACKEND=faster-whisper`.

| Scenario | Observed | Verdict |
|---|---|---|
| Known `?npub=`, call | connected in 9.93 s; greeting logged from CARD: "Thanks for calling Santino's Pizza! ... Classic Cheese Pizza, Pepperoni Pizza." | **PASS** |
| Spoken question | endpoint logged `heard: Hello, what do you offer? (rms=6645)` and `says: You said: Hello, what do you offer?` (echo backend, not a live LLM) | **PASS** |
| Remote audio in browser | 530 analyser samples, 128 loud (>0.03), max RMS 0.2608, 2 bursts, `<audio>` clock advanced 65.52 s; 6 loud samples after the reply was queued | **PASS** |
| Avatar tile | `#avatarTile` visible at 480x360, decoded video 320x240, HTML `AI` badge visible, `AI avatar` caption, non-black 3072/3072 sampled cells, 43 yellow cells, frame checksums changed between 0.267 s and 2.403 s and again at 63.431 s; speaking screenshot shows open mouth, glow and sound bars | **PASS** |
| Hangup | status `Call ended`, avatar tile hidden again, session closed, 0 endpoint tracebacks | **PASS** |
| Missing `?npub=` | status `Missing ?npub= in URL`, Call button disabled | **PASS** |
| Invalid `?npub=not-an-npub` | status `Invalid ?npub= in URL`, Call button disabled | **PASS** |
| Unknown valid npub | no answer after 21.29 s -> `No answer — unknown or unreachable business (check ?npub= and relay)`, Call button reset, 0 endpoint offers logged | **PASS** |

Console noise limited to `/turn-creds` + favicon 404s (page falls back to
STUN-only by design); missing/invalid pages intentionally throw after
disabling the button so their `pageerror` is `no npub` / `bad npub`.
Committed artefacts: `docs/evidence/2026-12-23-caller-avatar/proof.json` and
the five PNG screenshots beside it (`known-card-avatar.png`,
`known-card-speaking.png`, `missing-npub.png`, `invalid-npub.png`,
`unknown-npub.png`). `CALLER_PROOF PASS`, exit 0.

## Honest limitations of this probe

- **Loopback only.** The probe runs on 127.0.0.1. `aioice` never offers
  127.0.0.1 as a host candidate, and this host's only other address is a
  link-local `169.254.x`, which Firefox refuses to ICE over. The tool
  therefore adds a loopback candidate on the answerer side and sets two
  Firefox prefs (`ice.loopback`, `ice.link_local`). Nothing about the media
  itself is faked: real ICE, DTLS, SRTP, real Opus frames, real decoding.
- **Firefox analyser RMS is 0** because a headless Firefox has no audio
  output device, so its `AudioContext` stays `suspended`. The pass rests on
  inbound RTP packets plus the `<audio>` element's clock advancing.
- **Browser video receive:** the older harness with `--video` negotiated
  `m=video` (BUNDLE 0 1) but delivered only one frame and the browser
  reported no inbound video. As of 2026-12-23 the shipped caller page +
  `AGENT_VOICE_VIDEO=placeholder` proof above decodes moving 320x240 frames
  in Chromium and shows the AI-labelled tile; that is Chromium-only.
  Firefox/WebKit video receive remains unproven, and real SID avatar
  rendering remains unproven here.
- **Same host, one machine.** Cross-network and real-device proof stays
  blocked-physical until a second device/network exists.
