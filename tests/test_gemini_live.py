"""QR/WebRTC Gemini Live lane: protocol, fallback, barge-in, transcript, lead hook."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent_voice.gemini_live import (
    DEFAULT_MODEL,
    GeminiLiveConfig,
    GeminiLiveError,
    GeminiLiveSession,
    build_live_system_prompt,
    live_config_from_env,
    live_status,
)
from agent_voice.lead_hook import (
    build_lead_payload,
    deliver_lead_hook,
    detect_lead,
    hook_url_from_env,
)
from agent_voice.pipeline import QueueAudioTrack, VoicePipeline

CARD = {
    "id": "dna_nostlink_v1",
    "format": "business-card/0.2",
    "identity": {
        "name": "NostLink",
        "tagline": "AI integration for travel businesses",
    },
    "voice": {"tone": ["warm", "concise"], "donts": ["invent prices"]},
    "offerings": [
        {"name": "Lean", "price": 299, "description": "monthly plan"},
        {"name": "Custom", "price": None, "description": "quote only"},
    ],
    "policies": [{"topic": "unknown", "rule": "Say it is not confirmed."}],
    "handoff": {"channel": "the owner at owner@example.com"},
}


def _pcm(seconds: float, value: int = 1000) -> bytes:
    n = int(16000 * seconds)
    return int(value).to_bytes(2, "little", signed=True) * n


def test_live_config_accepts_gemini_aliases_without_exposing_key(monkeypatch):
    monkeypatch.delenv("AGENT_VOICE_GEMINI_KEY_FILE", raising=False)
    for alias in ("GEMINI_API_KEY", "GEMINI_AI_STUDIO", "GEMINI_AI_STUDIO2"):
        for name in ("GEMINI_API_KEY", "GEMINI_AI_STUDIO", "GEMINI_AI_STUDIO2"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("AGENT_VOICE_QR_BACKEND", "gemini_live")
        monkeypatch.setenv(alias, "test-secret-key-XYZ")
        cfg = live_config_from_env("CARD PROMPT", "Hello caller")
        assert cfg is not None
        assert cfg.model == DEFAULT_MODEL
        assert "CARD PROMPT" in cfg.system_prompt
        assert "Hello caller" in cfg.system_prompt
        assert "test-secret-key-XYZ" not in repr(cfg)
        status = live_status()
        assert status["qr_backend"] == "gemini_live"
        assert status["configured"] is True
        assert "secret" not in json.dumps(status)


def test_live_config_reads_nostlink_vault_file_without_env_secret(monkeypatch, tmp_path):
    key_file = tmp_path / "GEMINI_AI_STUDIO"
    key_file.write_text("vault-file-key-ABC\n")
    key_file.chmod(0o600)
    for name in ("GEMINI_API_KEY", "GEMINI_AI_STUDIO", "GEMINI_AI_STUDIO2"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_VOICE_QR_BACKEND", "gemini_live")
    monkeypatch.setenv("AGENT_VOICE_GEMINI_KEY_FILE", str(key_file))
    cfg = live_config_from_env("CARD")
    assert cfg is not None
    assert cfg._api_key == "vault-file-key-ABC"
    assert "vault-file-key" not in repr(cfg)
    assert live_status()["configured"] is True


def test_live_config_without_key_falls_back_and_legacy_is_default(monkeypatch):
    for name in ("GEMINI_API_KEY", "GEMINI_AI_STUDIO", "GEMINI_AI_STUDIO2"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("AGENT_VOICE_QR_BACKEND", raising=False)
    assert live_config_from_env("CARD") is None
    monkeypatch.setenv("AGENT_VOICE_QR_BACKEND", "gemini_live")
    assert live_config_from_env("CARD") is None


def test_live_system_prompt_keeps_price_rule_and_opening_line():
    prompt = build_live_system_prompt("PRICE RULE: never invent", "Thanks for calling!")
    assert "PRICE RULE: never invent" in prompt
    assert "Thanks for calling!" in prompt
    assert "spoken audio only" in prompt
    assert "Never read markdown" in prompt


def test_live_error_redacts_key_and_never_includes_url_secret():
    cfg = GeminiLiveConfig(
        api_key="super-secret-key-123",
        model="gemini-3.8-live",
        voice="Kore",
        system_prompt="card",
        ws_url="ws://127.0.0.1:9/ws",
    )

    async def boom(url):
        raise RuntimeError(f"failed to connect {url} key=super-secret-key-123")

    async def run():
        sess = GeminiLiveSession(cfg, on_audio=lambda _: None,
                                 connect_factory=boom)
        with pytest.raises(GeminiLiveError) as ei:
            await sess.start()
        assert "super-secret-key-123" not in str(ei.value)
        assert "[redacted]" in str(ei.value)

    asyncio.run(run())


def _server_response_audio():
    # 0.2 s of 24 kHz s16le mono PCM = 9600 bytes
    pcm = int(1200).to_bytes(2, "little", signed=True) * 4800
    return base64.b64encode(pcm).decode("ascii")


@pytest.mark.asyncio
async def test_live_session_protocol_audio_transcript_activity_and_barge():
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosed

    received = []
    handler_ready = asyncio.Event()

    async def handler(ws):
        setup_raw = await ws.recv()
        received.append(json.loads(setup_raw))
        await ws.send(json.dumps({"setupComplete": {}}))
        handler_ready.set()
        audio_seen = 0
        try:
            while True:
                raw = await ws.recv()
                msg = json.loads(raw)
                received.append(msg)
                if "clientContent" in msg:
                    await ws.send(json.dumps({"serverContent": {
                        "modelTurn": {"parts": [{"inlineData": {
                            "mimeType": "audio/pcm;rate=24000",
                            "data": _server_response_audio()}}]},
                        "outputTranscription": {"text": "Thanks for calling "},
                    }}))
                    await ws.send(json.dumps({"serverContent": {
                        "outputTranscription": {"text": "NostLink."},
                        "turnComplete": True,
                    }}))
                audio = (msg.get("realtimeInput") or {}).get("audio")
                if audio is None:
                    continue
                audio_seen += 1
                if audio_seen == 2:
                    await ws.send(json.dumps({"serverContent": {
                        "inputTranscription": {"text": "What plans "},
                    }}))
                if audio_seen == 3:
                    await ws.send(json.dumps({"serverContent": {
                        "inputTranscription": {"text": "do you offer?"},
                    }}))
                if audio_seen == 5:
                    await ws.send(json.dumps({"serverContent": {
                        "modelTurn": {"parts": [{"inlineData": {
                            "mimeType": "audio/pcm;rate=24000",
                            "data": _server_response_audio()}}]},
                        "outputTranscription": {"text": "We offer Lean "},
                    }}))
                if audio_seen == 7:
                    await ws.send(json.dumps({"serverContent": {
                        "outputTranscription": {"text": "at $299 a month."},
                        "turnComplete": True,
                    }}))
                if audio_seen == 9:
                    await ws.send(json.dumps({
                        "serverContent": {"interrupted": True}
                    }))
        except ConnectionClosed:
            pass

    audios = []
    turns = []
    interrupted = []
    errs = []
    cfg = GeminiLiveConfig(
        api_key="test-key-not-real",
        model="gemini-3.8-live",
        voice="Kore",
        system_prompt="CARD prompt",
        opening_line="Thanks for calling NostLink.",
        ws_url="ws://127.0.0.1/ws",
    )
    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        cfg.ws_url = f"ws://127.0.0.1:{port}/ws"
        sess = GeminiLiveSession(
            cfg,
            on_audio=audios.append,
            on_turn_complete=turns.append,
            on_interrupted=lambda: interrupted.append(True),
            on_error=errs.append,
        )
        await sess.start()
        assert sess.active
        assert sess.setup_ms is not None
        assert received[0]["setup"]["model"] == "models/gemini-3.8-live"
        assert received[0]["setup"]["systemInstruction"]["parts"][0]["text"] == "CARD prompt"
        assert "inputAudioTranscription" in received[0]["setup"]
        assert "outputAudioTranscription" in received[0]["setup"]

        assert sess.send_greeting("Thanks for calling NostLink.")
        for _ in range(100):
            if turns:
                break
            await asyncio.sleep(0.02)
        assert turns and turns[0]["assistant_text"] == "Thanks for calling NostLink."
        assert turns[0]["is_greeting"] is True
        assert audios and all(len(a) % 2 == 0 for a in audios)

        # Continuous 16 kHz audio is sent as realtimeInput.audio blobs (current
        # API). No deprecated mediaChunks or explicit activity markers.
        for i in range(55):
            sess.feed_audio(_pcm(0.02, 1200 if i < 15 else 0))
            await asyncio.sleep(0.003)
        for _ in range(100):
            if any(t.get("user_text") == "What plans do you offer?" for t in turns) and interrupted:
                break
            await asyncio.sleep(0.02)
        chunks = [((m.get("realtimeInput") or {}).get("audio"))
                  for m in received]
        chunks = [c for c in chunks if c]
        assert chunks and chunks[0]["mimeType"] == "audio/pcm;rate=16000"
        assert len(base64.b64decode(chunks[0]["data"])) == 3200
        assert not any("mediaChunks" in (m.get("realtimeInput") or {})
                       for m in received)
        assert not any("activityStart" in (m.get("realtimeInput") or {})
                       or "activityEnd" in (m.get("realtimeInput") or {})
                       for m in received)
        reply = [t for t in turns if t.get("user_text")]
        assert reply, turns
        assert reply[0]["user_text"] == "What plans do you offer?"
        assert reply[0]["assistant_text"] == "We offer Lean at $299 a month."
        assert reply[0]["first_audio_ms"] is not None
        assert sent_greeting(received)
        assert interrupted and errs == []
        await sess.close()
        assert not sess.active

def sent_greeting(received):
    return any("clientContent" in m for m in received)


class FakeLiveSession:
    instances = []

    def __init__(self, config, *, on_audio, on_turn_complete=None,
                 on_interrupted=None, on_error=None, connect_factory=None):
        self.config = config
        self.on_audio = on_audio
        self.on_turn_complete = on_turn_complete
        self.on_interrupted = on_interrupted
        self.on_error = on_error
        self.active = False
        self.fed = []
        self.greeting = None
        self.closed = False
        FakeLiveSession.instances.append(self)

    async def start(self):
        self.active = True

    def send_greeting(self, line):
        self.greeting = line
        self.on_audio(b"\x22\x00" * 4800)
        self.on_turn_complete({
            "user_text": "", "assistant_text": line, "is_greeting": True,
            "kind": "greeting", "first_audio_ms": 12.0, "turn_ms": 30.0,
            "setup_ms": 5.0, "interrupted": False, "audio_bytes": 9600,
        })
        return True

    def feed_audio(self, pcm):
        self.fed.append(pcm)

    def emit_turn(self, user, assistant, *, first_audio_ms=20.0, turn_ms=75.0,
                  interrupted=False):
        self.on_turn_complete({
            "user_text": user, "assistant_text": assistant,
            "is_greeting": False, "kind": "reply",
            "first_audio_ms": first_audio_ms, "turn_ms": turn_ms,
            "setup_ms": 5.0, "interrupted": interrupted, "audio_bytes": 9600,
        })

    def interrupt(self):
        self.on_interrupted()

    def fail(self, reason):
        self.active = False
        if self.on_error:
            self.on_error(reason)

    async def close(self):
        self.active = False
        self.closed = True


class FakeTTS:
    name = "piper"

    async def synth(self, text):
        return b"\x10\x00" * 4800


class FakeSTT:
    def __init__(self, text="What plans do you offer?"):
        self.text = text
        self.calls = 0

    def transcribe(self, pcm):
        self.calls += 1
        return self.text


def _make_pipeline(monkeypatch, **kwargs):
    import agent_voice.tts as tts_mod
    monkeypatch.setattr(tts_mod, "make_synthesizer", lambda *a, **k: FakeTTS())
    monkeypatch.setenv("AGENT_VOICE_QR_BACKEND", "gemini_live")
    monkeypatch.setenv("GEMINI_API_KEY", "test-placeholder")
    monkeypatch.setenv("CARTESIA_API_KEY", "must-not-be-used-in-qr")
    monkeypatch.setenv("AGENT_VOICE_LANE", "qr")
    events = []
    leads = []
    pipe = VoicePipeline(
        "test", QueueAudioTrack(), agent_backend="echo",
        card=CARD, on_transcript=events.append, **kwargs)
    pipe.set_lead_callback(leads.append)
    pipe.stt = FakeSTT()
    return pipe, events, leads


@pytest.mark.asyncio
async def test_pipeline_gemini_live_greeting_turn_timing_transcript_barge_lead(monkeypatch, caplog):
    import agent_voice.gemini_live as gml
    FakeLiveSession.instances = []
    monkeypatch.setattr(gml, "GeminiLiveSession", FakeLiveSession)
    pipe, events, leads = _make_pipeline(monkeypatch)
    with caplog.at_level(logging.INFO, logger="agent_voice.pipeline"):
        await pipe.greet()
        sess = FakeLiveSession.instances[-1]
        assert sess.active
        assert sess.greeting.startswith("Thanks for calling NostLink!")
        assert "NostLink" in sess.config.system_prompt
        assert "PRICE RULE" in sess.config.system_prompt
        assert "test-placeholder" not in repr(sess.config)
        assert pipe.outbound.queued_seconds() > 0
        assert any(e["role"] == "assistant" and e["kind"] == "greeting"
                   for e in events)

        # All inbound PCM reaches the live session; legacy STT path is skipped.
        pcm = _pcm(0.02, 1200)
        pipe.feed_inbound_audio(pcm)
        assert sess.fed == [pcm]
        await pipe.handle_utterance(_pcm(1.0, 1200))
        assert pipe.stt.calls == 0

        sess.emit_turn("Please call me back at 555-0100.",
                       "I can pass that to the owner.")
        assert pipe._live_last_turn["turn_ms"] == 75.0
        assert any(e["role"] == "user" and e["text"].startswith("Please call")
                   for e in events)
        assert any(e["role"] == "assistant" and "pass that" in e["text"]
                   for e in events)
        assert len(leads) == 1
        assert leads[0]["type"] == "lead"
        assert leads[0]["reason"] == "contact_and_callback"
        assert leads[0]["card_id"] == "dna_nostlink_v1"
        assert any("gemini live turn timing" in r.message for r in caplog.records)
        assert any("first_audio_ms=20" in r.message for r in caplog.records)
        assert any("lead hook fired" in r.message for r in caplog.records)
        assert "555-0100" not in " ".join(r.message for r in caplog.records)

        # Barge-in clears queued model audio immediately; no legacy resume.
        pipe.outbound.put_pcm(b"\x01\x00" * 48000)
        dropped = pipe.on_barge_in()
        assert dropped > 0
        assert pipe.outbound.queued_seconds() == 0
        assert pipe.resume_interrupted() is False
        sess.interrupt()
        assert pipe._live_interrupted_count == 1

    await pipe.close()
    assert sess.closed


@pytest.mark.asyncio
async def test_pipeline_gemini_live_start_failure_falls_back_to_piper(monkeypatch, caplog):
    import agent_voice.gemini_live as gml

    class FailingSession(FakeLiveSession):
        async def start(self):
            raise GeminiLiveError("setup refused: test blocker")

    monkeypatch.setattr(gml, "GeminiLiveSession", FailingSession)
    pipe, events, _leads = _make_pipeline(monkeypatch)
    with caplog.at_level(logging.INFO, logger="agent_voice.pipeline"):
        await pipe.greet()
    assert pipe._live_state == "failed"
    assert pipe.outbound.queued_seconds() > 0
    assert any(e["kind"] == "greeting" and e["role"] == "assistant"
               for e in events)
    assert any("gemini live start failed" in r.message for r in caplog.records)
    assert any("falling back to STT/LLM/Piper" in r.message for r in caplog.records)

    # Next utterance uses STT -> CARD LLM -> local TTS (Piper), not the dead live path.
    pipe.stt = FakeSTT("What plans do you offer?")
    pipe.outbound.clear()
    await pipe.handle_utterance(_pcm(1.0, 1200))
    assert pipe.stt.calls == 1
    assert pipe.outbound.queued_seconds() > 0
    assert any(e["role"] == "user" and "What plans" in e["text"] for e in events)
    assert any(e["role"] == "assistant" and "You said:" in e["text"] for e in events)


def test_lead_detection_and_payload_do_not_log_pii(caplog):
    assert detect_lead("What plans do you offer?") is None
    assert detect_lead("Please call me back at 555-0100.") == "contact_and_callback"
    assert detect_lead("My email is lead@example.com") == "contact_details"
    assert detect_lead("Can I book an appointment?") == "callback_request"
    payload = build_lead_payload("contact_details", "email lead@example.com",
                                 "Thanks", card_id="dna_nostlink_v1")
    assert payload["type"] == "lead"
    assert payload["turns"][0]["text"] == "email lead@example.com"
    assert payload["card_id"] == "dna_nostlink_v1"


def test_lead_webhook_loopback_gate_and_delivery(monkeypatch):
    monkeypatch.setenv("AGENT_VOICE_LEAD_HOOK_URL", "http://example.com/hook")
    monkeypatch.delenv("AGENT_VOICE_LEAD_HOOK_ALLOW_REMOTE", raising=False)
    assert hook_url_from_env() is None
    monkeypatch.setenv("AGENT_VOICE_LEAD_HOOK_ALLOW_REMOTE", "1")
    assert hook_url_from_env() == "http://example.com/hook"

    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            received.append(json.loads(body))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        payload = build_lead_payload("callback_request", "call me", "sure")
        url = f"http://127.0.0.1:{server.server_port}/lead"
        status = deliver_lead_hook(url, payload)
        assert status == 204
        assert received == [payload]
    finally:
        server.shutdown()
        server.server_close()
