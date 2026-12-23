"""Round-3: shared session context (acting_hash + memory namespace) and
the optional aiortc video track (test source real; camera honest)."""
import pytest

from agent_voice.session_context import resolve_session_context


def test_resolve_context_from_card():
    ctx = resolve_session_context(
        {"id": "demo-cafe", "acting_hash": "abc123def456"},
        npub="npub1x", pubkey_hex="pk")
    assert ctx.card_id == "demo-cafe"
    assert ctx.acting_hash == "abc123def456"
    assert ctx.acting_hash_present
    assert ctx.memory_namespace == "mem/card/demo-cafe/"
    assert ctx.policy_ok(require_acting_hash=True)
    assert "acting_hash=abc123def456" in ctx.as_log_line(2)


def test_resolve_context_without_id_disables_namespace():
    ctx = resolve_session_context({"acting_hash": "h"})
    assert ctx.card_id == ""
    assert ctx.memory_namespace is None


def test_missing_acting_hash_policy():
    ctx = resolve_session_context({"id": "demo-cafe"})
    assert not ctx.acting_hash_present
    assert ctx.policy_ok(require_acting_hash=False)
    assert not ctx.policy_ok(require_acting_hash=True)


def test_endpoint_derives_memory_from_session_context():
    pytest.importorskip("aiortc")
    from agent_voice.endpoint import VoiceEndpoint
    from agent_voice.card_memory import CardMemory

    class StubIdentity:
        npub = "npub1stub"
        pubkey_hex = "ab" * 32

    ctx = resolve_session_context({"id": "demo-cafe", "acting_hash": "h"})
    ep = VoiceEndpoint(StubIdentity(), ["wss://relay.example.invalid"],
                       card_memory=None, session_context=ctx)
    assert isinstance(ep.card_memory, CardMemory)
    assert ep.card_memory.card_id == "demo-cafe"
    assert ep.session_context.memory_namespace == "mem/card/demo-cafe/"


def test_video_mode_parsing(monkeypatch):
    from agent_voice.video import video_mode
    for raw, want in [("", "off"), ("off", "off"), ("0", "off"),
                      ("test", "test"), ("pattern", "test"),
                      ("camera", "camera"), ("bogus", "off")]:
        monkeypatch.setenv("AGENT_VOICE_VIDEO", raw)
        assert video_mode() == want, raw


def test_video_capability_shape():
    from agent_voice.video import HAS_VIDEO_STACK, video_capability
    cap = video_capability()
    assert cap["video_stack"] is HAS_VIDEO_STACK
    assert cap["test_source"] is HAS_VIDEO_STACK
    assert cap["placeholder_avatar"] is HAS_VIDEO_STACK
    probed = video_capability(probe_camera=True)
    assert set(probed) == {"video_stack", "test_source", "placeholder_avatar",
                           "camera", "camera_detail", "avatar", "avatar_detail"}
    if not probed["camera"]:
        assert probed["camera_detail"]  # exact blocker text, never fake


async def test_test_pattern_track_produces_real_frames():
    pytest.importorskip("av")
    pytest.importorskip("aiortc")
    from agent_voice.video import TestPatternVideoTrack
    track = TestPatternVideoTrack()
    f1 = await track.recv()
    f2 = await track.recv()
    assert f1.format.name == "yuv420p"
    assert (f1.width, f1.height) == (320, 240)
    assert f2.pts > f1.pts


def test_make_camera_track_honest_blocker():
    from agent_voice.video import make_camera_track, video_capability
    if video_capability(probe_camera=True)["camera"]:
        pytest.skip("camera present on this host")
    with pytest.raises(RuntimeError, match="camera unavailable"):
        make_camera_track()


def _endpoint_and_sig(caller_video: bool):
    """Real VoiceEndpoint (publish captured) + a real aiortc offer SDP."""
    import secrets
    from agent_phone import Identity, SignalType
    from agent_voice.endpoint import VoiceEndpoint
    from agent_voice.pipeline import QueueAudioTrack
    from agent_voice.video import TestPatternVideoTrack
    from aiortc import RTCPeerConnection

    class Sig:
        pass

    ep = VoiceEndpoint(Identity(secrets.token_bytes(32)), [],
                       card={"id": "x"}, agent_backend="echo")
    published = []

    async def capture(ev):
        published.append(ev)

    ep._publish = capture
    caller = Identity(secrets.token_bytes(32))
    caller_pubkey = bytes.fromhex(caller.pubkey_hex)
    return ep, published, Sig, SignalType, RTCPeerConnection, QueueAudioTrack, TestPatternVideoTrack, caller_pubkey


