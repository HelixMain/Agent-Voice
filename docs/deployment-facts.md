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
- `AGENT_VOICE_CARD` (required: startup refuses with exit 2 if unset,
  missing, unreadable, unsupported or lacking `identity.name`)
- `AGENT_VOICE_BACKEND` (+ `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` for a
  real backend; `echo` for smoke tests)

Optional but commonly set:

- `AGENT_VOICE_ICE_SERVERS` (unset = Google STUN), `AGENT_VOICE_HTTP_PORT`
  + `AGENT_VOICE_HTTP_BRIDGE=loopback|off`
- `AGENT_VOICE_SESSION_GRACE_SECONDS`, `AGENT_VOICE_ALLOW_LEGACY_ONELAYER`
- `AGENT_VOICE_VIDEO=off|test|camera|avatar|placeholder` (aliases
  `mock|mocked`; `placeholder` is the built-in zero-spend AI-labelled orb),
  `AGENT_VOICE_AVATAR_SOURCE`, `SID_CLIP_URL`, `SID_CLIP_TOKEN`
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

## §14 deploy-safety check (measured, this host)

Repeatable in three phases, each run individually; run them in a fresh
temp dir + fresh venv and delete both afterwards (disk is tight).

1. **Clean install.** Fresh venv, follow the README exactly:
   `pip install -r requirements.txt` (exit 0), then
   `pip install -e '.[dev]'` (exit 0; a runtime-only install has no
   pytest, by design, and the README now says so with the command).
   Findings fixed by test: `piper-tts` and `openai` were missing from
   the documented install, so a fresh deployment could neither speak
   nor answer with the default backend while the suite stayed green
   (both are lazily imported). Suite in the fresh venv:
   **194 passed, 1 skipped** (avatar tests skip by name without SID's
   optional `sid-render-adapters`); pronunciation smoke 12/12;
   unittest 6 OK. Endpoint start from the fresh install reached
   "VoiceEndpoint live" + relay subscribe with the documented env.
2. **Upgrade.** Previous commit (`2b76a04`) installed + tested in one
   venv (175 passed, 1 skipped), then upgraded in place to the next
   commit, reinstall exit 0, suite green again. State carry-over is
   also unit-proven (`tests/test_failure_recovery.py`): a `seckey`
   state file written by the old code loads under the new code with
   the same key/npub and the file byte-identical afterwards (checked
   against archived old `src/`), and a corrupt state file is refused
   with `ValueError`, never silently replaced by a new identity.
3. **Failure recovery.** `tests/test_failure_recovery.py` proves the
   avatar-outage path end to end: renderer absent -> call answered
   audio-only, video m-line refused (port 0), zero video frames, exact
   blocker logged; renderer registered in-process -> the NEXT call on
   the same endpoint negotiates real video, no restart. Broken
   identity config now refuses by name at startup
   (`agent-voice: invalid identity key: ...`, exit 2, no traceback)
   instead of crashing raw or inventing a key.

Limits of this check: no second device / cross-NAT proof (no TURN
client call made here), no live public-relay call in the §14 run
itself (endpoint reached relay-subscribe only), and the invite gate
remains off unless `AGENT_VOICE_REQUIRE_INVITE=1` is set.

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
