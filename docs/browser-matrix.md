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
- **Browser video receive is not proven.** With `--video` the harness offers
  a canvas video track and the endpoint-side answerer sends a pattern track:
  negotiation succeeds (`m=video`, BUNDLE 0 1) but aiortc delivers exactly
  one frame and the browser reports no inbound video. Video *send* from the
  endpoint is separately proven against an aiortc peer (avatar/test tests)
  and in live calls. Treat in-browser avatar rendering as unproven.
- **Same host, one machine.** Cross-network and real-device proof stays
  blocked-physical until a second device/network exists.
