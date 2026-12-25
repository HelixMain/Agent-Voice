"""VoiceEndpoint: Nostr-signaled WebRTC voice endpoint.

Subscribes to Nostr relays for gift-wrapped call offers (NIP-17, kind:1059),
performs the WebRTC handshake via aiortc, and streams audio.

Signaling message format comes from agent-phone's signaling module.
Nostr transport uses minipae's crypto + a direct websockets subscription
with NIP-42 AUTH support for relays that require authentication.
"""
from __future__ import annotations

import asyncio
import collections
import dataclasses
import hashlib
import json
import logging
import os
import secrets
import time

log = logging.getLogger(__name__)

from . import caller_auth as auth
from .caller_auth import REFUSAL_PREFIX

try:
    from agent_phone import Identity, SignalType, parse_signal
    from agent_phone.signaling import CallSession, build_ice
    import minipae
    HAS_SIGNALING = True
except ImportError:
    HAS_SIGNALING = False
    log.warning("agent-phone/minipae not installed; signaling disabled")

try:
    from . import fast_crypto
    fast_crypto.install()
except Exception as _e:  # pragma: no cover - optional speedup only
    log.debug("fast crypto init skipped: %s", _e)

try:
    # P0-1: authenticated-sender parser. `unwrap_gift_wrap_verified` returns
    # the seal signer (nip17-seal) or direct wrap signer (legacy-direct) -
    # never the throwaway outer wrap key of a 3-layer gift wrap - together
    # with the decrypted plaintext, so one decrypt gives both the signal and
    # an invite token riding beside it. If this API is unavailable we fail
    # closed in _handle_event (never guess caller from event["pubkey"]).
    from agent_phone import unwrap_gift_wrap_verified
    from agent_phone.signaling import Signal, build_signal_wrap
    HAS_VERIFIED_PARSER = True
except ImportError:
    unwrap_gift_wrap_verified = None  # type: ignore[assignment]
    Signal = None  # type: ignore[assignment]
    HAS_VERIFIED_PARSER = False
    log.warning("agent-phone unwrap_gift_wrap_verified unavailable; "
                "signalling will fail closed (no sender routing)")

try:
    from aiortc import RTCPeerConnection, RTCSessionDescription
    HAS_AIORTC = True
except ImportError:
    HAS_AIORTC = False
    log.warning("aiortc not installed; media disabled")

KIND_GIFT_WRAP = 1059
KIND_AUTH = 22242

# Legacy one-layer ("legacy-direct") gift wraps: accepted during migration
# only. AGENT_VOICE_ALLOW_LEGACY_ONELAYER=0/false/no (or any invalid value,
# fail closed) rejects them; =1/true/yes accepts explicitly; unset accepts
# with a loud warning until the phase-out date, after which unset rejects.
LEGACY_ONELAYER_PHASEOUT = "2027-01-01"

# --- session recovery (Wave 1 item 1) ---------------------------------------
# A live call is bound to a *session*, not to one peer connection. When the
# WebRTC peer drops (network change, browser tab throttled, ICE failure) the
# endpoint keeps the session - id, caller binding, CARD memory and the last
# turns of conversation - for a grace window, and a caller that reconnects
# with `reason="resume:<session_id>"` on a fresh offer continues the SAME
# session instead of starting a new one (so the greeting is not repeated).
# The session id is handed to the caller in the answer:
# reason="session:<session_id>".
#
# AGENT_VOICE_SESSION_GRACE_SECONDS: unset = 120s; 0 disables recovery
# (a drop closes the session immediately); a non-numeric or negative value
# fails closed to 0.
SESSION_GRACE_ENV = "AGENT_VOICE_SESSION_GRACE_SECONDS"
DEFAULT_SESSION_GRACE = 120.0
MAX_SESSION_GRACE = 3600.0
RESUME_PREFIX = "resume:"
SESSION_PREFIX = "session:"


def _session_grace_seconds() -> float:
    """Grace window for a dropped peer, in seconds. Invalid -> 0 (fail closed)."""
    raw = os.environ.get(SESSION_GRACE_ENV, "").strip()
    if not raw:
        return DEFAULT_SESSION_GRACE
    try:
        value = float(raw)
    except ValueError:
        log.warning("%s=%r is not a number; session recovery disabled",
                    SESSION_GRACE_ENV, raw)
        return 0.0
    if value < 0 or value != value:  # negative or NaN
        log.warning("%s=%r invalid; session recovery disabled",
                    SESSION_GRACE_ENV, raw)
        return 0.0
    return min(value, MAX_SESSION_GRACE)


def _resume_target(reason: str | None) -> str | None:
    """Session id a caller asks to resume (offer reason 'resume:<id>')."""
    if not reason or not reason.startswith(RESUME_PREFIX):
        return None
    sid = reason[len(RESUME_PREFIX):].strip()
    return sid or None


@dataclasses.dataclass
class SessionRecord:
    """One call session, survives peer-connection loss for the grace window."""
    session_id: str
    caller_hex: str
    card: dict
    created_at: float
    last_seen: float
    greeted: bool = False
    turns: list = dataclasses.field(default_factory=list)
    pipeline: object | None = None
    call_id: str | None = None
    grace_deadline: float | None = None
    expiry_task: object | None = None
    finished: bool = False
    greet: object | None = None  # per-peer-connection greeting closure
    # Identity binding is part of the session, not just of the call: a
    # resume must come from the same pubkey that opened it, even if the
    # call_id is new. caller_pubkey is the verified seal signer bytes.
    caller_pubkey: bytes | None = None
    identity_rule: str = ""     # "binding_verified" | "nostr_only" | "binding_off"
    # True when this session was opened with a valid invite token. A resume
    # from the same verified caller of an admitted session needs no second
    # token (a single-use token must not make reconnection impossible).
    invite_admitted: bool = False

    HISTORY_LIMIT = 20

    def touch(self) -> None:
        self.last_seen = time.time()

    def record_turn(self, user: str, assistant: str) -> None:
        self.turns.append((user, assistant))
        overflow = len(self.turns) - self.HISTORY_LIMIT
        if overflow > 0:
            del self.turns[:overflow]
        self.last_seen = time.time()

    @property
    def in_grace(self) -> bool:
        return self.grace_deadline is not None and not self.finished


# Sentinel: this offer was refused and must not create a session/peer at all.
_REFUSED = object()


def _legacy_onelayer_authorized() -> bool:
    import datetime as _dt
    raw = os.environ.get("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", "").strip().lower()
    if raw in ("1", "true", "yes"):
        return True
    if raw in ("0", "false", "no"):
        return False
    if raw == "":
        return _dt.date.today().isoformat() < LEGACY_ONELAYER_PHASEOUT
    return False  # invalid value: fail closed

# ICE servers for outbound peer connections. AGENT_VOICE_ICE_SERVERS
# (comma-separated URLs) overrides the default; "none" disables the env list.
# The endpoint runs on a public host, so host candidates are ready immediately;
# adding public STUN here made aiortc block setLocalDescription(answer) for the
# 5 s STUN gather timeout on every call (measured connect delay). The caller
# still gathers srflx candidates and the local TURN (when configured) is tried
# first. Set AGENT_VOICE_ICE_SERVERS explicitly to opt back into STUN.
DEFAULT_ICE_SERVERS = []
ICE_SERVERS_ENV = "AGENT_VOICE_ICE_SERVERS"


