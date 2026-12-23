# Session-management contract — proposal (agent-voice side)

Status: **PROPOSED**, written by Agent-Voice for the OpenBot runtime.
Nothing here is implemented against another repo yet: this is the diff
agent-voice needs so a WebRTC call can be bound to a *customer session*
(session id, tenant, SID id) instead of only to a CARD.

Owner of the runtime side: OpenBot (main connection layer). Owner of the
call side: agent-voice. Interface comments go through Bino.

## What exists today

| Piece | Where | Notes |
|---|---|---|
| Endpoint identity | `AGENT_VOICE_SECKEY` / state file | one npub per business |
| CARD grounding | `AGENT_VOICE_CARD` → `session_context.resolve_session_context` | `card_id`, `acting_hash`, `memory_namespace = mem/card/<card_id>/` |
| Call session id | `endpoint.SessionRecord.session_id` | minted per call, survives a dropped peer for the grace window |
| Session outcome | `CardMemory.append_learning` | one line per finished session, best-effort |
| Health | `GET /health` → `{status, card_id, backend}` | loopback bridge only |

Missing for a real customer session: who the customer is (tenant),
which rendered persona answered (SID id), and a place to read/write
session state that is not "the last 20 turns in RAM".

## Proposed contract (v0)

Three additive pieces. None of them change signalling or media.

### 1. Call-start context (OpenBot → agent-voice, read)

Looked up by the endpoint when a verified offer arrives, before the
prompt is built. Same shape as the existing session context, one level
up:

```json
{
  "tenant_id": "acme",
  "card_id": "acme-front-desk",
  "acting_hash": "sha256:…",
  "sid_id": "sid_acme-front-desk",
  "session_namespace": "mem/tenant/acme/sessions/",
  "greeting": "optional per-session opening line"
}
```

- `tenant_id` — the customer this call belongs to. The endpoint never
  guesses it from the caller.
- `sid_id` — underscore form `sid_<slug>` (canonical identity-binding
  contract, OMO `9cf5108`, refuses the colon form; a colon id is normalised
  at the boundary). Which avatar/persona answered, so the avatar track and the
  memory namespace agree (see `docs/ports-audit.md`, `avatar_render`).
- `session_namespace` — where durable session state may be written. The
  endpoint keeps `mem/card/<card_id>/` as the default; this field only
  *adds* a tenant-scoped location.
- Unknown or missing fields degrade, never fail: no `sid_id` means
  audio-only (already the behaviour), no `tenant_id` means "card-only
  session", same as today.

Transport, in order of preference:

1. `GET /session/{card_id}` on the OpenBot side, called at call start by
   the endpoint (loopback, service token).
2. Fallback: `AGENT_VOICE_SESSION_CONTEXT` env pointing at a JSON file,
   read at startup and re-read on `SIGHUP` — for hosts where OpenBot is
   not next to the endpoint.

### 2. Session events (agent-voice → OpenBot, write)

One bounded event per session, posted at session end (and optionally at
resume), so the runtime can bill, audit and roll up:

```json
{
  "session_id": "…",
  "tenant_id": "acme",
  "card_id": "acme-front-desk",
  "sid_id": "…",
  "started_at": "2026-12-14T09:00:00Z",
  "ended_at": "2026-12-14T09:04:12Z",
  "end_reason": "hangup | peer failed | grace expired",
  "turns": 6,
  "resumed": true,
  "media": {"audio": true, "video": false, "video_blocker": "no avatar source"}
}
```

`end_reason` and `media.video_blocker` are the honest fields: they are
what the endpoint actually knows, and the place where "no camera / no
renderer" becomes a visible number instead of a log line.

### 3. Resume lookup (agent-voice → OpenBot, read)

Already implemented locally with a grace window
(`AGENT_VOICE_SESSION_GRACE_SECONDS`, default 120 s). For a session that
outlives the grace window, the endpoint needs to ask the runtime whether
a session id is still resumable:

`GET /session/{session_id}/status → {"resumable": true, "expires_at": "…"}`

Until this exists, a resume outside the grace window starts a fresh
session (fail closed, greeting again) — which is the current, honest
behaviour.

## Session id and resume semantics (implemented)

Already in this repo, and what the runtime should expect on the wire:

| Signal | Field | Meaning |
|---|---|---|
| answer | `reason: "session:<session_id>"` | the id the caller may resume |
| offer | `reason: "resume:<session_id>"` | continue that session, same verified sender only |
| hangup | `reason: free text` | explicit end, no grace window |

Rules the endpoint enforces, all fail-closed:

- resume requires the same authenticated inner-seal sender as the
  original offer; a stranger with a valid session id gets a new session
- resume needs an open grace window; otherwise a new session is created
- a resumed session keeps its CARD memory and last ≤20 turns, and never
  greets twice
- explicit hangup ends the session immediately (no grace)

## What the runtime must not do

- Never hand the endpoint a caller identity: caller identity comes from
  the verified inner seal of the gift wrap, always.
- Never ask for video that no renderer can produce: set
  `AGENT_VOICE_VIDEO=off` (default) and report the blocker through the
  session event above. `AGENT_VOICE_VIDEO=placeholder` is a separate explicit
  opt-in free local AI-labelled orb, never an automatic claim that a SID
  renderer is present.

## Open questions for Bino

1. Is `session_namespace` the runtime's or the card compiler's to name?
2. Should the session event be HTTP, a Nostr DM to the runtime's key, or
   a shared-database row? (agent-voice already reaches OpenBot-local
   HTTP for `/turn-creds`, so loopback HTTP is the cheapest.)
3. Does `tenant_id` belong to the CARD (compiled) or to the runtime
   provisioning (env)? Both work for the endpoint; only one should be
   authoritative.
