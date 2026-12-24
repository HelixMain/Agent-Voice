"""Richer NostLink caller/landing contract and public CARD projection."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agent_voice.__main__ import DEFAULT_RELAY
from agent_voice.http_server import public_card

REPO = Path(__file__).resolve().parents[1]
PAGE = REPO / "caller" / "index.html"


def test_rich_landing_is_card_grounded_and_honest():
    html = PAGE.read_text()
    # Landing chrome and honest doors.
    assert "NostLink" in html and 'aria-label="NostLink logo"' in html
    assert "Company information" in html and "Agent doors" in html
    assert "Use my agent" in html and "Email" in html and "Talk" in html
    assert "No phone number confirmed" in html
    assert "No SMS number confirmed" in html
    assert "No agent endpoint on CARD" in html
    # CARD data is fetched from the public projection, never hardcoded.
    assert "https://voice.helixmain.duckdns.org/public-card" in html
    assert "https://voice.helixmain.duckdns.org/chat" in html
    assert "textOrNull" in html and "renderCard" in html
    assert "textContent" in html
    # No invented contact details or fixed pricing in the page source.
    for forbidden in ("swibe.techgnosis@gmail.com", "$299", "$500", "$1,500",
                      "24/7", "opening hours"):
        assert forbidden not in html
    # Transcript data channel and WebAudio life cues survive the merge.
    assert "createDataChannel('transcript')" in html
    assert "receiveTranscript" in html and "addTranscriptLine" in html
    assert "initAudioCues" in html and "cueRingback" in html
    assert "cueConnected" in html and "cueThinking" in html
    assert "cueReconnect" in html and "cueError" in html
    assert "cueMute" in html and "cueHangup" in html
    assert f"params.get('relay') || '{DEFAULT_RELAY}'" in html
    assert "omokoda" not in html
    assert "Missing ?npub= in URL" in html and "Invalid ?npub= in URL" in html
    # The button starts a call, and hangs up while a call is active.
    assert "if (pc || stream) hangup();" in html


def test_public_card_drops_private_and_unknown_fields():
    raw = {
        "format": "business-card/0.2",
        "id": "dna_test",
        "version": 3,
        "organizationId": "org_private",
        "provenance": {"source": "private scrape"},
        "field_provenance": {"identity.email": {"confidence": 0.4}},
        "secrets": {"api_key": "never"},
        "identity": {
            "name": "Test Co", "tagline": "Tag", "elevator_pitch": "Pitch",
            "email": "hello@example.test", "website": "https://example.test",
            "phone": None, "hours": None, "private_notes": "internal only",
            "owner_margin": "90%",
        },
        "offerings": [{
            "name": "Plan", "price": 10, "price_hint": "$10/mo",
            "description": "Desc", "internal_cost": 1,
        }],
        "policies": [{"topic": "Refunds", "rule": "None"}],
        "knowledge": [{"topic": "Fact", "text": "True"}],
        "handoff": {"channel": "email", "instruction": "Escalate"},
        "visual": {"primary_color": "#123456"},
    }
    out = public_card(raw)
    assert "provenance" not in out and "field_provenance" not in out
    assert "organizationId" not in out and "secrets" not in out
    assert out["identity"]["name"] == "Test Co"
    assert out["identity"]["phone"] is None
    assert "private_notes" not in out["identity"]
    assert "owner_margin" not in out["identity"]
    assert "internal_cost" not in out["offerings"][0]
    assert public_card(None) == {}


class _FakeSTT:
    def __init__(self, text):
        self.text = text

    def transcribe(self, pcm16k):
        return self.text


class _FakeTTS:
    name = "fake"

    async def synth(self, text):
        return b"\x10\x00" * 2400


def test_pipeline_emits_user_and_assistant_transcript_events(monkeypatch):
    import agent_voice.pipeline as pipe_mod

    class Out(pipe_mod.QueueAudioTrack):
        pass

    events = []
    monkeypatch.setattr(pipe_mod, "Transcriber",
                        lambda *a, **k: _FakeSTT("Do you have a phone number?"))
    pipe = pipe_mod.VoicePipeline(
        "test", Out(), agent_backend="echo",
        card={"identity": {"name": "Test Co"}},
        on_transcript=events.append)
    pipe.tts = _FakeTTS()
    pcm = (1000).to_bytes(2, "little", signed=True) * 10000
    asyncio.run(pipe.handle_utterance(pcm))
    roles = [e["role"] for e in events if e.get("type") == "transcript"]
    assert roles == ["user", "assistant"]
    assert all(e.get("final") is True for e in events)
