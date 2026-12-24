"""Shared local worker pool for real-time voice work.

STT, LLM and TTS all block on CPU or network. Running them on asyncio's
default executor lets unrelated HTTP/OpenBot work starve the call path, which
showed up as 8 s STT/TTS spikes on the shared Contabo host. A small dedicated
pool keeps the voice stages isolated.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

VOICE_EXECUTOR = ThreadPoolExecutor(max_workers=6, thread_name_prefix="agent-voice")
