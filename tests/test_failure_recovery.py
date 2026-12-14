"""Checklist §14: failure recovery on the audio-only fail-closed path.

One real failure, refused/degraded BY NAME, then the same running endpoint
recovers - no restart, no invented frames:

  * AGENT_VOICE_VIDEO=avatar with no renderer is a real outage of the
    optional video source. The call must still be answered audio-only and
    the exact blocker must be logged; the caller's video m-line is refused
    (port 0) and not one video frame is sent (never a placeholder).
  * when the source becomes available (registered in-process), the NEXT
    call on the same VoiceEndpoint must negotiate real avatar video and
    deliver frames to the caller, while audio keeps flowing both times.

This complements the static no-source tests: those prove the degradation,
this proves it is recoverable and that audio-only is honest, not sticky
silent success.
"""
import asyncio
import logging
import secrets
import sys
from pathlib import Path

import pytest

pytest.importorskip("agent_phone")
pytest.importorskip("aiortc")
pytest.importorskip("av")

from agent_phone import Identity, SignalType, build_offer  # noqa: E402
from agent_phone.signaling import parse_signal_verified  # noqa: E402
from aiortc import RTCPeerConnection, RTCSessionDescription  # noqa: E402

import agent_voice.video as vmod  # noqa: E402
from agent_voice.endpoint import VoiceEndpoint  # noqa: E402
from agent_voice.pipeline import QueueAudioTrack  # noqa: E402
from agent_voice.video import AvatarVideoTrack, TestPatternVideoTrack  # noqa: E402

CALL_FAILED = "aaaaaaaaaaaaaaaa"
CALL_RECOVERED = "bbbbbbbbbbbbbbbb"


class FakeAvatarSource:
    """A real frame source that appears only for the recovery call."""

    def __init__(self):
        self.calls = 0

    def next_frame(self, width, height, pts, fps):
        import numpy as np
        self.calls += 1
        arr = np.zeros((height, width, 3), dtype=np.uint8)
        arr[:, :] = (10, 200, 10)
        arr[:, (pts * 4) % width:(pts * 4) % width + 16] = (255, 255, 0)
        return arr


def _pub(idt):
    return bytes.fromhex(idt.pubkey_hex)


async def _offer_with_video():
    pc = RTCPeerConnection()
    pc.addTrack(QueueAudioTrack())
    pc.addTrack(TestPatternVideoTrack())  # caller offers m=video
    await pc.setLocalDescription(await pc.createOffer())
    return pc, pc.localDescription.sdp


def _answer_sdp(published, caller, call_id):
    for ev in published:
        try:
            sig = parse_signal_verified(ev, caller).signal
        except Exception:
            continue
        if sig.type is SignalType.ANSWER and sig.call_id == call_id:
            return sig.sdp
    return None


def _video_line(sdp: str) -> str:
    for line in sdp.splitlines():
        if line.startswith("m=video"):
            return line
    return ""


def _video_rejected(sdp: str) -> bool:
    line = _video_line(sdp)
    return line.split()[1] == "0" if len(line.split()) > 1 else line == ""


def _drain(pc, received):
    @pc.on("track")
    def on_track(track):
        async def loop():
            while True:
                await track.recv()
                received[track.kind] += 1
        asyncio.ensure_future(loop())


async def _until(predicate, timeout=8.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.1)
    return predicate()


