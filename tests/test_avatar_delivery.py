"""Avatar delivery from SID (contract `sid-render/delivery/1`).

SID serves a rendered clip on loopback and exposes a frame source with the
signature this repo contracted for:

    source = sid_render_adapters.delivery.source_from_env()   # reads env
    source.next_frame(width, height, pts, fps) -> ndarray (H, W, 3) uint8 RGB

Wiring here is env names only:

- `AGENT_VOICE_VIDEO=avatar`                 video mode on the call
- `AGENT_VOICE_AVATAR_SOURCE`                `sid_render_adapters.delivery:source_from_env`
- `SID_CLIP_URL` / `SID_CLIP_TOKEN`          SID's loopback clip + per-clip token

A configured source must stream real frames on a live call; with nothing
configured the video m-line stays refused (no placeholder, no fake track).
"""
import asyncio
import secrets
import sys

import pytest

pytest.importorskip("agent_phone")
pytest.importorskip("aiortc")
pytest.importorskip("av")
numpy = pytest.importorskip("numpy")

sid_delivery = pytest.importorskip(
    "sid_render_adapters.delivery",
    reason="sid-render-adapters not installed in this environment")

from agent_phone import Identity, SignalType, build_offer  # noqa: E402
from agent_phone.signaling import parse_signal_verified  # noqa: E402

import agent_voice.video as vmod  # noqa: E402
from agent_voice.endpoint import VoiceEndpoint  # noqa: E402
from agent_voice.pipeline import QueueAudioTrack  # noqa: E402
from agent_voice.video import TestPatternVideoTrack, video_capability  # noqa: E402
from aiortc import RTCPeerConnection, RTCSessionDescription  # noqa: E402

CALL_ID = "5eed5eed5eed5eed"
W, H, FPS, N = 64, 48, 10, 6


def _pub(idt):
    return bytes.fromhex(idt.pubkey_hex)


@pytest.fixture()
def clip_server(monkeypatch):
    """SID's own delivery server on loopback, plus its env wiring."""
    frames = sid_delivery.gradient_frames(N, W, H)
    clip = sid_delivery.Clip(W, H, FPS, frames, None)
    registry = sid_delivery.ClipRegistry()
    session = registry.publish(clip, ttl_seconds=60)
    server = sid_delivery.create_delivery_server(registry)
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    monkeypatch.setenv("SID_CLIP_URL", f"http://{host}:{port}/clips/{session.clip_id}")
    monkeypatch.setenv("SID_CLIP_TOKEN", session.token)
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "avatar")
    monkeypatch.setenv("AGENT_VOICE_AVATAR_SOURCE",
                       "sid_render_adapters.delivery:source_from_env")
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", None)
    try:
        yield {"frames": frames, "clip": clip}
    finally:
        server.shutdown()
        server.server_close()


async def _caller_offer():
    pc = RTCPeerConnection()
    pc.addTrack(QueueAudioTrack())
    pc.addTrack(TestPatternVideoTrack())
    await pc.setLocalDescription(await pc.createOffer())
    return pc, pc.localDescription.sdp


async def _answer(ep, published, caller, call_id=CALL_ID):
    for ev in published:
        try:
            sig = parse_signal_verified(ev, caller).signal
        except Exception:
            continue
        if sig.type is SignalType.ANSWER and sig.call_id == call_id:
            return sig.sdp
    return None


async def test_sid_delivery_source_resolves_from_env(clip_server):
    """The env form names SID's factory and yields their HttpFrameSource."""
    from agent_voice.video import _resolve_avatar_source
    source = _resolve_avatar_source(card={"id": "sid-clip"})
    assert type(source).__name__ == "HttpFrameSource"
    frame = source.next_frame(32, 24, 0, FPS)
    assert frame.shape == (24, 32, 3) and frame.dtype == numpy.uint8
    # real clip colours, not a black or hash placeholder
    assert frame.max() > 0
    cap = video_capability()
    assert cap["avatar"] is True


async def test_sid_clip_streams_real_frames_on_a_live_call(clip_server):
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep = VoiceEndpoint(callee, [], card={"id": "sid-clip"}, agent_backend="echo")
    published = []

    async def capture(ev):
        published.append(ev)

    ep._publish = capture
    caller_pc, sdp = await _caller_offer()
    received = {"video": 0, "first_pts": None}

    @caller_pc.on("track")
    def on_track(track):
        if track.kind != "video":
            return

        async def drain():
            while True:
                frame = await track.recv()
                received["video"] += 1
        asyncio.ensure_future(drain())

    try:
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_ID))
        answer = await _answer(ep, published, caller)
        assert answer is not None and "m=video" in answer
        assert "m=video 0" not in answer          # really sending video
        senders = ep.peer_connections[CALL_ID].getSenders()
        assert any(getattr(s.track, "kind", "") == "video" for s in senders)
        await caller_pc.setRemoteDescription(
            RTCSessionDescription(sdp=answer, type="answer"))
        for _ in range(100):
            if caller_pc.connectionState == "connected" and received["video"] >= 3:
                break
            await asyncio.sleep(0.1)
        assert caller_pc.connectionState == "connected"
        assert received["video"] >= 3, received
    finally:
        await ep._close_call(CALL_ID, reason="test")
        await caller_pc.close()


async def test_no_configured_source_keeps_video_refused(monkeypatch):
    """Unset source + SID delivery package unusable: audio-only, m-line refused."""
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "avatar")
    monkeypatch.delenv("AGENT_VOICE_AVATAR_SOURCE", raising=False)
    monkeypatch.delenv("SID_CLIP_URL", raising=False)
    monkeypatch.delenv("SID_CLIP_TOKEN", raising=False)
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", None)
    monkeypatch.setitem(sys.modules, "sid_character_engine", None)

    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep = VoiceEndpoint(callee, [], card={"id": "no-clip"}, agent_backend="echo")
    published = []

    async def capture(ev):
        published.append(ev)

    ep._publish = capture
    caller_pc, sdp = await _caller_offer()
    try:
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_ID))
        answer = await _answer(ep, published, caller)
        assert answer is not None
        assert "m=video 0" in answer, answer
        assert video_capability()["avatar"] is False
    finally:
        await ep._close_call(CALL_ID, reason="test")
        await caller_pc.close()


def test_missing_clip_env_is_named_not_silent(monkeypatch):
    """SID's own reason survives: the endpoint reports what to configure."""
    from agent_voice.video import _resolve_avatar_source
    monkeypatch.delenv("SID_CLIP_URL", raising=False)
    monkeypatch.delenv("SID_CLIP_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_VOICE_AVATAR_SOURCE",
                       "sid_render_adapters.delivery:source_from_env")
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", None)
    with pytest.raises(RuntimeError) as ei:
        _resolve_avatar_source(card={"id": "x"})
    assert "SID_CLIP_URL" in str(ei.value)