async def _offer_sdp(caller_video: bool):
    from aiortc import RTCPeerConnection
    from agent_voice.pipeline import QueueAudioTrack
    from agent_voice.video import TestPatternVideoTrack
    pc = RTCPeerConnection()
    pc.addTrack(QueueAudioTrack())
    if caller_video:
        pc.addTrack(TestPatternVideoTrack())
    await pc.setLocalDescription(await pc.createOffer())
    sdp = pc.localDescription.sdp
    await pc.close()
    return sdp


async def test_video_test_with_audio_only_offer_answers_audio_only(monkeypatch):
    """Regression: video=test + audio-only offer must NOT crash the answer
    (aiortc ValueError 'None is not in list'); endpoint stays audio-only."""
    pytest.importorskip("aiortc")
    pytest.importorskip("agent_phone")
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "test")
    ep, published, Sig, SignalType, *_, caller_pubkey = _endpoint_and_sig(False)
    sig = Sig()
    sig.type, sig.call_id = SignalType.OFFER, "0123456789abcdef"
    sig.sdp = await _offer_sdp(False)
    assert "m=video" not in sig.sdp
    await ep._answer_offer(sig, caller_pubkey)  # must not raise
    epc = ep.peer_connections[sig.call_id]
    assert "m=video" not in epc.localDescription.sdp
    await epc.close()
    await ep._close_call(sig.call_id)


async def test_video_test_with_video_offer_answers_with_video(monkeypatch):
    pytest.importorskip("aiortc")
    pytest.importorskip("agent_phone")
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "test")
    ep, published, Sig, SignalType, *_, caller_pubkey = _endpoint_and_sig(True)
    sig = Sig()
    sig.type, sig.call_id = SignalType.OFFER, "fedcba9876543210"
    sig.sdp = await _offer_sdp(True)
    assert "m=video" in sig.sdp
    await ep._answer_offer(sig, caller_pubkey)
    epc = ep.peer_connections[sig.call_id]
    assert "m=video" in epc.localDescription.sdp
    await epc.close()
    await ep._close_call(sig.call_id)


async def test_duplicate_offer_for_same_call_is_ignored(monkeypatch):
    pytest.importorskip("aiortc")
    pytest.importorskip("agent_phone")
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "off")
    ep, published, Sig, SignalType, *_, caller_pubkey = _endpoint_and_sig(False)
    sig = Sig()
    sig.type, sig.call_id = SignalType.OFFER, "0123456789abcdef"
    sig.sdp = await _offer_sdp(False)
    await ep._answer_offer(sig, caller_pubkey)
    first_pc = ep.peer_connections[sig.call_id]
    await ep._answer_offer(sig, caller_pubkey)  # redelivery: no-op
    assert ep.peer_connections[sig.call_id] is first_pc
    await first_pc.close()
    await ep._close_call(sig.call_id)


def test_http_bridge_decision(monkeypatch):
    """Provisioned AGENT_VOICE_HTTP_BRIDGE contract: loopback|off, invalid
    fails closed; unset keeps legacy AGENT_VOICE_HTTP_PORT behaviour."""
    from agent_voice.__main__ import _http_bridge_decision
    monkeypatch.delenv("AGENT_VOICE_HTTP_BRIDGE", raising=False)
    assert _http_bridge_decision("8787")[0] is True   # legacy: port governs
    assert _http_bridge_decision("")[0] is False
    monkeypatch.setenv("AGENT_VOICE_HTTP_BRIDGE", "off")
    assert _http_bridge_decision("8787") == (False, "AGENT_VOICE_HTTP_BRIDGE=off")
    monkeypatch.setenv("AGENT_VOICE_HTTP_BRIDGE", "loopback")
    assert _http_bridge_decision("8787")[0] is True
    assert _http_bridge_decision("")[0] is False  # loopback needs a port
    monkeypatch.setenv("AGENT_VOICE_HTTP_BRIDGE", "0.0.0.0")
    on, why = _http_bridge_decision("8787")
    assert on is False and why == "invalid"  # fail closed


# --- Avatar integration point (SID via Bino) --------------------------------

class _FakeAvatarSource:
    """Minimal SID-side source: next_frame(w,h,pts,fps) -> RGB ndarray."""
    def __init__(self):
        self.calls = 0

    def next_frame(self, width, height, pts, fps):
        import numpy as np
        self.calls += 1
        arr = np.zeros((height, width, 3), dtype=np.uint8)
        arr[:, :] = (10, 20, 30)
        arr[pts % height, :] = (250, 250, 250)
        return arr


def test_avatar_mode_parsing(monkeypatch):
    from agent_voice.video import video_mode
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "avatar")
    assert video_mode() == "avatar"


def test_make_avatar_track_without_source_is_honest_blocker(monkeypatch):
    import agent_voice.video as vmod
    from agent_voice.video import make_avatar_track
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", None)
    monkeypatch.delenv("AGENT_VOICE_AVATAR_SOURCE", raising=False)
    with pytest.raises(RuntimeError, match="avatar unavailable"):
        make_avatar_track()


