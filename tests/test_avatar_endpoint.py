"""Avatar contract end-to-end IN-REPO (Bino finishing slice).

AGENT_VOICE_VIDEO=avatar with a self-registered test frame source must
attach a real aiortc video track to a live local call and deliver
frames to the caller; with no source it must log the honest blocker
and continue audio-only (placeholder is never a reconstruction).
"""
import asyncio
import secrets
import sys

import pytest

pytest.importorskip("agent_phone")
pytest.importorskip("aiortc")
pytest.importorskip("av")

from agent_phone import (Identity, SignalType, build_hangup, build_offer,  # noqa: E402
                         parse_signal_verified)
from agent_phone.signaling import build_signal_wrap  # noqa: E402

import agent_voice.video as vmod  # noqa: E402
from agent_voice.endpoint import VoiceEndpoint  # noqa: E402
from agent_voice.pipeline import QueueAudioTrack  # noqa: E402
from agent_voice.video import AvatarVideoTrack, TestPatternVideoTrack  # noqa: E402
from aiortc import RTCPeerConnection  # noqa: E402

CALL_ID = "a1b2c3d4e5f60718"


class FakeAvatarSource:
    """Test source registered by the test itself (SID stand-in)."""
    def __init__(self):
        self.calls = 0

    def next_frame(self, width, height, pts, fps):
        import numpy as np
        self.calls += 1
        arr = np.zeros((height, width, 3), dtype=np.uint8)
        arr[:, :] = (40, 80, 120)
        arr[:, (pts * 4) % width:(pts * 4) % width + 16] = (255, 255, 0)
        return arr


def _pub(idt):
    return bytes.fromhex(idt.pubkey_hex)


async def _caller_offer_sdp():
    pc = RTCPeerConnection()
    pc.addTrack(QueueAudioTrack())
    pc.addTrack(TestPatternVideoTrack())  # caller offers m=video
    await pc.setLocalDescription(await pc.createOffer())
    return pc, pc.localDescription.sdp


def _endpoint(callee):
    ep = VoiceEndpoint(callee, [],
                       card={"id": "avatar-test"}, agent_backend="echo")
    published = []

    async def capture(ev):
        published.append(ev)

    ep._publish = capture
    return ep, published


async def test_avatar_registered_source_attaches_real_track(monkeypatch):
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "avatar")
    fake = FakeAvatarSource()
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", fake)
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _caller_offer_sdp()
    assert "m=video" in sdp
    ev = build_offer(caller, _pub(callee), sdp, CALL_ID)
    await ep._handle_event(ev)
    epc = ep.peer_connections[CALL_ID]
    senders = epc.getSenders()
    assert any(isinstance(s.track, AvatarVideoTrack) for s in senders)
    assert "m=video" in epc.localDescription.sdp
    await ep._close_call(CALL_ID)
    await caller_pc.close()


async def test_avatar_no_source_falls_back_audio_only(monkeypatch):
    """No registered source, no env source, SID unimportable: endpoint
    logs the blocker (make_avatar_track raises) and still answers."""
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "avatar")
    monkeypatch.delenv("AGENT_VOICE_AVATAR_SOURCE", raising=False)
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", None)
    monkeypatch.setitem(sys.modules, "sid_character_engine", None)
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _caller_offer_sdp()
    ev = build_offer(caller, _pub(callee), sdp, CALL_ID)
    await ep._handle_event(ev)  # must not raise
    epc = ep.peer_connections[CALL_ID]  # call still established
    assert not any(isinstance(s.track, AvatarVideoTrack)
                   for s in epc.getSenders())
    await ep._close_call(CALL_ID)
    await caller_pc.close()


async def test_avatar_frames_flow_on_live_local_call(monkeypatch):
    """Full loopback: caller pc <-> endpoint pc, avatar frames arrive."""
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "avatar")
    fake = FakeAvatarSource()
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", fake)
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)

    caller_pc, sdp = await _caller_offer_sdp()
    received = {"video": 0, "audio": 0}

    @caller_pc.on("track")
    def on_track(track):
        async def drain():
            while True:
                frame = await track.recv()
                received[track.kind] += 1
        asyncio.ensure_future(drain())

    await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_ID))
    answer_sdp = None
    for ev in published:
        try:
            verified = parse_signal_verified(ev, caller)
        except Exception:
            continue
        if verified.signal.type is SignalType.ANSWER:
            answer_sdp = verified.signal.sdp
            break
    assert answer_sdp and "m=video" in answer_sdp
    from aiortc import RTCSessionDescription
    await caller_pc.setRemoteDescription(
        RTCSessionDescription(sdp=answer_sdp, type="answer"))

    for _ in range(100):
        if caller_pc.connectionState == "connected" and received["video"] >= 5:
            break
        await asyncio.sleep(0.2)
    assert caller_pc.connectionState == "connected", caller_pc.connectionState
    assert received["video"] >= 5, received
    assert fake.calls >= 5

    hangup_ev = build_hangup(caller, _pub(callee), CALL_ID, "test done")
    await ep._handle_event(hangup_ev)
    assert CALL_ID not in ep.peer_connections
    await caller_pc.close()