async def test_avatar_outage_degrades_by_name_then_recovers(monkeypatch, caplog):
    monkeypatch.setenv("AGENT_VOICE_VIDEO", "avatar")
    monkeypatch.delenv("AGENT_VOICE_AVATAR_SOURCE", raising=False)
    monkeypatch.setattr(vmod, "_AVATAR_SOURCE", None)
    monkeypatch.setitem(sys.modules, "sid_character_engine", None)

    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep = VoiceEndpoint(callee, [], card={"id": "recovery-test"},
                       agent_backend="echo")
    published = []

    async def capture(ev):
        published.append(ev)

    ep._publish = capture

    # --- failure: renderer absent -> audio-only, named, honest -------------
    pc_failed, sdp_failed = await _offer_with_video()
    received_failed = {"audio": 0, "video": 0}
    _drain(pc_failed, received_failed)

    with caplog.at_level(logging.WARNING, logger="agent_voice.endpoint"):
        await ep._handle_event(
            build_offer(caller, _pub(callee), sdp_failed, CALL_FAILED))

    answer_failed = _answer_sdp(published, caller, CALL_FAILED)
    assert answer_failed is not None
    assert _video_rejected(answer_failed), _video_line(answer_failed)

    pc1 = ep.peer_connections[CALL_FAILED]
    senders = pc1.getSenders()
    assert not any(isinstance(s.track, AvatarVideoTrack) for s in senders)
    assert any(getattr(s.track, "kind", "") == "audio" for s in senders)

    blocker = caplog.text
    assert "avatar unavailable, continuing audio-only:" in blocker
    assert "sid_character_engine not importable" in blocker

    try:
        await pc_failed.setRemoteDescription(
            RTCSessionDescription(sdp=answer_failed, type="answer"))
        assert await _until(
            lambda: pc_failed.connectionState == "connected"
            and received_failed["audio"] > 0)
        assert received_failed["video"] == 0, received_failed
    finally:
        await ep._close_call(CALL_FAILED, reason="test")
        await pc_failed.close()

    # --- recovery: source appears; same process, next call gets video ------
    source = FakeAvatarSource()
    vmod.register_avatar_source(source)  # no restart

    pc_ok, sdp_ok = await _offer_with_video()
    received_ok = {"audio": 0, "video": 0}
    _drain(pc_ok, received_ok)
    await ep._handle_event(
        build_offer(caller, _pub(callee), sdp_ok, CALL_RECOVERED))

    answer_ok = _answer_sdp(published, caller, CALL_RECOVERED)
    assert answer_ok is not None
    assert not _video_rejected(answer_ok), _video_line(answer_ok)

    pc2 = ep.peer_connections[CALL_RECOVERED]
    assert any(isinstance(s.track, AvatarVideoTrack)
               for s in pc2.getSenders())

    try:
        await pc_ok.setRemoteDescription(
            RTCSessionDescription(sdp=answer_ok, type="answer"))
        assert await _until(
            lambda: pc_ok.connectionState == "connected"
            and received_ok["video"] >= 5
            and received_ok["audio"] > 0)
        assert received_ok["video"] >= 5, received_ok
        assert received_ok["audio"] > 0, received_ok
        assert source.calls >= 5
    finally:
        await ep._close_call(CALL_RECOVERED, reason="test")
        await pc_ok.close()


def test_preexisting_state_loads_unchanged_and_corrupt_state_refused(tmp_path, monkeypatch):
    """Upgrade: state written by the previous version still loads, byte for byte.

    The seckey file format (bare hex, 0600) predates this slice and is
    untouched by it. A deployment upgrading in place must come up as the
    SAME identity: the loader returns the stored key and does not rewrite
    or rotate the file. The failure twin: a corrupt state file is refused
    with ValueError and left untouched - never silently replaced by a
    freshly invented identity (which would change the agent's npub).
    """
    from agent_voice.__main__ import _load_or_create_seckey

    monkeypatch.delenv("AGENT_VOICE_SECKEY", raising=False)
    state = tmp_path / "state"
    state.mkdir()
    keyfile = state / "seckey"
    stored = secrets.token_hex(32)
    keyfile.write_text(stored)
    keyfile.chmod(0o600)

    loaded = _load_or_create_seckey(state)
    assert loaded.hex() == stored
    assert keyfile.read_text() == stored  # untouched, not rotated

    keyfile.write_text("not-hex-garbage")
    with pytest.raises(ValueError):
        _load_or_create_seckey(state)
    assert keyfile.read_text() == "not-hex-garbage"  # refused, not invented over


def _declared_requirements() -> set[str]:
    """Package names declared on requirement lines (comments stripped)."""
    req = Path(__file__).resolve().parents[1] / "requirements.txt"
    names: set[str] = set()
    for raw in req.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        name = line.split("@", 1)[0].split("[", 1)[0]
        for sep in (">=", "==", "<=", "~=", "!=", ">", "<", "="):
            name = name.split(sep, 1)[0]
        names.add(name.strip().lower().replace("_", "-"))
    return names


def test_documented_install_declares_speech_and_llm_client():
    """A clean `pip install -r requirements.txt` must be able to speak and answer.

    The §14 clean-install check at 4f6bd5e proved both were missing from the
    documented install: startup logged "prewarm skipped: no TTS available"
    and the default `deepseek` backend would raise ImportError on the first
    call. Both are lazily imported, so the suite stayed green while a fresh
    deployment could neither talk nor think.
    """
    names = _declared_requirements()
    assert "piper-tts" in names, "requirements.txt must install the TTS engine"
    assert "openai" in names, "requirements.txt must install the default LLM client"

