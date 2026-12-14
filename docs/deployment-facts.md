# Deployment facts (checklist §14) — agent-voice

Everything here was measured on this host, not assumed. Commands are the
ones actually run; re-run them after any change.

## Process model

One Python process per business (`python -m agent_voice`). It is a pure
**client**: it dials Nostr relays outbound and answers calls; it never
needs an inbound listener for calls. The only listening socket is the
optional loopback HTTP bridge.

## Ports and protocols (one live call, measured)

```
ss -tunap | grep pid=<endpoint pid>
udp UNCONN 169.254.0.21:57427   # peer connection A media (ephemeral)
udp UNCONN 169.254.0.21:47530   # peer connection B media (ephemeral)
tcp ESTAB  169.254.0.21:48322 -> 104.26.9.197:443   # relay WSS (signalling)
tcp ESTAB  169.254.0.21:48324 -> 104.26.9.197:443   # relay WSS (signalling)
```

| Link | Direction | Protocol | Port | Loopback only |
|---|---|---|---|---|
| Nostr signalling | outbound | WSS | 443 | no |
| WebRTC media (audio/video) | outbound + symmetric | UDP (SRTP/DTLS/ICE) | ephemeral | no |
| STUN | outbound | UDP | 19302 (default) | no |
| TURN (when the local creds service answers) | outbound | UDP/TCP/TLS | deployment-specific | no |
| TURN creds lookup | outbound | HTTP | 127.0.0.1:8788 | yes |
| HTTP bridge (`/health`, `/prompt`, `/chat`) | inbound | HTTP | `AGENT_VOICE_HTTP_PORT` | **yes** |
| SID avatar clip (`sid-render/delivery/1`) | outbound | HTTP | SID's port, e.g. 8790 | yes |
| Model download, first start only | outbound | HTTPS | 443 | no |

Bridge proof (`start_http_server` + `ss -lntp`):

```
LISTEN 0 2048 127.0.0.1:8797 0.0.0.0:* users:(("python",pid=…))
GET http://127.0.0.1:8797/health -> {"status":"ok","card_id":"deploy","backend":"echo"}
GET http://169.254.0.21:8797/health -> Connection refused   # non-loopback peer
```

ICE servers in that run: `['stun:stun.l.google.com:19302']` (the local TURN
creds service was not running, so no TURN entry was added).

## First start is not instant

`python -m agent_voice` downloads the Moonshine STT models (and the Piper
voice bundle) into `~/.cache/moonshine_voice` on first run. Measured here:
the process was still fetching ~100 MB+ two minutes in on this link, with
no bridge listening yet. Consequence for deployment: a readiness check
must wait for the bridge (or for "VoiceEndpoint live as …" in the log),
not for the process to exist. Pre-seeding the cache makes it instant.

## Env names needed to run (names only, never values)

Minimum to answer calls:

- `AGENT_VOICE_SECKEY` (or the state file in `AGENT_VOICE_STATE`)
- `AGENT_VOICE_RELAYS`
- `AGENT_VOICE_CARD`
- `AGENT_VOICE_BACKEND` (+ `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` for a
  real backend; `echo` for smoke tests)

Optional but commonly set:

- `AGENT_VOICE_ICE_SERVERS` (unset = Google STUN), `AGENT_VOICE_HTTP_PORT`
  + `AGENT_VOICE_HTTP_BRIDGE=loopback|off`
- `AGENT_VOICE_SESSION_GRACE_SECONDS`, `AGENT_VOICE_ALLOW_LEGACY_ONELAYER`
- `AGENT_VOICE_VIDEO=off|test|camera|avatar`, `AGENT_VOICE_AVATAR_SOURCE`,
  `SID_CLIP_URL`, `SID_CLIP_TOKEN`
- `AGENT_VOICE_REQUIRE_ACTING_HASH`, `AGENT_VOICE_VERIFY_BINDING`

Full list: `docs/connection-contract.md`.

## Commands used for these facts

```
# live call socket/port capture
python /tmp/deploy_facts.py            # endpoint + loopback caller, then ss -tunap
# bridge bind + reachability
python /tmp/bridge_probe.py            # start_http_server(8797) + ss -lntp + curl
# readiness behaviour (first start)
AGENT_VOICE_SECKEY=… AGENT_VOICE_RELAYS=wss://relay.primal.net \
  AGENT_VOICE_BACKEND=echo AGENT_VOICE_HTTP_PORT=8799 \
  AGENT_VOICE_HTTP_BRIDGE=loopback python -m agent_voice   # observed: model download first
```

## Known deployment limits

- Cross-NAT media works only with a reachable TURN server; the local
  creds service at 127.0.0.1:8788 supplies it. Without TURN the host
  answers on its own address (same-LAN callers only).
- Cross-network / two-device proof remains blocked-physical (no second
  device here).
- The avatar path needs SID's `sid_render_adapters` package installed (it
  is not in the shared venv yet) plus `SID_CLIP_URL`/`SID_CLIP_TOKEN`.
- No inbound port is required for calls, so no firewall hole for media:
  only the bridge (loopback) and outbound 443/UDP are used.
