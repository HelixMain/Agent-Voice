"""Wave 1 item 3: the video/avatar track is gated and fails closed.

Video must be OFF unless AGENT_VOICE_VIDEO explicitly asks for it, and with
no renderer configured the call still works audio-only with the exact
blocker logged - no placeholder frame is ever sent as if it were real.
"""
import asyncio
import secrets
import sys

import pytest

pytest.importorskip("agent_phone")
pytest.importorskip("aiortc")
pytest.importorskip("av")

from agent_phone import Identity, SignalType, build_offer  # noqa: E402
from agent_phone.signaling import parse_signal_verified  # noqa: E402

import agent_voice.video as vmod  # noqa: E402
from agent_voice.endpoint import VoiceEndpoint  # noqa: E402
from agent_voice.pipeline import QueueAudioTrack  # noqa: E402
from agent_voice.video import TestPatternVideoTrack, video_capability, video_mode  # noqa: E402
from aiortc import RTCPeerConnection, RTCSessionDescription  # noqa: E402

CALL_ID = "0f0f0f0f0f0f0f0f"


def _pub(idt):
    return bytes.fromhex(idt.pubkey_hex)


def _video_mline(sdp: str) -> str:
    """The answer's video media line ('' when the answer carries none)."""
    for line in sdp.splitlines():
        if line.startswith("m=video"):
            return line
    return ""


def _video_rejected(sdp: str) -> bool:
    """True when the video m-line is refused (port 0), not just quiet."""
    line = _video_mline(sdp)
    return line.split()[1] == "0" if len(line.split()) > 1 else line == ""


async def _offer_with_video():
    """A caller offer that DOES carry m=video, so 'stay audio-only' is real."""
    pc = RTCPeerConnection()
    pc.addTrack(QueueAudioTrack())
    pc.addTrack(TestPatternVideoTrack())
    await pc.setLocalDescription(await pc.createOffer())
    return pc, pc.localDescription.sdp


async def _call(monkeypatch, env_value):
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep = VoiceEndpoint(callee, [], card={"id": "video-gate"},
                       agent_backend="echo")
    published = []

    async def capture(ev):
        published.append(ev)

    ep._publish = capture
    caller_pc, sdp = await _offer_with_video()
    assert "m=video" in sdp
    await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_ID))
    answer = None
    for ev in published:
        try:
            sig = parse_signal_verified(ev, caller).signal
        except Exception:
            continue
        if sig.type is SignalType.ANSWER and sig.call_id == CALL_ID:
            answer = sig.sdp
    return ep, caller, caller_pc, answer


async def test_video_off_by_default_sends_no_frames(monkeypatch):
    """No AGENT_VOICE_VIDEO: the answer is audio-only even though the caller
    offered video, and the caller receives not one video frame."""
    monkeypatch.delenv("AGENT_VOICE_VIDEO", raising=False)
    assert video_mode() == "off"
    ep, caller, caller_pc, answer = await _call(monkeypatch, None)
    received = {"audio": 0, "video": 0}

    @caller_pc.on("track")
    def on_track(track):
        async def drain():
            while True:
                await track.recv()
                received[track.kind] += 1
        asyncio.ensure_future(drain())

    try:
        assert answer is not None
        assert _video_rejected(answer), _video_mline(answer)
        epc = ep.peer_connections[CALL_ID]
        assert not any(getattr(s.track, "kind", "") == "video"
                       for s in epc.getSenders())
        await caller_pc.setRemoteDescription(
            RTCSessionDescription(sdp=answer, type="answer"))
        for _ in range(60):
            if caller_pc.connectionState == "connected":
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(1.0)          # plenty of time for frames if any came
        assert received["video"] == 0, received
        assert caller_pc.connectionState == "connected"
    finally:
        await ep._close_call(CALL_ID, reason="test")
        await caller_pc.close()


async def test_avatar_without_renderer_is_audio_only_and_honest(monkeypatch):
    """AGENT_VOICE_VIDEO=avatar but no renderer/source: audio-only, no fake
    frames, and the capability manifest says why."""
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "avatar")
    monkeypatch.delenv("AGENT_VOICE_AVATAR_SOURCE", raising=False)
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", None)
    monkeypatch.setitem(sys.modules, "sid_character_engine", None)
    cap = video_capability()
    assert cap["avatar"] is False and cap["avatar_detail"]

    ep, caller, caller_pc, answer = await _call(monkeypatch, "avatar")
    received = {"audio": 0, "video": 0}

    @caller_pc.on("track")
    def on_track(track):
        async def drain():
            while True:
                await track.recv()
                received[track.kind] += 1
        asyncio.ensure_future(drain())

    try:
        assert answer is not None
        assert _video_rejected(answer), _video_mline(answer)
        epc = ep.peer_connections[CALL_ID]
        assert not any(getattr(s.track, "kind", "") == "video"
                       for s in epc.getSenders())
        await caller_pc.setRemoteDescription(
            RTCSessionDescription(sdp=answer, type="answer"))
        for _ in range(60):
            if caller_pc.connectionState == "connected":
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(1.0)
        assert caller_pc.connectionState == "connected"   # call still works
        assert received["video"] == 0
    finally:
        await ep._close_call(CALL_ID, reason="test")
        await caller_pc.close()


def test_video_mode_is_opt_in_only(monkeypatch):
    for value, expected in (("", "off"), ("off", "off"), ("0", "off"),
                            ("no", "off"), ("banana", "off"),
                            ("test", "test"), ("avatar", "avatar"),
                            ("camera", "camera")):
        monkeypatch.setenv("AGENT_VOICE_VIDEO", value)
        assert video_mode() == expected, value
