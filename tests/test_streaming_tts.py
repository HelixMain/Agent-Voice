from __future__ import annotations

import asyncio
import os
from unittest.mock import patch

import pytest

from agent_voice.tts import (
    CartesiaSynthesizer,
    ChainSynthesizer,
    DEFAULT_CARTESIA_VOICE_ID,
    make_synthesizer,
    split_sentences,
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


def test_make_synthesizer_prefers_cartesia_when_key_set():
    with patch.dict(os.environ, {"AGENT_VOICE_TTS": "auto", "CARTESIA_API_KEY": "test-placeholder"}):
        synth = make_synthesizer()
    assert isinstance(synth, ChainSynthesizer)
    assert isinstance(synth.parts[0], CartesiaSynthesizer)
    assert synth.parts[0].voice_id == DEFAULT_CARTESIA_VOICE_ID


def test_make_synthesizer_cartesia_without_key_fails_closed():
    env = dict(os.environ)
    env.pop("CARTESIA_API_KEY", None)
    env["AGENT_VOICE_TTS"] = "cartesia"
    with patch.dict(os.environ, env, clear=True):
        with pytest.raises(RuntimeError, match="CARTESIA_API_KEY"):
            make_synthesizer()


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
