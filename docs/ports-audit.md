# Universal plug-and-play audit (tranche 1, report only)

Agent-Voice as the WebRTC adapter. Classification against the four
universal ports. No behaviour change in this tranche; contracts below
are the smallest shapes proposed for tranche 2.

## Classification table

| Port element | Verdict | Evidence |
|---|---|---|
| realtime_media: publish audio | reuse | `pipeline.QueueAudioTrack` (pipeline.py:399), added in endpoint.py `_answer_offer` |
| realtime_media: receive audio | reuse | endpoint.py:441 `@pc.on("track")` audio-only pump into VoicePipeline |
| realtime_media: publish video | adapt | `video.py` TestPattern/Camera/AvatarVideoTrack; gated on `m=video` in offer (endpoint.py:401-417) |
| realtime_media: receive video | missing | inbound video tracks logged and ignored (endpoint.py:441-445 checks `kind == "audio"` only); browser caller displays, endpoint never consumes |
| realtime_media: codec negotiation | adapt | SDP offer/answer only, aiortc defaults, no codec preference API (`setRemoteDescription`/`createAnswer`, endpoint.py:456-458) |
| realtime_media: stream management | adapt | `callers` sender binding, duplicate-offer dedupe, `_close_call` teardown (endpoint.py) |
| avatar_render: consumer contract | reuse | `next_frame(width,height,pts,fps) -> (h,w,3) uint8 RGB` (video.py AvatarVideoTrack), proven live |
| avatar_render: SID source 947f9f5 | adapt | genome bound caller-side from CARD (`genome_from_card`, video.py); SID placeholder hash raster pending SID-side license; separate free local `AGENT_VOICE_VIDEO=placeholder` orb (numpy only, amplitude-driven, AI badge, max 12 fps) ships for the video-call tile |
| video_generation | missing | none. Avatar placeholder is a deterministic raster, not generation; no text/image-to-video path exists in this repo |
| speech: TTS | reuse | `ChainSynthesizer.synth(text)->PCM16` duck-typed chain, piper -> edge-tts fallback (tts.py:71,101,138,161) |
| speech: STT | adapt | `Transcriber.transcribe(pcm16k)->str` (pipeline.py:596), moonshine default / faster-whisper fallback via `AGENT_VOICE_STT_BACKEND` (pipeline.py:484) |

## Lock-ins (file refs)

- **Kind-1059 signalling assumptions**: subscription filter, outer-kind
  constants and NIP-17/legacy layer handling are baked into
  endpoint.py (`KIND_GIFT_WRAP=1059` :51, `subscribe_calls` :129,
  verified-sender dispatch :279). Transport replacement (e.g. SIP or a
  second relay protocol) means replacing `_handle_event` wholesale;
  the verified-sender binding (`self.callers`) is the seam to keep.
- **aiortc no-trickle-event behaviour**: `@pc.on("icecandidate")`
  handler exists (endpoint.py:344) but installed aiortc never emits
  it; candidates ride in offer/answer SDP. A driver swap must supply
  real trickle or keep SDP-carried candidates. Also aiortc-specific:
  `addTrack` before `setRemoteDescription` only works when the offer
  carries `m=video` (endpoint.py:401 comment, unit-tested crash).
- **Hardcoded relays/defaults**: `DEFAULT_RELAY=wss://nos.lol,wss://relay.primal.net,wss://relay.damus.io`
  (`__main__.py:37`, env-overridable), browser caller default
  `wss://nos.lol,wss://relay.primal.net,wss://relay.damus.io` (`caller/index.html`, `?relay=`-overridable),
  `DEFAULT_ICE_SERVERS=[stun:stun.l.google.com:19302]` (`endpoint.py`,
  env-overridable), host-local TURN creds at
  `http://127.0.0.1:8788/turn-creds` (`endpoint.py`, always tried first).
  `turn/` still carries the deployment-specific `omokoda.duckdns.org`
  TURN default; it is not used unless that creds service is run.
- **TTS deps**: piper voice resolution (`AGENT_VOICE_PIPER_VOICE`, /opt
  path, bundled fallback, tts.py:39), edge-tts network fallback with
  hardcoded default voice `en-US-AriaNeural` (tts.py:106,172),
  deprecation-prone `import piper` (tts.py:77). STT similarly:
  moonshine env model arch + faster-whisper fallback (pipeline.py:484).
- **Avatar**: SID engine is optional/lazy and not yet in the shared
  venv; SID wiring remains placeholder-only until SID license decision.
  `AGENT_VOICE_VIDEO=placeholder` is a separate built-in local orb for the
  video-call tile and creates no SID dependency.

## Smallest proposed port contracts (tranche 2, not implemented)

RealtimeMediaPort (one impl today: aiortc):
`create_session(ice_servers) -> Session`; `Session.publish(track)`;
`Session.negotiate(remote_sdp) -> local_sdp` (codec prefs become a
driver option, SDP-carried candidates declared in capability);
`Session.add_remote_candidate(c)`; `Session.on_remote_track(cb)`;
`Session.close()`. Driver selected by `AGENT_VOICE_MEDIA_DRIVER`
(default `aiortc`).

AvatarRenderPort = existing contract, named:
`next_frame(width, height, pts, fps) -> (height,width,3) uint8 RGB`;
factory binding `make_source(genome: Mapping) -> source`.

SpeechPort (mostly exists, name it):
`Synthesizer.synth(text) -> PCM16 bytes` (chain = adapter);
`Transcriber.transcribe(pcm16k: bytes) -> str`. Drivers stay
env-selected (`AGENT_VOICE_TTS`, `AGENT_VOICE_STT_BACKEND`).

## Capability manifest shape (proposed)

```json
{
  "adapter": "agent-voice",
  "realtime_media": {
    "driver": "aiortc",
    "publish_audio": true, "receive_audio": true,
    "publish_video": true, "receive_video": false,
    "trickle_ice_out": false,
    "ice_servers_source": "env|local-turn-creds|default-stun"
  },
  "avatar_render": {
    "contract": "next_frame(w,h,pts,fps)->uint8 RGB (h,w,3)",
    "source": "sid-character-engine@947f9f5",
    "modes": ["placeholder-hash-raster", "builtin-placeholder-orb"],
    "renderer": false
  },
  "video_generation": {"present": false},
  "speech": {
    "tts": {"drivers": ["piper", "edge-tts"], "chain": ["piper", "edge-tts"]},
    "stt": {"drivers": ["moonshine", "faster-whisper"], "default": "moonshine"}
  }
}
```
