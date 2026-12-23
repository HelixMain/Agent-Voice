"""Free mocked/rate-limited placeholder avatar: orb driven by outbound audio.

The placeholder is deliberately local and labelled AI: no renderer, model,
network request, credential or paid preview. These tests prove the frame
shape, the visible AI badge baked into the pixels, the amplitude -> mouth
response, and that the real endpoint attaches it and sends frames.
"""
import asyncio
import secrets
import sys

import pytest

pytest.importorskip("aiortc")
pytest.importorskip("av")

import numpy as np  # noqa: E402

import agent_voice.video as vmod  # noqa: E402
from agent_voice.video import (  # noqa: E402
    AvatarVideoTrack,
    PlaceholderAvatarSource,
    make_placeholder_track,
    video_capability,
    video_mode,
)
from agent_voice.pipeline import QueueAudioTrack  # noqa: E402


def test_placeholder_video_mode_aliases(monkeypatch):
    for raw in ("placeholder", "PLACEHOLDER", "mock", "mocked"):
        monkeypatch.setenv("AGENT_VOICE_VIDEO", raw)
        assert video_mode() == "placeholder", raw
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "placeholder")
    assert video_capability()["placeholder_avatar"] is True


def test_placeholder_frame_shape_and_ai_badge():
    src = PlaceholderAvatarSource(level_fn=lambda: 0.0)
    frame = src.next_frame(320, 240, 0, 12)
    assert frame.shape == (240, 320, 3)
    assert frame.dtype == np.uint8
    # The visible AI badge is drawn into the pixels: yellow field + dark glyph.
    badge = frame[:64, :140]
    assert np.any(np.all(badge == (250, 204, 21), axis=-1))
    assert np.any(np.all(badge == (15, 23, 42), axis=-1))
    assert src.frames == 1


def test_placeholder_amplitude_opens_the_mouth():
    calm = PlaceholderAvatarSource(level_fn=lambda: 0.0)
    loud = PlaceholderAvatarSource(level_fn=lambda: 1.0)
    a = calm.next_frame(320, 240, 0, 12)
    b = loud.next_frame(320, 240, 0, 12)
    assert not np.array_equal(a, b)
    # Count the dark mouth/eye ink below the badge region: speech opens it.
    def ink(img):
        roi = img[100:215, 95:225]
        return int(np.sum(np.all(roi == (15, 23, 42), axis=-1)))
    assert ink(b) > ink(a) * 2, (ink(a), ink(b))


def test_placeholder_fps_is_free_mock_capped():
    track = make_placeholder_track(fps=60, audio_level=lambda: 0.0)
    assert isinstance(track, AvatarVideoTrack)
    assert isinstance(track._source, PlaceholderAvatarSource)
    assert track.fps == 12


async def test_placeholder_track_emits_frames():
    track = make_placeholder_track(audio_level=lambda: 0.5)
    frame = await track.recv()
    assert frame.width == 320 and frame.height == 240
    arr = frame.to_ndarray(format="rgb24")
    assert arr.shape == (240, 320, 3)


async def test_queue_audio_track_exposes_amplitude():
    out = QueueAudioTrack()
    assert out.level() == 0.0
    from agent_voice.pipeline import OUT_BYTES
    out.put_pcm(b"\x10\x27" * (OUT_BYTES // 2))  # 10000 amplitude
    await out.recv()
    assert out.level() > 0.5
    out.clear()
    await out.recv()
    assert out.level() == 0.0


async def test_endpoint_attaches_placeholder_avatar_frames(monkeypatch):
    """AGENT_VOICE_VIDEO=placeholder attaches the local orb, driven by the
    exact outbound audio track, and frames arrive at a live local caller."""
    from agent_phone import Identity, SignalType, build_hangup, build_offer
    from agent_phone.signaling import parse_signal_verified
    from aiortc import RTCPeerConnection, RTCSessionDescription
    from agent_voice.endpoint import VoiceEndpoint
    from agent_voice.video import TestPatternVideoTrack

    monkeypatch.setenv("AGENT_VOICE_VIDEO", "placeholder")
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep = VoiceEndpoint(callee, [], card={"id": "placeholder-test"},
                       agent_backend="echo")
    published = []

    async def capture(ev):
        published.append(ev)

    ep._publish = capture
    call_id = "c0ffee0000000001"

    caller_pc = RTCPeerConnection()
    caller_pc.addTrack(QueueAudioTrack())
    caller_pc.addTrack(TestPatternVideoTrack())  # offer carries m=video
    await caller_pc.setLocalDescription(await caller_pc.createOffer())
    sdp = caller_pc.localDescription.sdp

    received = {"audio": 0, "video": 0, "first": None}

    @caller_pc.on("track")
    def on_track(track):
        async def drain():
            while True:
                frame = await track.recv()
                received[track.kind] += 1
                if track.kind == "video" and received["first"] is None:
                    received["first"] = frame
        asyncio.ensure_future(drain())

    await ep._handle_event(
        build_offer(caller, bytes.fromhex(callee.pubkey_hex), sdp, call_id))
    epc = ep.peer_connections[call_id]
    senders = epc.getSenders()
    avatar = [s.track for s in senders if isinstance(s.track, AvatarVideoTrack)]
    assert len(avatar) == 1
    assert isinstance(avatar[0]._source, PlaceholderAvatarSource)
    audio_out = [s.track for s in senders
                 if isinstance(s.track, QueueAudioTrack)]
    assert len(audio_out) == 1
    level_fn = avatar[0]._source._level_fn
    assert getattr(level_fn, "__self__", None) is audio_out[0]

    answer = None
    for ev in published:
        try:
            sig = parse_signal_verified(ev, caller).signal
        except Exception:
            continue
        if sig.type is SignalType.ANSWER and sig.call_id == call_id:
            answer = sig.sdp
            break
    assert answer and "m=video" in answer
    await caller_pc.setRemoteDescription(
        RTCSessionDescription(sdp=answer, type="answer"))

    for _ in range(100):
        if caller_pc.connectionState == "connected" and received["video"] >= 5:
            break
        await asyncio.sleep(0.2)
    assert caller_pc.connectionState == "connected"
    assert received["video"] >= 5, received
    arr = received["first"].to_ndarray(format="rgb24")
    # YUV420 shifts colors slightly; the bright badge region is still present.
    top_left = arr[:70, :150]
    yellowish = ((top_left[..., 0] > 160) & (top_left[..., 1] > 130)
                 & (top_left[..., 2] < 130))
    assert int(yellowish.sum()) > 50

    await ep._handle_event(
        build_hangup(caller, bytes.fromhex(callee.pubkey_hex), call_id, "test"))
    assert call_id not in ep.peer_connections
    await caller_pc.close()
