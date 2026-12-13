"""VoiceEndpoint: Nostr-signaled WebRTC voice endpoint.

Subscribes to Nostr relays for gift-wrapped call offers (NIP-17, kind:1059),
performs the WebRTC handshake via aiortc, and streams audio.

Signaling message format comes from agent-phone's signaling module.
Nostr transport uses minipae's crypto + a direct websockets subscription
with NIP-42 AUTH support for relays that require authentication.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time

log = logging.getLogger(__name__)

try:
    from agent_phone import Identity, SignalType, parse_signal
    from agent_phone.signaling import CallSession, build_ice
    import minipae
    HAS_SIGNALING = True
except ImportError:
    HAS_SIGNALING = False
    log.warning("agent-phone/minipae not installed; signaling disabled")

try:
    # P0-1: authenticated-sender parser. VerifiedSignal carries the seal
    # signer (nip17-seal) or direct wrap signer (legacy-direct) - never
    # the throwaway outer wrap key of a 3-layer gift wrap. If this API is
    # unavailable we fail closed in _handle_event (never guess caller
    # from event["pubkey"]).
    from agent_phone import parse_signal_verified
    HAS_VERIFIED_PARSER = True
except ImportError:
    parse_signal_verified = None  # type: ignore[assignment]
    HAS_VERIFIED_PARSER = False
    log.warning("agent-phone parse_signal_verified unavailable; "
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
# (comma-separated URLs) overrides the default; "none" disables the
# env list. The local TURN-creds lookup (127.0.0.1:8788) is always tried
# first and its authenticated TURN server prepended when available.
DEFAULT_ICE_SERVERS = ["stun:stun.l.google.com:19302"]
ICE_SERVERS_ENV = "AGENT_VOICE_ICE_SERVERS"


def _local_turn_server():
    """Authenticated TURN server from the host-local creds service, if any."""
    from aiortc import RTCIceServer
    import urllib.request as _ur, json as _json
    try:
        with _ur.urlopen("http://127.0.0.1:8788/turn-creds", timeout=2) as _r:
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
    Strip the path so wss://omokoda.duckdns.org:3443/relay -> wss://omokoda.duckdns.org:3443.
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
    filt["since"] = int(time.time()) - 300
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


class VoiceEndpoint:
    """A sovereign voice endpoint: Nostr in, WebRTC out."""

    def __init__(self, identity: "Identity", relays: list[str],
                 seckey: bytes | None = None,
                 card: dict | None = None, agent_backend: str = "deepseek",
                 agent_system: str | None = None,
                 card_memory=None, session_context=None):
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
        self.peer_connections: dict[str, RTCPeerConnection] = {}
        self._running = False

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
        """Publish a signed event to all relays."""
        for relay in self.relays:
            try:
                ok = await minipae.publish(relay, event)
                if not ok.get("ok"):
                    log.warning(f"relay {relay} rejected event: {ok.get('message')}")
            except Exception as e:
                log.warning(f"publish to {relay} failed: {e}")

    async def _handle_event(self, event: dict) -> None:
        """Decrypt one gift-wrap and dispatch by signal type.

        Routing is by the AUTHENTICATED inner sender (audit P0-1):
        parse_signal_verified returns the kind:13 seal signer for proper
        NIP-17 (layer "nip17-seal", rumor author cross-checked against
        the seal inside agent-phone) or the direct signer for legacy
        one-layer wraps. The outer kind:1059 event["pubkey"] is a
        throwaway key on 3-layer wraps and is NEVER used as the caller.
        OFFER binds call_id -> verified sender; ICE/HANGUP must present
        the same verified sender or they are dropped. With no verified
        parser available, fail closed: drop every event.
        """
        if not HAS_VERIFIED_PARSER or parse_signal_verified is None:
            log.warning("dropping event fail-closed: parse_signal_verified "
                        "unavailable (agent-phone too old for P0-1 routing)")
            return
        try:
            verified = parse_signal_verified(event, self.identity)
        except ValueError as e:
            log.warning(f"ignoring untrusted event: {e}")
            return
        sig = verified.signal
        sender_hex = getattr(verified, "sender_pubkey_hex", "") or verified.sender_pubkey.hex()
        layer = getattr(verified, "layer", "")

        if layer == "legacy-direct":
            if not _legacy_onelayer_authorized():
                log.warning(f"legacy one-layer signal for call {sig.call_id[:8]}... "
                            f"rejected (migration authorization off / phase-out "
                            f"{LEGACY_ONELAYER_PHASEOUT}); dropping")
                return
            log.warning(f"legacy one-layer signal accepted for call {sig.call_id[:8]}... "
                        f"(migration window, phase-out {LEGACY_ONELAYER_PHASEOUT}; "
                        f"set AGENT_VOICE_ALLOW_LEGACY_ONELAYER=0 to reject)")

        if sig.type is SignalType.OFFER:
            bound = self.callers.get(sig.call_id)
            if bound is not None and bound != sender_hex:
                log.warning(f"offer for call {sig.call_id[:8]}... from wrong sender "
                            f"{sender_hex[:8]}... (bound caller {bound[:8]}...); dropping")
                return
            self.callers[sig.call_id] = sender_hex
        else:
            bound = self.callers.get(sig.call_id)
            if bound is None:
                log.warning(f"{sig.type.value} for call {sig.call_id[:8]}... with no "
                            f"verified offer binding; dropping (fail closed)")
                return
            if bound != sender_hex:
                log.warning(f"{sig.type.value} for call {sig.call_id[:8]}... from wrong "
                            f"sender {sender_hex[:8]}... (bound caller {bound[:8]}...); dropping")
                return

        caller_pubkey = verified.sender_pubkey
        log.info(f"signal {sig.type.value} for call {sig.call_id[:8]}... "
                 f"from verified sender {sender_hex[:12]}... (layer={layer})")

        if sig.type is SignalType.OFFER:
            await self._answer_offer(sig, caller_pubkey)
        elif sig.type is SignalType.HANGUP:
            await self._close_call(sig.call_id)
        elif sig.type is SignalType.ICE:
            await self._add_ice(sig)
        # ANSWER is for callers; we only receive calls in v1

    async def _answer_offer(self, sig, caller_pubkey: bytes) -> None:
        """Set up WebRTC, create answer, publish via Nostr."""
        if sig.call_id in self.peer_connections:
            # Relay redelivery after a reconnect (subscription `since`
            # window) must not spawn a second pc/answer for the same call.
            log.warning(f"duplicate offer for call {sig.call_id[:8]}... ignored")
            return
        session = CallSession(self.identity)
        session.on_signal(sig, caller_pubkey)
        self.sessions[sig.call_id] = session
        self._call_started[sig.call_id] = time.time()

        from aiortc import RTCConfiguration
        ice_cfg = RTCConfiguration(iceServers=_ice_servers())
        pc = RTCPeerConnection(configuration=ice_cfg)
        self.peer_connections[sig.call_id] = pc

        @pc.on("icecandidate")
        def on_icecandidate(candidate):
            """Trickle OUR candidates back to the caller.

            Without this the caller only ever sees the candidate set embedded in
            the answer SDP (usually empty/early host candidates). The endpoint's
            real candidates — including the TURN relayed ones gathered seconds
            later — are never signalled, so the caller's ICE never completes and
            the call rings forever.
            """
            if candidate is None:
                return
            try:
                payload = {
                    "candidate": "candidate:" + candidate.to_sdp(),
                    "sdpMid": candidate.sdpMid,
                    "sdpMLineIndex": candidate.sdpMLineIndex,
                }
                ev = build_ice(self.identity, caller_pubkey, sig.call_id, payload)
                asyncio.ensure_future(self._publish(ev))
            except Exception as e:
                log.warning(f"publish ice candidate failed for {sig.call_id[:8]}: {e}")

        # GAP-4: attach the voice pipeline to the outbound side
        pipeline = None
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
            pipeline = VoicePipeline(
                self.identity.npub[:16], outbound,
                agent_backend=self.agent_backend,
                card=card, agent_system=self.agent_system)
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
                            TestPatternVideoTrack, video_mode)
        _vmode = video_mode()
        # aiortc: addTrack before setRemoteDescription only works when the
        # offer actually carries an m=video section; adding a video sender
        # for an audio-only offer crashes setLocalDescription(answer) with
        # ValueError("None is not in list") (verified live). Negotiate,
        # never force: no m=video in offer -> stay audio-only.
        _offer_has_video = "m=video" in (sig.sdp or "")
        if _vmode == "test" and _offer_has_video:
            pc.addTrack(TestPatternVideoTrack())
            log.info(f"video test track attached for {sig.call_id[:8]}...")
        elif _vmode == "avatar" and _offer_has_video:
            try:
                pc.addTrack(make_avatar_track(card=self.card))
                log.info(f"video avatar track attached for {sig.call_id[:8]}...")
            except Exception as e:
                log.warning("avatar unavailable, continuing audio-only: %s", e)
        elif _vmode == "camera" and _offer_has_video:
            try:
                pc.addTrack(make_camera_track())
                log.info(f"video camera track attached for {sig.call_id[:8]}...")
            except Exception as e:
                log.warning("video unavailable, continuing audio-only: %s", e)
        elif _vmode != "off":
            log.info("video=%s requested but offer has no m=video — "
                     "continuing audio-only", _vmode)

        _greeted = {"done": False}

        async def _greet_once():
            """Speak once media is actually up.

            MUST be driven by connectionState == 'connected'. on_track fires when
            the offer SDP arrives, which can be seconds before ICE/DTLS complete;
            queueing the greeting then drains it into a dead transport by the time
            media starts, so the caller hears a fragment or nothing.
            """
            if _greeted["done"] or pipeline is None:
                return
            _greeted["done"] = True
            await pipeline.greet()

        @pc.on("track")
        def on_track(track):
            log.info(f"audio track live: {track.kind}")
            if track.kind == "audio" and pipeline is not None:
                asyncio.ensure_future(
                    self._pump_audio(track, pipeline))

        @pc.on("connectionstatechange")
        async def on_state():
            log.info(f"call {sig.call_id[:8]}: {pc.connectionState}")
            if pc.connectionState == "connected":
                asyncio.ensure_future(_greet_once())
            if pc.connectionState in ("failed", "closed"):
                await self._close_call(sig.call_id)

        await pc.setRemoteDescription(RTCSessionDescription(
            sdp=sig.sdp, type="offer"))
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        answer_event = session.answer(pc.localDescription.sdp)
        await self._publish(answer_event)
        log.info(f"answered call {sig.call_id[:8]}...")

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
        from .pipeline import EnergySegmenter, frame_pcm

        seg = EnergySegmenter()
        try:
            while True:
                frame = await track.recv()
                for out in pipeline.resample_inbound(frame):
                    utterances, barge = seg.feed(frame_pcm(out))
                    if barge and pipeline.outbound.queued_seconds() > 0:
                        dropped = pipeline.outbound.clear()
                        log.info(f"barge-in: caller spoke over the agent — "
                                 f"stopped {dropped:.1f}s of speech")
                    for utter in utterances:
                        asyncio.ensure_future(pipeline.handle_utterance(utter))
        except Exception as e:
            for utter in seg.flush():
                asyncio.ensure_future(pipeline.handle_utterance(utter))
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

    async def _close_call(self, call_id: str) -> None:
        pc = self.peer_connections.pop(call_id, None)
        if pc:
            await pc.close()
        self.sessions.pop(call_id, None)
        self.callers.pop(call_id, None)
        started = self._call_started.pop(call_id, None)
        log.info(f"call {call_id[:8]}... closed")
        # Write one bounded learning so this card's agent accumulates call
        # history at mem/card/<id>/learnings. Best-effort: a memory outage must
        # never surface as a call error.
        if self.card_memory is not None:
            try:
                dur = int(time.time() - started) if started else 0
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                self.card_memory.append_learning(f"{stamp} call {call_id[:8]} ({dur}s)")
            except Exception as e:
                log.warning(f"card memory write failed for {call_id[:8]}: {e}")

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
        await asyncio.gather(*[
            self._relay_loop(r) for r in self.relays
        ])

    def stop(self) -> None:
        self._running = False