async def test_avatar_track_emits_source_frames(monkeypatch):
    pytest.importorskip("av")
    pytest.importorskip("aiortc")
    from agent_voice.video import AvatarVideoTrack
    src = _FakeAvatarSource()
    track = AvatarVideoTrack(src)
    f1 = await track.recv()
    f2 = await track.recv()
    assert src.calls == 2
    assert f1.format.name == "yuv420p"
    assert (f1.width, f1.height) == (320, 240)
    assert f2.pts > f1.pts
    assert track.blank_frames == 0


async def test_avatar_track_blank_on_none_frame():
    pytest.importorskip("aiortc")
    from agent_voice.video import AvatarVideoTrack
    track = AvatarVideoTrack(lambda w, h, pts, fps: None)
    frame = await track.recv()  # never faked pixels: blank + counter
    assert frame is not None and track.blank_frames == 1


def test_avatar_source_env_resolution(monkeypatch):
    import sys, types
    import agent_voice.video as vmod
    fake_mod = types.ModuleType("fake_avatar_mod")
    fake_mod.SOURCE = _FakeAvatarSource()
    monkeypatch.setitem(sys.modules, "fake_avatar_mod", fake_mod)
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", None)
    monkeypatch.setenv("AGENT_VOICE_AVATAR_SOURCE", "fake_avatar_mod:SOURCE")
    track = vmod.make_avatar_track()
    assert track._source is fake_mod.SOURCE
    cap = vmod.video_capability()
    assert cap["avatar"] is True


def test_avatar_capability_honest_when_unconfigured(monkeypatch):
    import agent_voice.video as vmod
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", None)
    monkeypatch.delenv("AGENT_VOICE_AVATAR_SOURCE", raising=False)
    cap = vmod.video_capability()
    assert cap["avatar"] is False
    assert "avatar unavailable" in cap["avatar_detail"]


# --- SID genome binding (947f9f5) --------------------------------------------

def test_genome_from_card_derivation():
    from agent_voice.video import genome_from_card
    assert genome_from_card(None) is None
    assert genome_from_card({}) is None
    assert genome_from_card({"name": "No ID Corp"}) is None
    g = genome_from_card({"id": "demo-cafe", "name": "Demo Cafe",
                          "format": "business-card/0.2"})
    assert g["id"] == "demo-cafe" and g["name"] == "Demo Cafe"
    assert g["schema_version"]  # SID requires non-empty
    # Explicit genome document on the card passes through untouched.
    real = {"schema_version": "sid/9", "id": "x", "extra": 1}
    assert genome_from_card({"id": "demo-cafe", "avatar_genome": real}) == real


def test_sid_factory_autobind_from_card(monkeypatch):
    """AGENT_VOICE_VIDEO=avatar, nothing registered/env: SID factory is\n    bound caller-side with a genome derived from the call's CARD."""
    import sys, types
    import agent_voice.video as vmod
    seen = {}

    class _Src(_FakeAvatarSource):
        pass

    def factory(genome):
        seen["genome"] = genome
        return _Src()

    fake_sid = types.ModuleType("sid_character_engine")
    fake_sid.make_avatar_frame_source = factory
    monkeypatch.setitem(sys.modules, "sid_character_engine", fake_sid)
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", None)
    monkeypatch.delenv("AGENT_VOICE_AVATAR_SOURCE", raising=False)
    track = vmod.make_avatar_track(card={"id": "demo-cafe", "name": "Demo"})
    assert isinstance(track._source, _Src)
    assert seen["genome"]["id"] == "demo-cafe"


def test_sid_factory_env_form_binds_genome(monkeypatch):
    """Env form 'sid_character_engine:make_avatar_frame_source' resolves to\n    the factory; genome must come from the CARD at call time."""
    import sys, types
    import agent_voice.video as vmod
    seen = {}

    def factory(genome):
        seen["genome"] = genome
        return _FakeAvatarSource()

    fake_sid = types.ModuleType("sid_character_engine")
    fake_sid.make_avatar_frame_source = factory
    monkeypatch.setitem(sys.modules, "sid_character_engine", fake_sid)
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", None)
    monkeypatch.setenv("AGENT_VOICE_AVATAR_SOURCE",
                       "sid_character_engine:make_avatar_frame_source")
    track = vmod.make_avatar_track(card={"id": "demo-cafe"})
    assert isinstance(track._source, _FakeAvatarSource)
    assert seen["genome"]["id"] == "demo-cafe"
    # No CARD/genome: honest blocker, never a guessed identity.
    with pytest.raises(RuntimeError, match="avatar unavailable"):
        vmod.make_avatar_track(card=None)