def _local_turn_server():
    """Authenticated TURN server from the legacy host-local creds service, if any.

    The endpoint itself is on a public host and only needs immediate host
    candidates in its answer; callers (behind NAT) get TURN credentials from
    /turn-creds and may use their own relay candidate to reach this public
    host. Waiting for an agent-side TURN allocation delayed the answer by
    ~1.9s, so this only uses the explicit 127.0.0.1:8788 service.
    """
    from aiortc import RTCIceServer
    import urllib.request as _ur, json as _json
    try:
        with _ur.urlopen("http://127.0.0.1:8788/turn-creds", timeout=0.5) as _r:
            _d = _json.loads(_r.read())
        return RTCIceServer(urls=_d["urls"], username=_d["username"],
                            credential=_d["credential"])
    except Exception:
        return None


def _ice_servers() -> list:
    """ICE server list for a new peer connection: local TURN (if the
    creds service answers) plus AGENT_VOICE_ICE_SERVERS, defaulting to
    DEFAULT_ICE_SERVERS (a public STUN) when the env var is unset."""
    from aiortc import RTCIceServer
    servers = []
    turn = _local_turn_server()
    if turn is not None:
        servers.append(turn)
    raw = os.environ.get(ICE_SERVERS_ENV)
    urls = DEFAULT_ICE_SERVERS if raw is None else \
        [u.strip() for u in raw.split(",") if u.strip() and u.strip().lower() != "none"]
    servers.extend(RTCIceServer(urls=u) for u in urls)
    return servers


def _nip42_event(challenge: str, relay_url: str, seckey: bytes) -> dict:
    """Build and sign a NIP-42 AUTH event (kind:22242).

    The relay URL in the AUTH tag MUST match what the relay sees as its own
    URL — which is {scheme}://{Host-header}, NOT the nginx-prefixed path.
    Strip the path so wss://relay.example/relay -> wss://relay.example.
    """
    # Strip path: relay_url may have a /relay prefix added by nginx for routing
    # but the relay verifies against scheme+host only (no path).
    from urllib.parse import urlparse, urlunparse
    parsed = urlparse(relay_url)
    relay_url_for_auth = urlunparse((parsed.scheme, parsed.netloc, "", "", "", ""))
    content = ""
    tags = [["relay", relay_url_for_auth], ["challenge", challenge]]
    # minipae.sign_event returns a full Nostr event dict
    return minipae.sign_event(KIND_AUTH, content, tags, seckey)


async def subscribe_calls(relay: str, our_pubkey_hex: str,
                          seckey: bytes | None = None):
    """Yield kind:1059 gift-wrap events addressed to us, live.

    Handles NIP-42 AUTH challenge if the relay requires it.
    Raises RuntimeError if relay demands AUTH and no seckey supplied.
    """
    from websockets.asyncio.client import connect as ws_connect
    from websockets.exceptions import ConnectionClosed

    filt = {"kinds": [KIND_GIFT_WRAP], "#p": [our_pubkey_hex], "limit": 100}
    filt["since"] = int(time.time()) - 2
    sub_id = "agent-voice-calls"

    async with ws_connect(
        relay, open_timeout=15, max_size=10 * 1024 * 1024,
        ping_interval=20, ping_timeout=20,
    ) as ws:
        # NIP-42: relay may send AUTH challenge immediately on connect (before
        # we issue REQ). Handle it before subscribing — sending REQ first on a
        # relay that requires pre-auth leads to CLOSED with auth-required.
        try:
            first_raw = await asyncio.wait_for(ws.recv(), timeout=2)
            first_msg = json.loads(first_raw)
            if first_msg[0] == "AUTH":
                challenge = first_msg[1]
                if seckey is None:
                    raise RuntimeError(
                        f"relay {relay} requires NIP-42 AUTH but no seckey supplied")
                auth_event = _nip42_event(challenge, relay, seckey)
                await ws.send(json.dumps(["AUTH", auth_event]))
                ok_raw = await asyncio.wait_for(ws.recv(), timeout=10)
                ok = json.loads(ok_raw)
                if ok[0] == "OK" and ok[2]:
                    log.info(f"NIP-42 AUTH accepted by {relay} (pre-REQ)")
                else:
                    log.warning(f"NIP-42 AUTH rejected by {relay}: {ok}")
            # Non-AUTH initial message is buffered back for the main loop
            else:
                # stash it so the loop sees it
                _initial = first_msg
                async def _patched_recv():
                    return first_raw
                # We will re-inject it below
        except asyncio.TimeoutError:
            pass  # relay sent nothing yet; proceed with REQ normally

        await ws.send(json.dumps(["REQ", sub_id, filt]))
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=None)
            msg = json.loads(raw)
            if msg[0] == "AUTH":
                challenge = msg[1]
                if seckey is None:
                    raise RuntimeError(
                        f"relay {relay} requires NIP-42 AUTH but no seckey supplied")
                auth_event = _nip42_event(challenge, relay, seckey)
                await ws.send(json.dumps(["AUTH", auth_event]))
                # Wait for OK confirming auth acceptance
                ok_raw = await asyncio.wait_for(ws.recv(), timeout=10)
                ok = json.loads(ok_raw)
                if ok[0] == "OK" and ok[2]:
                    log.info(f"NIP-42 AUTH accepted by {relay}")
                    # Re-issue REQ — relay may have dropped the first one
                    await ws.send(json.dumps(["REQ", sub_id, filt]))
                else:
                    log.warning(f"NIP-42 AUTH rejected by {relay}: {ok}")
            elif msg[0] == "CLOSED":
                machine_msg = msg[2] if len(msg) > 2 else ""
                if "auth-required" in machine_msg.lower():
                    raise RuntimeError(
                        f"relay {relay} closed sub: auth-required")
                log.warning(f"relay {relay} closed sub: {machine_msg}")
                break
            elif msg[0] == "EVENT" and msg[1] == sub_id:
                yield msg[2]
            # EOSE / NOTICE: ignore, stay open for live events


