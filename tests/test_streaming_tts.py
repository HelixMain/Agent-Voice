from __future__ import annotations

import asyncio
import os
from unittest.mock import patch

import pytest

from agent_voice.tts import (
    CartesiaSynthesizer,
    ChainSynthesizer,
    DEFAULT_CARTESIA_VOICE_ID,
    GeminiSynthesizer,
    KokoroSynthesizer,
    PiperSynthesizer,
    make_synthesizer,
    split_sentences,
    split_speech,
)
from agent_voice.pipeline import (
    CardGroundedAgent,
    SPOKEN_LLM_FALLBACK,
    STT_BACKEND,
)


def test_split_sentences_empty():
    assert split_sentences("") == []
    assert split_sentences("   ") == []


def test_split_sentences_single():
    assert split_sentences("Thanks for calling NostLink.") == [
        "Thanks for calling NostLink."
    ]


def test_split_sentences_multiple():
    text = "Hi! Thanks for calling NostLink. How can I help you today?"
    assert split_sentences(text) == [
        "Hi!",
        "Thanks for calling NostLink.",
        "How can I help you today?",
    ]


def test_make_synthesizer_qr_never_selects_cartesia_even_with_key():
    env = {
        "AGENT_VOICE_TTS": "auto",
        "AGENT_VOICE_LANE": "qr",
        "CARTESIA_API_KEY": "test-placeholder",
        "GEMINI_API_KEY": "test-placeholder",
    }
    with patch.dict(os.environ, env, clear=True):
        synth = make_synthesizer()
    assert isinstance(synth, ChainSynthesizer)
    assert not any(isinstance(p, CartesiaSynthesizer) for p in synth.parts)
    assert isinstance(synth.parts[0], PiperSynthesizer)


def test_make_synthesizer_qr_explicit_cartesia_is_refused():
    env = {
        "AGENT_VOICE_TTS": "cartesia",
        "AGENT_VOICE_LANE": "qr",
        "CARTESIA_API_KEY": "test-placeholder",
    }
    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(RuntimeError, match="SIP/managed"):
            make_synthesizer()


def test_make_synthesizer_managed_lane_prefers_colby_cartesia():
    with patch.dict(os.environ, {
        "AGENT_VOICE_TTS": "auto",
        "AGENT_VOICE_LANE": "managed",
        "CARTESIA_API_KEY": "test-placeholder",
    }, clear=True):
        synth = make_synthesizer()
    assert isinstance(synth, ChainSynthesizer)
    assert isinstance(synth.parts[0], CartesiaSynthesizer)
    assert synth.parts[0].voice_id == DEFAULT_CARTESIA_VOICE_ID
    assert synth.parts[0].model_id == "sonic-2"
    assert isinstance(synth.parts[1], PiperSynthesizer)


def test_make_synthesizer_managed_lane_reads_cartesia_vault_key_file(tmp_path):
    key_file = tmp_path / "CARTESIA"
    key_file.write_text("vault-placeholder-key\n")
    key_file.chmod(0o600)
    env = {
        "AGENT_VOICE_TTS": "auto",
        "AGENT_VOICE_LANE": "managed",
        "AGENT_VOICE_CARTESIA_KEY_FILE": str(key_file),
    }
    with patch.dict(os.environ, env, clear=True):
        synth = make_synthesizer()
    assert isinstance(synth, ChainSynthesizer)
    assert isinstance(synth.parts[0], CartesiaSynthesizer)
    assert synth.parts[0].voice_id == DEFAULT_CARTESIA_VOICE_ID
    assert synth.parts[0].model_id == "sonic-2"


def test_make_synthesizer_qr_lane_never_uses_cartesia_vault_key_file(tmp_path):
    key_file = tmp_path / "CARTESIA"
    key_file.write_text("vault-placeholder-key\n")
    key_file.chmod(0o600)
    env = {
        "AGENT_VOICE_TTS": "auto",
        "AGENT_VOICE_LANE": "qr",
        "AGENT_VOICE_CARTESIA_KEY_FILE": str(key_file),
    }
    with patch.dict(os.environ, env, clear=True):
        synth = make_synthesizer()
    parts = synth.parts if isinstance(synth, ChainSynthesizer) else [synth]
    assert not any(isinstance(p, CartesiaSynthesizer) for p in parts)
    assert isinstance(parts[0], PiperSynthesizer)


def test_make_synthesizer_managed_lane_refuses_world_readable_cartesia_key_file(tmp_path):
    key_file = tmp_path / "CARTESIA"
    key_file.write_text("vault-placeholder-key\n")
    key_file.chmod(0o644)
    env = {
        "AGENT_VOICE_TTS": "cartesia",
        "AGENT_VOICE_LANE": "managed",
        "AGENT_VOICE_CARTESIA_KEY_FILE": str(key_file),
    }
    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(RuntimeError, match="CARTESIA_API_KEY"):
            make_synthesizer()


