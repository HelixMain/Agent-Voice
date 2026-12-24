"""Fail-closed CARD startup and caller-page contract checks.

* `python -m agent_voice` refuses to start with no CARD, an unreadable CARD,
  or a CARD with an unsupported/unknown format, naming the blocker (exit 2).
* The shipped caller page validates `?npub`, defaults to the same relay as
  the endpoint, offers a recvonly video transceiver for the avatar track,
  shows the tile with a visible AI badge, and fails closed on no answer.
"""
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from agent_voice.__main__ import (
    DEFAULT_RELAY,
    CardConfigError,
    load_required_card,
)

REPO = Path(__file__).resolve().parents[1]
PAGE = REPO / "caller" / "index.html"


def test_load_required_card_refuses_missing_or_unusable(tmp_path):
    with pytest.raises(CardConfigError, match="AGENT_VOICE_CARD is not set"):
        load_required_card(None)
    with pytest.raises(CardConfigError, match="AGENT_VOICE_CARD is not set"):
        load_required_card("  ")
    with pytest.raises(CardConfigError, match="not found"):
        load_required_card(str(tmp_path / "missing.md"))
    empty = tmp_path / "CARD.md"
    empty.write_text("---\nformat: business-card/0.2\nid: dna_x\n---\n# No Identity\n")
    with pytest.raises(CardConfigError, match="no identity.name"):
        load_required_card(str(empty))
    bad = tmp_path / "bad.md"
    bad.write_text("---\nformat: business-card/9.9\nid: dna_x\n---\n"
                   "# Bad\n\n## Identity\n- **Name:** Bad\n")
    with pytest.raises(CardConfigError, match="9.9"):
        load_required_card(str(bad))


def _run_module(tmp_path, card_path=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO / "src")] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p])
    env["AGENT_VOICE_STATE"] = str(tmp_path / "state")
    env["AGENT_VOICE_SECKEY"] = secrets.token_hex(32)
    env["AGENT_VOICE_RELAYS"] = "ws://127.0.0.1:1"
    env["AGENT_VOICE_BACKEND"] = "echo"
    env.pop("AGENT_VOICE_CARD", None)
    if card_path is not None:
        env["AGENT_VOICE_CARD"] = str(card_path)
    return subprocess.run(
        [sys.executable, "-m", "agent_voice"], cwd=REPO, env=env,
        capture_output=True, text=True, timeout=30)


def test_module_refuses_startup_without_or_with_bad_card(tmp_path):
    pytest.importorskip("agent_phone")
    no_card = _run_module(tmp_path)
    assert no_card.returncode == 2
    assert "AGENT_VOICE_CARD is not set" in no_card.stderr
    assert "refusing to start (fail closed)" in no_card.stderr

    bad = tmp_path / "CARD.md"
    bad.write_text("---\nformat: business-card/9.9\nid: dna_bad\n---\n"
                   "# Bad\n\n## Identity\n- **Name:** Bad\n")
    bad_run = _run_module(tmp_path / "bad-state", bad)
    assert bad_run.returncode == 2
    assert "9.9" in bad_run.stderr
    assert "refusing to start (fail closed)" in bad_run.stderr


def test_shipped_caller_page_contract():
    html = PAGE.read_text()
    # Same default relay cascade as the endpoint, no dead host left behind.
    assert f"params.get('relay') || '{DEFAULT_RELAY}'" in html
    assert "omokoda" not in html
    # damus.io is an intentional third fallback in the default cascade now.
    assert "relay.damus.io" in html
    # Required npub validation + explicit missing/invalid/no-answer refusals.
    assert "Missing ?npub= in URL" in html
    assert "Invalid ?npub= in URL" in html
    assert "No answer" in html and "RING_TIMEOUT_MS" in html
    assert "card_missing" in html
    # Avatar tile with visible AI label + recvonly video offer.
    assert 'id="avatarTile"' in html and "hidden" in html
    assert 'aria-label="AI avatar"' in html and ">AI</span>" in html
    assert "addTransceiver('video'" in html
    assert "direction: 'recvonly'" in html
    # Synthesized WebAudio life cues + visible state labels (no audio assets).
    assert 'id="status" data-state="idle"' in html
    for state in ("calling", "connected", "listening", "thinking",
                  "speaking", "reconnecting", "error"):
        assert state in html
    for cue in ("initAudioCues", "cueRingback", "cueConnected",
                "cueThinking", "cueReconnect", "cueError", "cueMute",
                "cueHangup", "stateWatchdog"):
        assert cue in html
    assert "<audio" in html and "id=\"micMeter\"" in html


async def test_endpoint_without_card_refuses_before_media(monkeypatch):
    pytest.importorskip("agent_phone")
    pytest.importorskip("aiortc")
    from agent_phone import Identity, build_offer
    from agent_phone.signaling import parse_signal_verified
    from aiortc import RTCPeerConnection
    from agent_voice.endpoint import VoiceEndpoint
    from agent_voice.pipeline import QueueAudioTrack

    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep = VoiceEndpoint(callee, [], card=None, agent_backend="echo")
    published = []

    async def capture(ev):
        published.append(ev)

    ep._publish = capture
    caller_pc = RTCPeerConnection()
    caller_pc.addTrack(QueueAudioTrack())
    await caller_pc.setLocalDescription(await caller_pc.createOffer())
    call_id = "face000000000001"
    await ep._handle_event(build_offer(
        caller, bytes.fromhex(callee.pubkey_hex),
        caller_pc.localDescription.sdp, call_id))
    assert call_id not in ep.peer_connections
    assert call_id not in ep.callers
    assert not ep.session_records
    reasons = []
    for ev in published:
        try:
            sig = parse_signal_verified(ev, caller).signal
        except Exception:
            continue
        if sig.call_id == call_id:
            reasons.append(sig.reason)
    assert "refused:card_missing" in reasons
    await caller_pc.close()