class _RelayPublisher:
    """One persistent outbound websocket per relay.

    minipae.publish() opens a fresh TCP+TLS websocket for every event, which
    cost ~1-2 s for the call answer on Contabo. Keeping the connection open
    and matching OK replies by event id turns that into a single send.
    """

    def __init__(self, relay: str, seckey: bytes | None = None):
        self.relay = relay
        self.seckey = seckey
        self._ws = None
        self._lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None
        self._closed = False

    async def _reader_loop(self, ws):
        try:
            while True:
                raw = await ws.recv()
                msg = json.loads(raw)
                if msg[0] == "OK":
                    fut = self._pending.get(msg[1])
                    if fut is not None and not fut.done():
                        fut.set_result({
                            "ok": bool(msg[2]) if len(msg) > 2 else False,
                            "message": msg[3] if len(msg) > 3 else "",
                            "id": msg[1],
                        })
                elif msg[0] == "AUTH" and self.seckey is not None:
                    try:
                        ev = _nip42_event(msg[1], self.relay, self.seckey)
                        await ws.send(json.dumps(["AUTH", ev]))
                    except Exception as e:
                        log.debug("publisher AUTH failed on %s: %s", self.relay, e)
                elif msg[0] == "NOTICE":
                    log.debug("publisher NOTICE from %s: %s", self.relay, msg[1:])
        except Exception as e:
            if not self._closed:
                log.debug("publisher reader %s closed: %s", self.relay, e)
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError("relay connection closed"))
            self._pending.clear()
            if self._ws is ws:
                self._ws = None

    async def _ensure(self):
        ws = self._ws
        if ws is not None:
            return ws
        async with self._lock:
            if self._ws is not None:
                return self._ws
            from websockets.asyncio.client import connect as ws_connect
            ws = await ws_connect(
                self.relay, open_timeout=5, max_size=10 * 1024 * 1024,
                ping_interval=20, ping_timeout=20)
            self._ws = ws
            self._reader = asyncio.create_task(self._reader_loop(ws))
            return ws

    async def close(self):
        self._closed = True
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self._reader is not None:
            self._reader.cancel()

    async def send(self, event: dict) -> None:
        """Send EVENT and leave the OK check to a background callback."""
        loop = asyncio.get_running_loop()
        ws = await self._ensure()
        eid = event["id"]
        fut = loop.create_future()
        self._pending[eid] = fut

        def _done(f):
            self._pending.pop(eid, None)
            if f.cancelled():
                return
            err = f.exception()
            if err is not None:
                log.warning("publish to %s failed: %s", self.relay, err)
                return
            if not f.result().get("ok"):
                log.warning("relay %s rejected event: %s", self.relay,
                            f.result().get("message"))

        fut.add_done_callback(_done)
        try:
            await ws.send(json.dumps(["EVENT", event]))
        except Exception:
            self._pending.pop(eid, None)
            if not fut.done():
                fut.cancel()
            raise

    async def publish(self, event: dict, timeout: float = 2.5) -> dict:
        loop = asyncio.get_running_loop()
        for attempt in range(2):
            ws = await self._ensure()
            fut = loop.create_future()
            self._pending[event["id"]] = fut
            try:
                await ws.send(json.dumps(["EVENT", event]))
                result = await asyncio.wait_for(fut, timeout=timeout)
            finally:
                self._pending.pop(event["id"], None)
            msg = str(result.get("message") or "").lower()
            if (not result.get("ok") and attempt == 0
                    and "auth-required" in msg):
                await asyncio.sleep(0.15)
                continue
            return result
        return result