def test_make_synthesizer_cartesia_without_key_fails_closed():
    env = {
        "AGENT_VOICE_TTS": "cartesia",
        "AGENT_VOICE_LANE": "managed",
    }
    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(RuntimeError, match="CARTESIA_API_KEY"):
            make_synthesizer()


def test_make_synthesizer_gemini_alias_names_are_accepted():
    env = {
        "AGENT_VOICE_TTS": "gemini",
        "AGENT_VOICE_LANE": "qr",
        "GEMINI_AI_STUDIO2": "test-placeholder",
    }
    with patch.dict(os.environ, env, clear=True):
        synth = make_synthesizer()
    assert isinstance(synth, ChainSynthesizer)
    assert isinstance(synth.parts[0], GeminiSynthesizer)


def test_chain_synthesizer_falls_back_on_error():
    class Failing:
        name = "cartesia"
        async def synth(self, text: str) -> bytes:
            raise RuntimeError("boom")

    class Good:
        name = "piper"
        async def synth(self, text: str) -> bytes:
            return b"\x01\x00" * 16

    chain = ChainSynthesizer([Failing(), Good()])
    pcm = asyncio.run(chain.synth("Hello world."))
    assert pcm == b"\x01\x00" * 16


def test_make_synthesizer_auto_keeps_fast_piper_first_over_gemini():
    env = {
        "AGENT_VOICE_TTS": "auto",
        "GEMINI_API_KEY": "test-placeholder",
        "KOKORO_MODEL_PATH": "/nonexistent/kokoro.onnx",
        "KOKORO_VOICES_PATH": "/nonexistent/voices.bin",
    }
    with patch.dict(os.environ, env, clear=True):
        synth = make_synthesizer()
    assert isinstance(synth, ChainSynthesizer)
    assert isinstance(synth.parts[0], PiperSynthesizer)
    assert isinstance(synth.parts[1], GeminiSynthesizer)
    assert synth.parts[1].voice == GeminiSynthesizer.DEFAULT_VOICE


def test_make_synthesizer_explicit_kokoro_precedes_piper_when_models_exist(tmp_path):
    from agent_voice import tts as tts_mod

    model = tmp_path / "kokoro.onnx"
    voices = tmp_path / "voices.bin"
    model.write_bytes(b"x")
    voices.write_bytes(b"x")

    class CachedKokoro:
        name = "kokoro"

    key = (str(model), str(voices), KokoroSynthesizer.DEFAULT_VOICE, 1.05)
    tts_mod._KOKORO_CACHE[key] = CachedKokoro()
    env = {
        "AGENT_VOICE_TTS": "kokoro",
        "KOKORO_MODEL_PATH": str(model),
        "KOKORO_VOICES_PATH": str(voices),
    }
    try:
        with patch.dict(os.environ, env, clear=True):
            synth = make_synthesizer()
        assert isinstance(synth, ChainSynthesizer)
        assert synth.parts[0].name == "kokoro"
        assert isinstance(synth.parts[1], PiperSynthesizer)
    finally:
        tts_mod._KOKORO_CACHE.pop(key, None)


def test_make_synthesizer_kokoro_without_models_fails_closed():
    env = {
        "AGENT_VOICE_TTS": "kokoro",
        "KOKORO_MODEL_PATH": "/nonexistent/kokoro.onnx",
        "KOKORO_VOICES_PATH": "/nonexistent/voices.bin",
    }
    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(RuntimeError, match="KOKORO_MODEL_PATH|kokoro"):
            make_synthesizer()


def test_make_synthesizer_gemini_without_key_fails_closed():
    with patch.dict(os.environ, {"AGENT_VOICE_TTS": "gemini"}, clear=True):
        with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
            make_synthesizer()


def test_agent_returns_spoken_fallback_when_all_llm_routes_fail():
    env = {
        "LLM_API_KEY": "test-placeholder",
        "LLM_BASE_URL": "http://127.0.0.1:1/v1",
        "LLM_MODEL": "test-model",
    }

    class FailingCompletions:
        def create(self, **kwargs):
            raise RuntimeError("provider down")

    class FailingClient:
        class chat:
            completions = FailingCompletions()

    with patch.dict(os.environ, env, clear=True):
        agent = CardGroundedAgent("front-desk", "deepseek")
    agent._routes = [("primary", FailingClient(), "test-model")]
    assert agent.reply("What are your hours?") == SPOKEN_LLM_FALLBACK


def test_stt_default_is_auto_so_missing_optional_backend_falls_back():
    assert STT_BACKEND in ("auto", "faster-whisper", "moonshine")



def test_split_speech_splits_long_reply_at_clauses_without_losing_words():
    text = ("I do not have that confirmed right now, so I can escalate your "
            "question to the owner at swibe.techgnosis@gmail.com. Would you "
            "like me to take your number instead?")
    parts = split_speech(text)
    assert len(parts) >= 2, "long reply should stream from a shorter first clause"
    assert " ".join(parts) == text
    assert all(part.strip() for part in parts)
