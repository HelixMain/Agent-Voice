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