class VoiceEndpoint:
    """A sovereign voice endpoint: Nostr in, WebRTC out."""

    def __init__(self, identity: "Identity", relays: list[str],
                 seckey: bytes | None = None,
                 card: dict | None = None, agent_backend: str = "deepseek",
                 agent_system: str | None = None,
                 card_memory=None, session_context=None,
                 binding_state: str | None = None,
                 invite_gate=None):
        if not HAS_SIGNALING:
            raise RuntimeError("agent-phone + minipae are required")
        if not HAS_AIORTC:
            raise RuntimeError("aiortc is required")
        self.identity = identity
        self.relays = relays
        self.seckey = seckey
        self.card = card
        self.agent_backend = agent_backend
        self.agent_system = agent_system
        # Per-card memory (mem/card/<id>/*). Optional; None disables it.
        self.card_memory = card_memory
        self.session_context = session_context
        if self.card_memory is None and session_context is not None \
                and getattr(session_context, "card_id", ""):
            # Standalone endpoint use: derive the same per-card memory the
            # session context resolved at startup.
            from .card_memory import CardMemory
            self.card_memory = CardMemory(session_context.card_id)
        # call_id -> authenticated sender pubkey hex (inner seal signer).
        # Set on a verified OFFER; ICE/HANGUP must match it (P0-1).
        self.callers: dict[str, str] = {}
        self._call_started: dict[str, float] = {}
        self.sessions: dict[str, CallSession] = {}
        # session_id -> SessionRecord (survives a dropped peer for the grace
        # window) and call_id -> session_id for the calls currently up.
        self.session_records: dict[str, SessionRecord] = {}
        self._call_session: dict[str, str] = {}
        # Identity rule for this endpoint: decided once at startup from the
        # published CARD binding, then applied to every offer before any
        # media object exists (see _refuse). binding_state is the startup
        # result from card_binding.binding_state: verified|mismatch|absent|
        # unreachable|None (not checked).
        self.binding_state = binding_state
        # Authorisation gate for the browser door (invite tokens). None or a
        # gate with required=False keeps today's behaviour: sender identity
        # is verified per signal, but any verified caller may open a call.
        self.invite_gate = invite_gate
        log.info("invite gate: %s", "required"
                 if getattr(invite_gate, "required", False)
                 else "off (any verified caller may open a call)")
        # An explicit binding_state means a hash existed to be checked, even
        # when the caller passed the card without a session context.
        self.identity_verdict = auth.verdict(
            binding_state,
            has_acting_hash=bool(getattr(session_context, "acting_hash", None))
            or binding_state in ("verified", "mismatch"),
            verify_enabled=auth.verify_binding_enabled(),
            require_hash=auth._flag(auth.REQUIRE_HASH_ENV))
        log.info("caller identity rule: %s%s", self.identity_verdict.rule,
                 f" ({self.identity_verdict.detail})"
                 if self.identity_verdict.detail else "")
        # Refusals are structured and countable: code -> count, plus the
        # last few entries for inspection. No SDP, session id or card data.
        self.refusal_counts: dict[str, int] = {}
        self.refusals: list[dict] = []
        self.turn_reports: list[tuple[str, str, str]] = []  # (sid, user, reply) audit trail
        self.peer_connections: dict[str, RTCPeerConnection] = {}
        self._publish_tasks: set = set()
        self._publishers = {r: _RelayPublisher(r, self.seckey) for r in relays}
        # Verified trickle candidates that arrive just before the offer binds
        # the call (mobile browsers emit ICE while the offer is still on the
        # relay). Kept briefly and applied only for the same verified sender.
        self._pre_offer_ice: dict[str, list[tuple[float, str, object]]] = {}
        self._seen_event_ids: set[str] = set()
        self._seen_event_order: collections.deque = collections.deque()
        self._running = False

    def _buffer_pre_offer_ice(self, sig, sender_hex: str) -> None:
        now = time.time()
        bucket = self._pre_offer_ice.setdefault(sig.call_id, [])
        bucket.append((now, sender_hex, sig))
        bucket[:] = [item for item in bucket if now - item[0] <= 15.0][-64:]
        if len(self._pre_offer_ice) > 512:
            for cid in list(self._pre_offer_ice):
                if all(now - item[0] > 15.0 for item in self._pre_offer_ice[cid]):
                    self._pre_offer_ice.pop(cid, None)

    async def _refuse(self, call_id: str, caller_pubkey: bytes | None,
                      code: str, detail: str = "", notify: bool = True) -> None:
        """Refuse a call/signal, structured and countable.

        Order matters for the promise we make: no media object exists yet
        when this is called, so nothing is negotiated, no SDP is produced
        and no session is created. If the sender's identity was verified we
        can tell them why with a HANGUP carrying `reason="refused:<code>"`
        (the same shape the one-layer browser caller already reads). With no
        verified sender there is nobody to encrypt to, so the refusal is
        local only: counted, logged, and never answered.
        """
        self.refusal_counts[code] = self.refusal_counts.get(code, 0) + 1
        entry = {"call_id": call_id[:16], "code": code,
                 "sender": (caller_pubkey.hex()[:16] if caller_pubkey else ""),
                 "ts": time.time()}
        self.refusals.append(entry)
        del self.refusals[:-50]
        who = caller_pubkey.hex()[:12] + "..." if caller_pubkey else "unknown sender"
        log.warning("refused call %s... from %s: %s%s", call_id[:8], who, code,
                    f" ({detail})" if detail else "")
        if not notify:
            # Counted and logged locally only. Used for pre-offer ICE: a
            # browser trickles candidates while its offer is still in
            # flight, so early ICE is a race, not a refusal-worthy act -
            # and a terminal refusal hangup would make the caller page
            # abandon a call that is about to be answered.
            return
        if caller_pubkey is None or not HAS_VERIFIED_PARSER:
            return
        try:
            event = build_signal_wrap(
                self.identity, caller_pubkey,
                json.dumps({"type": SignalType.HANGUP.value,
                            "call_id": call_id,
                            "reason": f"{REFUSAL_PREFIX}{code}"}))
            await self._publish(event)
        except Exception as e:  # a refusal that cannot be sent stays local
            log.warning("could not send refusal %s: %s", code, e)

    def _identity_allows_calls(self) -> bool:
        """Whether this endpoint answers calls under its CARD identity rule."""
        return self.identity_verdict.allow

    def _load_card_memory(self) -> dict:
        """Load this card's remembered entries. Never raises, never blocks a call."""
        if self.card_memory is None:
            return {}
        try:
            return self.card_memory.load() or {}
        except Exception as e:
            log.warning(f"card memory load failed: {e}")
            return {}

    async def _publish(self, event: dict) -> None:
        """Send a signed event over the persistent relay sockets.

        We only wait until the EVENT frame is written (usually a few ms);
        relay OK acknowledgements are validated and logged in the background.
        Waiting for OK used to add ~0.8-2 s to every answer.
        """
        if not self.relays:
            return
        send_wait = 0.15
        raw = os.environ.get("AGENT_VOICE_PUBLISH_WAIT_SECONDS", "").strip()
        if raw:
            try:
                send_wait = max(0.1, float(raw))
            except ValueError:
                pass

        async def one(relay: str) -> None:
            pub = self._publishers.get(relay)
            try:
                if pub is not None:
                    await asyncio.wait_for(pub.send(event), timeout=2.0)
                else:
                    await asyncio.wait_for(
                        minipae.publish(relay, event), timeout=6.0)
            except Exception as e:
                log.warning("publish to %s failed: %s", relay, e)

        tasks = []
        for relay in self.relays:
            t = asyncio.create_task(one(relay))
            self._publish_tasks.add(t)
            t.add_done_callback(self._publish_tasks.discard)
            tasks.append(t)
        await asyncio.wait(tasks, timeout=send_wait)

    async def _handle_event(self, event: dict) -> None:
        """Decrypt one gift-wrap and dispatch by signal type.

        Routing is by the AUTHENTICATED inner sender (audit P0-1):
        `unwrap_gift_wrap_verified` returns the kind:13 seal signer for proper
        NIP-17 (layer "nip17-seal", rumor author cross-checked against
        the seal inside agent-phone) or the direct signer for legacy
        one-layer wraps. The outer kind:1059 event["pubkey"] is a
        throwaway key on 3-layer wraps and is NEVER used as the caller.
        OFFER binds call_id -> verified sender; ICE/HANGUP must present
        the same verified sender or they are dropped. With no verified
        parser available, fail closed: drop every event.
        """
        eid = event.get("id") if isinstance(event, dict) else None
        if eid:
            if eid in self._seen_event_ids:
                return
            self._seen_event_ids.add(eid)
            self._seen_event_order.append(eid)
            if len(self._seen_event_order) > 2048:
                old = self._seen_event_order.popleft()
                self._seen_event_ids.discard(old)
        if not HAS_VERIFIED_PARSER or unwrap_gift_wrap_verified is None:
            self.refusal_counts[auth.UNVERIFIED_SENDER] = \
                self.refusal_counts.get(auth.UNVERIFIED_SENDER, 0) + 1
            log.warning("dropping event fail-closed: unwrap_gift_wrap_verified "
                        "unavailable (agent-phone too old for P0-1 routing)")
            return
        try:
            unwrapped = unwrap_gift_wrap_verified(event, self.identity)
            sig = Signal.from_json(unwrapped.plaintext)
        except ValueError as e:
            # BIP-340 over the gift-wrap/seal chain failed, the wrap was not
            # addressed to us, or the rumor author does not match the seal.
            # There is no verified sender, so there is nobody to answer.
            self.refusal_counts[auth.UNVERIFIED_SENDER] = \
                self.refusal_counts.get(auth.UNVERIFIED_SENDER, 0) + 1
            log.warning(f"refused unverified signal: {e}")
            return
        sender_hex = unwrapped.sender_pubkey_hex
        layer = unwrapped.layer
        caller_pubkey = unwrapped.sender_pubkey
        # One decrypt gives the signal and anything riding beside it: the
        # invite token is an extra key in the same plaintext object, which
        # Signal.from_json intentionally does not keep.
        try:
            invite_payload = json.loads(unwrapped.plaintext).get("invite")
        except (ValueError, AttributeError):
            invite_payload = None

        if layer == "legacy-direct":
            if not _legacy_onelayer_authorized():
                await self._refuse(sig.call_id, caller_pubkey,
                                   auth.LEGACY_WRAP,
                                   f"one-layer wraps rejected (phase-out "
                                   f"{LEGACY_ONELAYER_PHASEOUT})")
                return
            log.warning(f"legacy one-layer signal accepted for call {sig.call_id[:8]}... "
                        f"(migration window, phase-out {LEGACY_ONELAYER_PHASEOUT}; "
                        f"set AGENT_VOICE_ALLOW_LEGACY_ONELAYER=0 to reject)")

        # Identity binding per call: the first verified OFFER owns the
        # call_id, and every later signal for that call must come from the
        # same pubkey - answer, ICE, hangup and resume alike. A different
        # pubkey is refused by code, not silently dropped, and never reaches
        # a peer connection, an ICE candidate or a session record.
        invite_admitted = False
        if sig.type is SignalType.OFFER:
            bound = self.callers.get(sig.call_id)
            if bound is not None and bound != sender_hex:
                await self._refuse(sig.call_id, caller_pubkey,
                                   auth.WRONG_SENDER,
                                   f"call bound to {bound[:12]}...")
                return
            # AUTHORISATION (not authentication): a verified npub with no
            # valid invite gets no answer, no peer connection, no session,
            # no greeting and no caller-binding row. The check runs BEFORE
            # self.callers is written, so a refusal leaves nothing behind.
            # A resume from the same verified caller of a session already
            # admitted with an invite is exempt: a single-use token must not
            # make reconnect recovery impossible.
            own_resume = self._resume_own_session(sig, sender_hex, caller_pubkey)
            if getattr(self.invite_gate, "required", False) and not own_resume:
                decision = self.invite_gate.admit(invite_payload)
                if not decision.allow:
                    await self._refuse(sig.call_id, caller_pubkey,
                                       decision.code, decision.detail)
                    return
                invite_admitted = True
            elif own_resume:
                invite_admitted = True
            self.callers[sig.call_id] = sender_hex
        else:
            bound = self.callers.get(sig.call_id)
            if bound is None:
                # Pre-offer ICE is dropped silently to the caller (counted for
                # audit), but buffered briefly so a mobile browser that starts
                # trickling before its offer lands still connects immediately.
                if sig.type is SignalType.ICE:
                    self._buffer_pre_offer_ice(sig, sender_hex)
                # Pre-offer ICE is dropped silently (counted, candidate not
                # applied yet, no binding created); every other unbound signal
                # still gets the named refusal. See _refuse(notify=False).
                await self._refuse(sig.call_id, caller_pubkey,
                                   auth.NO_BINDING,
                                   f"{sig.type.value} without a verified offer",
                                   notify=sig.type is not SignalType.ICE)
                return
            if bound != sender_hex:
                await self._refuse(sig.call_id, caller_pubkey,
                                   auth.WRONG_SENDER,
                                   f"call bound to {bound[:12]}...")
                return

        log.info(f"signal {sig.type.value} for call {sig.call_id[:8]}... "
                 f"from verified sender {sender_hex[:12]}... (layer={layer})")

        if sig.type is SignalType.OFFER:
            if invite_admitted:
                await self._answer_offer(sig, caller_pubkey, sender_hex,
                                         invite_admitted=True)
            else:
                # Keep the three-argument call shape for gate-off/old callers.
                await self._answer_offer(sig, caller_pubkey, sender_hex)
        elif sig.type is SignalType.HANGUP:
            await self._close_call(sig.call_id, reason=sig.reason or "")
        elif sig.type is SignalType.ICE:
            await self._add_ice(sig)
        # ANSWER: we only receive calls in v1, so a verified answer from the
        # bound caller is logged and ignored. From anyone else it was already
        # refused above (wrong_sender / no_binding) before reaching here.

    async def _answer_offer(self, sig, caller_pubkey: bytes,
                            sender_hex: str = "",
                            invite_admitted: bool = False) -> None:
        """Set up WebRTC for an offer, resuming a held session when asked.

        A fresh offer with reason='resume:<session_id>' from the SAME verified
        sender continues that session (id kept, context kept, greeting not
        repeated) while the grace window is open. Anything else - wrong
        sender, unknown session, expired window - starts a new session; a
        resume claim is never honoured across identities.
        """
        if sig.call_id in self.peer_connections:
            # Relay redelivery after a reconnect (subscription `since`
            # window) must not spawn a second pc/answer for the same call.
            log.warning(f"duplicate offer for call {sig.call_id[:8]}... ignored")
            return
        # Fail closed before any media/session object when the endpoint was
        # built without a CARD: never answer with a generic invented voice.
        if not isinstance(self.card, dict) or not self.card:
            await self._refuse(sig.call_id, caller_pubkey,
                               auth.CARD_MISSING,
                               "no CARD loaded — refusing to fabricate an identity")
            self.callers.pop(sig.call_id, None)
            return
        # CARD identity rule first: a call for a card this npub has not
        # bound (or has bound to a different hash) is refused before a
        # single media object, track or session record is created.
        if not self._identity_allows_calls():
            await self._refuse(sig.call_id, caller_pubkey,
                               self.identity_verdict.code or auth.BINDING_UNKNOWN,
                               self.identity_verdict.detail)
            self.callers.pop(sig.call_id, None)
            return
        record = await self._resume_session(sig, sender_hex, caller_pubkey)
        if record is _REFUSED:
            # A resume claim from another identity is refused outright: it
            # must not be downgraded into a fresh session for that caller.
            self.callers.pop(sig.call_id, None)
            return
        if record is None:
            record = SessionRecord(
                session_id=secrets.token_hex(8),
                caller_hex=sender_hex,
                card=dict(self.card or {}),
                created_at=time.time(), last_seen=time.time(),
                invite_admitted=invite_admitted)
            self.session_records[record.session_id] = record
            log.info("session %s created for call %s...",
                     record.session_id, sig.call_id[:8])
        else:
            log.info(f"session {record.session_id} resumed by call {sig.call_id[:8]}... "
                     f"({len(record.turns)} prior turn(s), greeting not repeated)")
        # The session record keeps the caller identity, so a resume is
        # judged on the session's own binding rather than on call state.
        if record.caller_pubkey is None:
            record.caller_pubkey = caller_pubkey
            record.identity_rule = self.identity_verdict.rule
        record.call_id = sig.call_id
        self._call_session[sig.call_id] = record.session_id
        session = CallSession(self.identity)
        session.on_signal(sig, caller_pubkey)
        self.sessions[sig.call_id] = session
        self._call_started[sig.call_id] = time.time()

        from aiortc import RTCConfiguration
        ice_cfg = RTCConfiguration(iceServers=_ice_servers())
        pc = RTCPeerConnection(configuration=ice_cfg)
        self.peer_connections[sig.call_id] = pc

        # Optional live transcript: the caller creates a WebRTC data channel
        # named "transcript" before its offer. Events stay inside the same
        # encrypted peer connection as the audio (never on a relay). Callers
        # without the channel still work unchanged.
        transcript_dc = None
        pending_transcript: list[str] = []

        def _send_transcript(event: dict) -> None:
            payload = json.dumps(event, separators=(",", ":"))
            dc = transcript_dc
            if dc is not None and getattr(dc, "readyState", "") == "open":
                try:
                    dc.send(payload)
                except Exception as e:
                    log.warning("transcript send failed for %s: %s",
                                sig.call_id[:8], e)
            elif len(pending_transcript) < 64:
                pending_transcript.append(payload)

        def _send_action(event: dict) -> None:
            """Deliver a CARD-bounded agent navigation/end-call action.

            The action rides the same encrypted transcript data channel as
            transcript events (never a relay), then an end_call schedules a
            Nostr hangup after queued goodbye audio has had time to finish.
            """
            payload = dict(event or {})
            payload.setdefault("type", "action")
            _send_transcript(payload)
            if payload.get("action") != "end_call":
                return

            async def _finish_after_goodbye():
                try:
                    deadline = time.time() + 8.0
                    while (outbound is not None
                           and outbound.queued_seconds() > 0.05
                           and time.time() < deadline
                           and not record.finished):
                        await asyncio.sleep(0.15)
                    if not record.finished:
                        await asyncio.sleep(0.35)
                    await self._end_call_by_agent(
                        sig.call_id, record, reason="agent ended call")
                except Exception as exc:
                    log.warning("agent end_call failed for %s: %s",
                                sig.call_id[:8], type(exc).__name__)

            asyncio.ensure_future(_finish_after_goodbye())

        @pc.on("datachannel")
        def on_datachannel(channel):
            nonlocal transcript_dc
            if getattr(channel, "label", "") != "transcript":
                return
            transcript_dc = channel

            def _flush():
                while (pending_transcript
                       and getattr(channel, "readyState", "") == "open"):
                    try:
                        channel.send(pending_transcript.pop(0))
                    except Exception as e:
                        log.warning("transcript flush failed for %s: %s",
                                    sig.call_id[:8], e)
                        break

            @channel.on("open")
            def _on_open():
                _flush()

            if getattr(channel, "readyState", "") == "open":
                _flush()

        @pc.on("icecandidate")
        def on_icecandidate(candidate):
            """No relay trickle for our own candidates.

            aiortc gathers before `setLocalDescription(answer)` returns, so every
            local candidate is already embedded in the answer SDP. Publishing
            each one again as a separate Nostr event added ~200 ms and relay
            rate-limit pressure per candidate and delayed the answer for no
            connectivity gain.
            """
            return

        # GAP-4: attach the voice pipeline to the outbound side
        pipeline = None
        outbound = None
        try:
            from .pipeline import (QueueAudioTrack,
                                   VoicePipeline,
                                   frame_pcm)
            outbound = QueueAudioTrack()
            pc.addTrack(outbound)
            # Per-card memory: ground this call in what earlier calls taught
            # this business's agent (mem/card/<id>/*). Best-effort — a memory
            # outage must not stop the call.
            card = self.card
            memory = self._load_card_memory()
            if memory:
                card = dict(self.card or {})
                card["memory"] = memory
                log.info("card memory: %d entr(ies) loaded for this call", len(memory))
            if record.pipeline is not None:
                # RESUMED session: same pipeline (same CARD grounding, card
                # memory and conversation history), new outbound track for the
                # new peer connection. Nothing about the agent is rebuilt.
                pipeline = record.pipeline
                pipeline.outbound = outbound
                if hasattr(pipeline, "set_transcript_callback"):
                    pipeline.set_transcript_callback(_send_transcript)
                if hasattr(pipeline, "set_action_callback"):
                    pipeline.set_action_callback(_send_action)
                log.info("voice pipeline reused for resumed session %s",
                         record.session_id)
            else:
                pipeline = VoicePipeline(
                    self.identity.npub[:16], outbound,
                    agent_backend=self.agent_backend,
                    card=card, agent_system=self.agent_system,
                    # One source of truth: the pipeline writes turns straight
                    # into the session record, and the callback only marks it
                    # active (a resumed call sees the very same list).
                    history=record.turns,
                    on_turn=lambda u, a: record.touch(),
                    on_transcript=_send_transcript,
                    on_action=_send_action)
                record.pipeline = pipeline
            log.info(f"voice pipeline attached for {sig.call_id[:8]}...")
            if self.session_context is not None:
                log.info("session context at call start: %s",
                         self.session_context.as_log_line(len(memory)))
        except ImportError as e:
            log.warning(f"pipeline unavailable: {e}")

        # Optional video on the SAME call/identity (AGENT_VOICE_VIDEO).
        # Test source = real aiortc frames; camera = real device or an
        # honest audio-only continuation with the exact blocker logged.
        from .video import (make_avatar_track, make_camera_track,
                            make_placeholder_track, TestPatternVideoTrack,
                            video_mode)
        _vmode = video_mode()
        # aiortc: addTrack before setRemoteDescription only works when the
        # offer actually carries an m=video section; adding a video sender
        # for an audio-only offer crashes setLocalDescription(answer) with
        # ValueError("None is not in list") (verified live). Negotiate,
        # never force: no m=video in offer -> stay audio-only.
        _offer_has_video = "m=video" in (sig.sdp or "")
        _video_attached = False
        if _vmode == "test" and _offer_has_video:
            pc.addTrack(TestPatternVideoTrack())
            _video_attached = True
            log.info(f"video test track attached for {sig.call_id[:8]}...")
        elif _vmode == "placeholder" and _offer_has_video:
            try:
                level = outbound.level if outbound is not None else None
                pc.addTrack(make_placeholder_track(audio_level=level))
                _video_attached = True
                log.info(f"placeholder avatar track attached for {sig.call_id[:8]}...")
            except Exception as e:
                log.warning("placeholder avatar unavailable, continuing audio-only: %s", e)
        elif _vmode == "avatar" and _offer_has_video:
            try:
                pc.addTrack(make_avatar_track(card=self.card))
                _video_attached = True
                log.info(f"video avatar track attached for {sig.call_id[:8]}...")
            except Exception as e:
                log.warning("avatar unavailable, continuing audio-only: %s", e)
        elif _vmode == "camera" and _offer_has_video:
            try:
                pc.addTrack(make_camera_track())
                _video_attached = True
                log.info(f"video camera track attached for {sig.call_id[:8]}...")
            except Exception as e:
                log.warning("video unavailable, continuing audio-only: %s", e)
        elif _vmode != "off":
            log.info("video=%s requested but offer has no m=video — "
                     "continuing audio-only", _vmode)

        _greeted = record

        async def _greet_once():
            """Speak once media is actually up.

            MUST be driven by connectionState == 'connected'. on_track fires when
            the offer SDP arrives, which can be seconds before ICE/DTLS complete;
            queueing the greeting then drains it into a dead transport by the time
            media starts, so the caller hears a fragment or nothing.

            Greeting state lives on the session record, so a resumed session
            never greets twice.
            """
            if _greeted.greeted or pipeline is None:
                return
            _greeted.greeted = True
            await pipeline.greet()

        @pc.on("track")
        def on_track(track):
            log.info(f"audio track live: {track.kind}")
            if track.kind == "audio" and pipeline is not None:
                asyncio.ensure_future(
                    self._pump_audio(track, pipeline))

        @pc.on("connectionstatechange")
        async def on_state():
            await self._on_pc_state(sig.call_id, pc.connectionState)

        @pc.on("iceconnectionstatechange")
        async def on_ice_state():
            # ICE is the earlier, more reliable drop signal in aiortc (a peer
            # that vanishes trips ICE 'failed' while connectionState lingers).
            await self._on_pc_state(sig.call_id, pc.iceConnectionState)

        _t0 = time.perf_counter()
        await pc.setRemoteDescription(RTCSessionDescription(
            sdp=sig.sdp, type="offer"))
        _t_srd = time.perf_counter()
        # Apply any verified trickle candidates that arrived before the offer.
        buffered = self._pre_offer_ice.pop(sig.call_id, [])
        if buffered:
            now = time.time()
            applied = 0
            for ts, sender, ice_sig in buffered:
                if sender != sender_hex or now - ts > 15.0:
                    continue
                try:
                    await self._add_ice(ice_sig)
                    applied += 1
                except Exception as e:
                    log.debug("buffered ICE failed for %s: %s", sig.call_id[:8], e)
            if applied:
                log.info("applied %d buffered pre-offer ICE candidate(s) for %s...",
                         applied, sig.call_id[:8])
        if not _video_attached:
            # We send no video and consume none (no inbound video pipeline),
            # so reject the caller's video m-line (port 0) instead of answering
            # recvonly: the phone would otherwise stream its camera for nothing.
            for _t in pc.getTransceivers():
                if _t.kind == "video" and not _t.stopped:
                    await _t.stop()
                    log.info("video not active (mode=%s): rejected the "
                             "caller video m-line for %s...", _vmode,
                             sig.call_id[:8])
        _t_ans = time.perf_counter()
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)
        _t_sld = time.perf_counter()
        def _audio_codecs(sdp: str) -> list[str]:
            lines = (sdp or "").splitlines()
            in_audio = False
            out = []
            for line in lines:
                if line.startswith("m="):
                    in_audio = line.startswith("m=audio")
                    if in_audio:
                        out.append(line.split()[0] + " " + line.split()[-1])
                elif in_audio and (line.startswith("a=rtpmap:")
                                   or line in ("a=sendrecv", "a=sendonly",
                                               "a=recvonly", "a=inactive")):
                    out.append(line[2:])
            return out
        log.info("negotiated answer audio: %s | offer audio: %s",
                 ",".join(_audio_codecs(pc.localDescription.sdp)),
                 ",".join(_audio_codecs(sig.sdp)))
        # Greeting is queued by _on_pc_state once media is actually up.
        record.greet = _greet_once
        session.answer(pc.localDescription.sdp)  # advance the call state machine
        # Answer carries the session id so a reconnecting caller can ask to
        # resume this exact session instead of opening a new one.
        answer_event = build_signal_wrap(
            self.identity, caller_pubkey,
            json.dumps({"type": SignalType.ANSWER.value,
                        "call_id": sig.call_id,
                        "sdp": pc.localDescription.sdp,
                        "reason": f"{SESSION_PREFIX}{record.session_id}"}))
        _t_ev = time.perf_counter()
        await self._publish(answer_event)
        _t_pub = time.perf_counter()
        log.info(f"answered call {sig.call_id[:8]}... (session {record.session_id}) "
                 f"srd_ms={(_t_srd - _t0) * 1000:.0f} "
                 f"prep_ms={(_t_ans - _t_srd) * 1000:.0f} "
                 f"answer_ms={(_t_sld - _t_ans) * 1000:.0f} "
                 f"wrap_ms={(_t_ev - _t_sld) * 1000:.0f} "
                 f"publish_ms={(_t_pub - _t_ev) * 1000:.0f}")

    # --- session lifecycle -------------------------------------------

    async def _on_pc_state(self, call_id: str, state: str) -> None:
        """One place for peer-state transitions (both ICE and connection).

        'connected' greets once per session; a failure/closure hands the call to
        _session_lost, which holds the session for the grace window.
        """
        log.info("call %s... peer state: %s", call_id[:8], state)
        sid = self._call_session.get(call_id)
        record = self.session_records.get(sid) if sid else None
        if state == "connected" and record is not None:
            record.last_seen = time.time()
            if record.greet is not None:
                asyncio.ensure_future(record.greet())
            return
        if state in ("failed", "closed", "disconnected"):
            await self._session_lost(call_id, state)

    def _resume_own_session(self, sig, sender_hex: str,
                            caller_pubkey: bytes | None = None) -> bool:
        """True when this offer resumes a session this caller already opened.

        Read-only check used by the invite gate: an already-admitted session
        may reconnect with the same verified identity without spending a
        second single-use token. `_resume_session` still re-checks and applies
        the resume; this only decides whether a fresh token is required.
        """
        sid = _resume_target(getattr(sig, "reason", None))
        if sid is None:
            return False
        record = self.session_records.get(sid)
        if record is None or record.finished:
            return False
        if not record.invite_admitted:
            return False
        if record.caller_hex != sender_hex:
            return False
        if (record.caller_pubkey is not None and caller_pubkey is not None
                and record.caller_pubkey != caller_pubkey):
            return False
        return True

    async def _resume_session(self, sig, sender_hex: str,
                              caller_pubkey: bytes | None = None
                              ) -> "SessionRecord | object | None":
        """Session a resume-offer may continue; None means start a new one.

        Fail closed on every doubt: unknown session id, a different verified
        sender, an expired/disabled window, or no resume token at all. A
        resume claim from another identity is refused with a code (never a
        silent fresh session: a stranger would learn nothing, but the real
        caller must not be able to be displaced).
        """
        sid = _resume_target(getattr(sig, "reason", None))
        if sid is None:
            return None
        record = self.session_records.get(sid)
        if record is None or record.finished:
            log.warning("resume for unknown/finished session %s; starting a new one",
                        sid)
            return None
        if record.caller_hex != sender_hex or (
                record.caller_pubkey is not None
                and caller_pubkey is not None
                and record.caller_pubkey != caller_pubkey):
            await self._refuse(sig.call_id, caller_pubkey,
                               auth.SESSION_OTHER_CALLER,
                               f"session {sid} belongs to {record.caller_hex[:12]}...")
            return _REFUSED
        if not record.in_grace:
            # The browser can see a dead/ICE-disconnected peer and reconnect
            # before the endpoint's own ICE watchdog reports failure (or while
            # the old peer is still technically alive). Same verified caller
            # asking for the same session is a handoff, not a new call: keep
            # the session and conversation, retire the old peer, no greeting.
            log.info("session %s resumed while previous peer still active "
                     "(old call %s...)", sid,
                     (record.call_id or "")[:8])
        if record.expiry_task is not None:
            record.expiry_task.cancel()
            record.expiry_task = None
        record.grace_deadline = None
        old_call = record.call_id
        if old_call and old_call != sig.call_id:
            self._call_session.pop(old_call, None)
            await self._teardown_pc(old_call)
        record.last_seen = time.time()
        return record

    async def _session_lost(self, call_id: str, state: str) -> None:
        """Peer connection dropped: hold the session, or close it for good.

        Only the WebRTC peer is gone here - the session (id, caller, card
        memory, conversation turns) is kept for AGENT_VOICE_SESSION_GRACE_SECONDS
        so a reconnecting caller resumes it. 'disconnected' can recover on its
        own, so it is re-checked shortly before anything is torn down.
        """
        pc = self.peer_connections.get(call_id)
        if pc is None:
            # A concurrent branch (ICE and connection state fire together)
            # already tore the peer down; still drop any surviving bindings.
            await self._teardown_pc(call_id)
            return
        if state == "disconnected" and pc.connectionState == "disconnected":
            await asyncio.sleep(5.0)
            if pc.connectionState == "connected":
                log.info("call %s... recovered from disconnected", call_id[:8])
                return
            if self.peer_connections.get(call_id) is not pc:
                return
        sid = self._call_session.get(call_id)
        record = self.session_records.get(sid) if sid else None
        grace = _session_grace_seconds()
        held = record is not None and not record.finished and grace > 0
        if held:
            # Mark the session held BEFORE the teardown await, so a concurrent
            # ICE/connection state branch sees it as in-grace, not as a drop.
            record.grace_deadline = time.time() + grace
            record.expiry_task = asyncio.ensure_future(
                self._expire_session(record, grace))
            log.info("session %s in grace for %.0fs after peer %s (call %s...); "
                     "reconnect with reason='%s%s' to resume",
                     record.session_id, grace, state, call_id[:8],
                     RESUME_PREFIX, record.session_id)
        await self._teardown_pc(call_id)
        if not held:
            await self._close_call(call_id, reason=f"peer {state}")

    async def _expire_session(self, record: "SessionRecord", grace: float) -> None:
        """Close a held session once its grace window runs out."""
        try:
            await asyncio.sleep(grace)
        except asyncio.CancelledError:
            return
        if record.finished or not record.in_grace:
            return
        log.info("session %s grace expired (%.0fs); closing",
                 record.session_id, grace)
        await self._finalize_session(record, reason="grace expired")

    async def _teardown_pc(self, call_id: str) -> None:
        """Close the peer connection and drop the per-call bindings."""
        pc = self.peer_connections.pop(call_id, None)
        if pc is not None:
            try:
                await pc.close()
            except Exception as e:
                log.warning("peer close failed for %s...: %s", call_id[:8], e)
        self.sessions.pop(call_id, None)
        self.callers.pop(call_id, None)
        self._call_started.pop(call_id, None)

    async def _finalize_session(self, record: "SessionRecord",
                                reason: str = "closed") -> None:
        """Finish a session for good: one bounded learning, then forget it."""
        if record.finished:
            return
        record.finished = True
        if record.expiry_task is not None:
            record.expiry_task.cancel()
            record.expiry_task = None
        record.grace_deadline = None
        if record.call_id:
            await self._teardown_pc(record.call_id)
            self._call_session.pop(record.call_id, None)
        if record.pipeline is not None:
            close = getattr(record.pipeline, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception as e:
                    log.warning("pipeline close failed for %s: %s",
                                record.session_id[:8], e)
            record.pipeline = None
        self.session_records.pop(record.session_id, None)
        started = record.created_at
        # Write one bounded learning so this card's agent accumulates call
        # history at mem/card/<id>/learnings. Best-effort: a memory outage must
        # never surface as a call error.
        if self.card_memory is not None:
            try:
                dur = int(time.time() - started) if started else 0
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self.card_memory.append_learning(
                    f"{stamp} session {record.session_id[:8]} "
                    f"({dur}s, {len(record.turns)} turn(s), {reason})")
            except Exception as e:
                log.warning(f"card memory write failed for {record.session_id[:8]}: {e}")
        log.info("session %s finished (%s)", record.session_id, reason)

    async def _pump_audio(self, track, pipeline) -> None:
        """Feed inbound audio into the pipeline, segmented by energy.

        webrtcvad is deliberately NOT used here: it consistently classifies the
        decoded WebRTC Opus frames as non-speech, so this used to fall back to blind
        2-second time chunks. Every cut landed mid-word, and a truncated utterance is
        ~2.5x more likely to be mis-transcribed — measured on the same audio,
        faster-whisper-base scores 2.4% WER on whole utterances vs 6.1% truncated
        (2026-10-13). EnergySegmenter instead emits COMPLETE utterances on trailing
        silence, so the transcriber sees whole sentences.

        That change alone would make interruption slower (waiting for the caller to
        pause), so the two jobs are separated: barge-in is signalled after ~0.15 s of
        speech while the agent is talking, and the utterance is emitted separately on
        silence.
        """
        from .pipeline import EnergySegmenter, frame_pcm, rms16

        seg = EnergySegmenter()
        frames_n = 0
        speech_frames = 0
        utter_n = 0
        rms_sum = 0.0
        rms_max = 0.0
        last_log = 0.0

        def _log_inbound(force=False):
            nonlocal last_log
            now = time.time()
            if not force and now - last_log < 2.0:
                return
            if frames_n == 0:
                return
            last_log = now
            log.info("inbound audio: frames=%d speech_frames=%d utterances=%d "
                     "rms_avg=%.0f rms_max=%.0f gate=%.0f noise_floor=%.0f",
                     frames_n, speech_frames, utter_n,
                     rms_sum / frames_n, rms_max, seg.threshold(),
                     seg._noise_floor)

        try:
            while True:
                frame = await track.recv()
                for out in pipeline.resample_inbound(frame):
                    pcm16 = frame_pcm(out)
                    # QR/WebRTC primary path: forward realtime caller audio to
                    # Gemini Live when active. No-op for the legacy STT path.
                    feed_live = getattr(pipeline, "feed_inbound_audio", None)
                    if callable(feed_live):
                        try:
                            feed_live(pcm16)
                        except Exception as live_exc:
                            log.warning("gemini live inbound feed failed: %s",
                                        type(live_exc).__name__)
                    level = rms16(pcm16)
                    frames_n += 1
                    rms_sum += level
                    if level > rms_max:
                        rms_max = level
                    if level >= seg.threshold():
                        speech_frames += 1
                    if frames_n == 1:
                        log.info("inbound audio first frame: %d bytes rms=%.0f "
                                 "gate=%.0f", len(pcm16), level, seg.threshold())
                    utterances, barge = seg.feed(pcm16)
                    utter_n += len(utterances)
                    _log_inbound()
                    if barge and pipeline.outbound.queued_seconds() > 0:
                        if hasattr(pipeline, "on_barge_in"):
                            dropped = pipeline.on_barge_in()
                        else:
                            dropped = pipeline.outbound.clear()
                        log.info(f"barge-in: sustained caller speech over the "
                                 f"agent — paused {dropped:.1f}s of speech "
                                 f"(will resume if this was noise)")
                    if utterances:
                        for utter in utterances:
                            asyncio.ensure_future(pipeline.handle_utterance(utter))
                    elif seg.barge_ended:
                        # Sustained noise tripped barge-in, then faded without a
                        # real utterance. Resume the paused answer at its exact
                        # sample instead of leaving the agent silent.
                        seg.barge_ended = False
                        if hasattr(pipeline, "resume_interrupted"):
                            if pipeline.resume_interrupted():
                                log.info("barge noise ended with no utterance — "
                                         "resumed interrupted speech")
        except Exception as e:
            for utter in seg.flush():
                utter_n += 1
                asyncio.ensure_future(pipeline.handle_utterance(utter))
            _log_inbound(force=True)
            log.info(f"audio track ended ({e})")

    async def _add_ice(self, sig) -> None:
        pc = self.peer_connections.get(sig.call_id)
        if pc is None:
            return
        try:
            from aiortc.sdp import candidate_from_sdp
            cand_json = getattr(sig, "candidate", None)
            if not cand_json:
                return
            if isinstance(cand_json, str):
                cand_json = json.loads(cand_json)
            cand_str = cand_json.get("candidate", "")
            if not cand_str:
                return
            # candidate_from_sdp expects the part after "candidate:"
            cand = candidate_from_sdp(cand_str.split(":", 1)[-1])
            cand.sdpMid = cand_json.get("sdpMid")
            cand.sdpMLineIndex = cand_json.get("sdpMLineIndex")
            await pc.addIceCandidate(cand)
            log.debug(f"ICE candidate added for {sig.call_id[:8]}...")
        except Exception as e:
            log.warning(f"addIceCandidate failed for {sig.call_id[:8]}: {e}")

    async def _end_call_by_agent(self, call_id: str, record,
                                 reason: str = "agent ended call") -> None:
        """Send a terminal hangup to the bound caller and close the session.

        Used only when the live agent calls the CARD-bounded end_call tool
        after a short goodbye or confirmed route action.
        """
        if record is None or record.finished:
            return
        caller_pubkey = getattr(record, "caller_pubkey", None)
        if caller_pubkey is not None and HAS_VERIFIED_PARSER:
            try:
                event = build_signal_wrap(
                    self.identity, caller_pubkey,
                    json.dumps({"type": SignalType.HANGUP.value,
                                "call_id": call_id,
                                "reason": reason}))
                await self._publish(event)
            except Exception as exc:
                log.warning("agent hangup signal failed for %s: %s",
                            call_id[:8], type(exc).__name__)
        await self._close_call(call_id, reason=reason)

    async def _close_call(self, call_id: str, reason: str = "") -> None:
        """Close a call for good (caller hangup, refused call, grace expiry).

        An explicit teardown ends the session immediately: no grace window,
        because the caller said goodbye rather than losing the network.
        """
        sid = self._call_session.pop(call_id, None)
        record = self.session_records.get(sid) if sid else None
        if record is not None:
            await self._finalize_session(record, reason=reason or "hangup")
            return
        await self._teardown_pc(call_id)
        self._call_started.pop(call_id, None)
        self._pre_offer_ice.pop(call_id, None)
        log.info(f"call {call_id[:8]}... closed")

    async def _relay_loop(self, relay: str) -> None:
        """Subscribe to one relay; reconnect on failure."""
        while self._running:
            try:
                log.info(f"subscribing to {relay}")
                async for event in subscribe_calls(
                        relay, self.identity.pubkey_hex, self.seckey):
                    await self._handle_event(event)
            except RuntimeError as e:
                log.error(f"relay {relay} fatal: {e}; stopping")
                self._running = False
                return
            except Exception as e:
                log.warning(f"relay {relay} error: {e}; reconnecting in 5s")
                await asyncio.sleep(5)

    async def run(self) -> None:
        """Main loop: subscribe to all relays concurrently."""
        self._running = True
        log.info(f"VoiceEndpoint live as {self.identity.npub[:16]}...")
        log.info(f"relays: {self.relays}")
        # Pre-open outbound publisher websockets so the first answer does not
        # pay TCP/TLS setup.
        async def _warm_pub(p):
            try:
                await p._ensure()
            except Exception as e:
                log.debug("publisher prewarm %s failed: %s", p.relay, e)
        asyncio.ensure_future(asyncio.gather(*[
            _warm_pub(p) for p in self._publishers.values()]))
        await asyncio.gather(*[
            self._relay_loop(r) for r in self.relays
        ])

    def stop(self) -> None:
        self._running = False
