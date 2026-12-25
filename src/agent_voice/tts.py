"""Local sovereign TTS for the voice agent.

The QR/WebRTC caller lane uses local Piper first (and Gemini Live as its
primary conversational path in pipeline.py); Cartesia is reserved for the
SIP/managed lane selected by AGENT_VOICE_LANE=managed. Even when
CARTESIA_API_KEY is present in the process environment, the QR lane never
selects Cartesia, so Colby cannot become the final QR caller voice by accident.
Piper remains the fallback so a network/quota failure never leaves a caller in
silence.
"""
from __future__ import annotations

import asyncio
import base64
import fractions
import io
import json
import logging
import os
import re
import stat
import time
import urllib.request
from pathlib import Path

from .executors import VOICE_EXECUTOR
from .pronunciation import normalize

log = logging.getLogger(__name__)

_SENT_BOUNDARY = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")
DEFAULT_CARTESIA_VOICE_ID = "18f8d87b-0da9-4efa-b504-4580e303f7db"  # Colby — Lively Guy (owner-verified natural voice)
DEFAULT_CARTESIA_MODEL = "sonic-2"
CARTESIA_LANE = "managed"
QR_LANE = "qr"
CARTESIA_KEY_FILE_ENV = "AGENT_VOICE_CARTESIA_KEY_FILE"
_QRTESIA_WARNED = False


def resolve_cartesia_api_key(allowed: bool = False) -> str:
    """Resolve the Cartesia key server-side only for the managed/SIP lane.

    Precedence:
      1. ``AGENT_VOICE_CARTESIA_KEY_FILE`` — points at the NostLink Vault
         secret file (for example ``.../.vault/CARTESIA``), read in-process
         only when the resolved lane is managed/SIP; the file must be a
         regular file with no group/other permissions;
      2. ``CARTESIA_API_KEY`` env fallback (tests / managed-lane process env).

    The QR/WebRTC lane never reads the Vault file or selects Cartesia, even
    when the file or env key exists. Keys are never logged or returned in
    health output.
    """
    if allowed:
        key_file = os.environ.get(CARTESIA_KEY_FILE_ENV, "").strip()
        if key_file:
            try:
                st = os.stat(key_file)
                if not stat.S_ISREG(st.st_mode) or (st.st_mode & 0o077):
                    log.warning("cartesia key file refused: must be a regular "
                                "file with no group/other permissions")
                else:
                    with open(key_file, "r", encoding="utf-8") as fh:
                        val = fh.read().strip()
                    if val:
                        return val
            except OSError:
                log.warning("cartesia key file configured but unreadable")
        return os.environ.get("CARTESIA_API_KEY", "").strip()
    # QR lane: never read a Vault key file. Only observe the legacy env key to
    # explain once why the managed-lane voice is excluded.
    return os.environ.get("CARTESIA_API_KEY", "").strip()


def voice_lane(lane: str | None = None) -> str:
    """Resolve the voice lane; unknown values fall back to the stricter QR lane."""
    raw = (lane if lane is not None
           else os.environ.get("AGENT_VOICE_LANE", QR_LANE)).strip().lower()
    if raw in ("managed", "sip", "sip_managed", "sip-managed", "layer3"):
        return CARTESIA_LANE
    if raw in ("", "qr", "webrtc", "web", "caller"):
        return QR_LANE
    log.warning("unknown AGENT_VOICE_LANE=%r; treating as QR lane (Cartesia disabled)", raw)
    return QR_LANE


def split_sentences(text: str) -> list[str]:
    """Split a reply into speakable sentences so TTS can start on sentence 1."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    parts = [p.strip() for p in _SENT_BOUNDARY.split(cleaned) if p.strip()]
    return parts or [cleaned]


_CLAUSE_BOUNDARY = re.compile(r"(?<=[:;,])\s+")


def split_speech(text: str, max_len: int = 72) -> list[str]:
    """Sentences, with long first sentences split at clause punctuation.

    Keeps every word (and punctuation) and lets Piper start on a short clause
    instead of waiting for an 8-second sentence to synthesize as one block.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    out: list[str] = []
    for sent in split_sentences(cleaned):
        if len(sent) <= max_len:
            out.append(sent)
            continue
        clauses = [c.strip() for c in _CLAUSE_BOUNDARY.split(sent) if c.strip()]
        buf = ""
        for clause in clauses:
            if not buf:
                buf = clause
            elif len(buf) + 1 + len(clause) <= max_len:
                buf += " " + clause
            else:
                out.append(buf)
                buf = clause
        if buf:
            out.append(buf)
    return out or [cleaned]

try:
    import av
    HAS_AV = True
except ImportError:  # pragma: no cover
    HAS_AV = False

OUT_RATE = 48000
DEFAULT_PIPER_VOICE = "/opt/helixmain/models/piper/en_US-hfc_female-medium.onnx"
# Repo-bundled fallback voice (voices/ at the repo root), used when the
# live-host /opt copy is absent so a fresh checkout can still speak.
_BUNDLED_PIPER_VOICE = Path(__file__).resolve().parents[2] / "voices" / "en_US-lessac-medium.onnx"


def _resolve_piper_voice() -> str:
    env = os.environ.get("AGENT_VOICE_PIPER_VOICE", "").strip()
    if env:
        return env
    if os.path.exists(DEFAULT_PIPER_VOICE):
        return DEFAULT_PIPER_VOICE
    return str(_BUNDLED_PIPER_VOICE)

# PiperVoice.load() reads a 63 MB ONNX graph. Do it once per process, not once
# per call — _answer_offer builds a fresh VoicePipeline for every call.
_PIPER_CACHE: dict = {}


def resample_s16(pcm: bytes, in_rate: int, out_rate: int = OUT_RATE) -> bytes:
    """Resample mono s16 PCM. Every plane is sliced: PyAV resampler output is
    aligned/padded and concatenating it raw injects junk into the audio."""
    if not pcm or in_rate == out_rate:
        return pcm
    frame = av.AudioFrame(format="s16", layout="mono", samples=len(pcm) // 2)
    frame.sample_rate = in_rate
    frame.pts = 0
    frame.time_base = fractions.Fraction(1, in_rate)
    frame.planes[0].update(pcm)
    res = av.AudioResampler(format="s16", layout="mono", rate=out_rate)
    out = bytearray()
    for f in res.resample(frame):
        out += bytes(f.planes[0])[: f.samples * 2]
    for f in res.resample(None):  # flush the resampler tail
        out += bytes(f.planes[0])[: f.samples * 2]
    return bytes(out)


class PiperSynthesizer:
    """Piper (ONNX) TTS -> 48 kHz mono s16 PCM, matching the outbound track."""

    name = "piper"

    def __init__(self, model_path: str):
        from piper.voice import PiperVoice

        t0 = time.time()
        self._voice = PiperVoice.load(model_path)
        self.rate = int(self._voice.config.sample_rate)
        self.model_path = model_path
        log.info("piper voice loaded: %s (%d Hz, %.1fs)",
                 os.path.basename(model_path), self.rate, time.time() - t0)

    def _synth_blocking(self, text: str) -> bytes:
        pcm = bytearray()
        # Heteronyms / phone numbers / currency -> a form espeak reads right.
        text = normalize(text)
        for chunk in self._voice.synthesize(text):
            # 1.8.x yields AudioChunk; older builds yield raw bytes.
            b = getattr(chunk, "audio_int16_bytes", None)
            pcm += b if b is not None else bytes(chunk)
        return resample_s16(bytes(pcm), self.rate, OUT_RATE)

    async def synth(self, text: str) -> bytes:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(VOICE_EXECUTOR, self._synth_blocking, text)


class EdgeSynthesizer:
    """Microsoft edge-tts. Kept as a fallback; 403s from blocked IPs."""

    name = "edge"

    def __init__(self, voice: str = "en-US-AriaNeural"):
        self.voice = voice

    def _synth_blocking(self, text: str) -> bytes:
        import edge_tts

        buf = io.BytesIO()
        comm = edge_tts.Communicate(text, self.voice)

        async def _collect():
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    buf.write(chunk["data"])

        # edge_tts is async-only; this runs on an executor thread with no loop.
        asyncio.run(_collect())
        buf.seek(0)
        container = av.open(buf, format="mp3")
        res = av.AudioResampler(format="s16", layout="mono", rate=OUT_RATE)
        out = bytearray()
        for f in container.decode(audio=0):
            for g in res.resample(f):
                out += bytes(g.planes[0])[: g.samples * 2]
        for g in res.resample(None):
            out += bytes(g.planes[0])[: g.samples * 2]
        return bytes(out)

    async def synth(self, text: str) -> bytes:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(VOICE_EXECUTOR, self._synth_blocking, text)


class CartesiaSynthesizer:
    """Cartesia neural TTS -> 48 kHz mono s16 PCM (used only when CARTESIA_API_KEY is set)."""

    name = "cartesia"

    def __init__(self, api_key: str, voice_id: str = DEFAULT_CARTESIA_VOICE_ID,
                 model_id: str = DEFAULT_CARTESIA_MODEL):
        self.api_key = api_key
        self.voice_id = voice_id
        self.model_id = model_id

    def _synth_blocking(self, text: str) -> bytes:
        payload = json.dumps({
            "model_id": self.model_id,
            "transcript": text,
            "voice": {"mode": "id", "id": self.voice_id},
            "output_format": {
                "container": "raw",
                "encoding": "pcm_s16le",
                "sample_rate": OUT_RATE,
            },
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.cartesia.ai/tts/bytes",
            data=payload,
            headers={
                "X-API-Key": self.api_key,
                "Cartesia-Version": "2024-06-10",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.read()

    async def synth(self, text: str) -> bytes:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(VOICE_EXECUTOR, self._synth_blocking, text)


class GeminiSynthesizer:
    """Google Gemini neural TTS -> 48 kHz mono s16 PCM.

    Uses the already-provisioned GEMINI_API_KEY (same key as the Gemini
    OpenAI-compatible LLM route) when available. It is a natural neural voice
    and lives behind the same registry/env switch as every other engine.
    """

    name = "gemini"
    DEFAULT_MODEL = "gemini-2.5-flash-preview-tts"
    DEFAULT_VOICE = "Kore"

    def __init__(self, api_key: str, voice: str = DEFAULT_VOICE,
                 model_id: str = DEFAULT_MODEL):
        self.api_key = api_key
        self.voice = voice or self.DEFAULT_VOICE
        self.model_id = model_id or self.DEFAULT_MODEL

    def _synth_blocking(self, text: str) -> bytes:
        payload = json.dumps({
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": self.voice}
                    }
                },
            },
        }).encode("utf-8")
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               + self.model_id + ":generateContent?key=" + self.api_key)
        req = urllib.request.Request(
            url, data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
        part = data["candidates"][0]["content"]["parts"][0]
        inline = part.get("inlineData") or part.get("inline_data") or {}
        pcm = base64.b64decode(inline.get("data") or "")
        if not pcm:
            return b""
        mime = str(inline.get("mimeType") or inline.get("mime_type") or "")
        m = re.search(r"rate=(\d+)", mime)
        rate = int(m.group(1)) if m else 24000
        return resample_s16(pcm, rate, OUT_RATE)

    async def synth(self, text: str) -> bytes:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(VOICE_EXECUTOR, self._synth_blocking, text)


class KokoroSynthesizer:
    """Kokoro-82M neural TTS (local ONNX) -> 48 kHz mono s16 PCM.

    Natural neural voice, offline and quota-free, with much lower latency
    than the preview Gemini TTS endpoint. Model files default to the
    persistent host model directory and can be overridden by env.
    """

    name = "kokoro"
    DEFAULT_MODEL = "/opt/helixmain/models/kokoro/kokoro-v1.0.onnx"
    DEFAULT_VOICES = "/opt/helixmain/models/kokoro/voices-v1.0.bin"
    DEFAULT_VOICE = "af_heart"

    def __init__(self, model_path: str, voices_path: str,
                 voice: str = DEFAULT_VOICE, speed: float = 1.05):
        from kokoro_onnx import Kokoro

        t0 = time.time()
        self.voice = voice or self.DEFAULT_VOICE
        self.speed = float(speed)
        self._kokoro = Kokoro(model_path, voices_path)
        log.info("kokoro voice loaded: %s (%s, %.1fs)",
                 self.voice, os.path.basename(model_path), time.time() - t0)

    def _synth_blocking(self, text: str) -> bytes:
        import numpy as np

        text = normalize(text)
        samples, rate = self._kokoro.create(
            text, voice=self.voice, speed=self.speed, lang="en-us")
        arr = np.asarray(samples, dtype=np.float32)
        pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        return resample_s16(pcm, int(rate), OUT_RATE)

    async def synth(self, text: str) -> bytes:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(VOICE_EXECUTOR, self._synth_blocking, text)


_KOKORO_CACHE: dict = {}


def _kokoro_paths() -> tuple[str, str]:
    model = (os.environ.get("KOKORO_MODEL_PATH", "").strip()
             or KokoroSynthesizer.DEFAULT_MODEL)
    voices = (os.environ.get("KOKORO_VOICES_PATH", "").strip()
              or KokoroSynthesizer.DEFAULT_VOICES)
    return model, voices


class ChainSynthesizer:
    """Try each synthesizer in order; the first non-empty PCM wins."""

    def __init__(self, parts):
        self.parts = parts
        self.name = "+".join(p.name for p in parts)
        self.last_used = None

    async def synth(self, text: str) -> bytes:
        last = None
        for p in self.parts:
            try:
                pcm = await p.synth(text)
                if pcm:
                    self.last_used = p.name
                    return pcm
                log.warning("tts %s returned no audio", p.name)
            except Exception as e:
                last = e
                log.warning("tts %s failed: %s", p.name, e)
        if last:
            raise last
        return b""


def make_synthesizer(tts_voice: str | None = None, prefer: str | None = None,
                     lane: str | None = None):
    """Build the synthesizer chain, best available first.

    Lane separation (AGENT_VOICE_LANE, default ``qr``):
      qr       Piper/local first; Cartesia is never selected or allowed.
      managed  SIP/managed lane: Cartesia/Colby first when keyed, Piper fallback.

    AGENT_VOICE_TTS           auto (default) | cartesia | kokoro | gemini | piper | edge
    AGENT_VOICE_PIPER_VOICE   path to a .onnx voice (default below)
    AGENT_VOICE_TTS_VOICE     edge-tts voice name (fallback)
    CARTESIA_API_KEY          enables Cartesia only in the managed lane
    AGENT_VOICE_CARTESIA_KEY_FILE  managed lane only: path to mode-0600
                              NostLink Vault secret file for Cartesia
    CARTESIA_VOICE_ID         Cartesia voice UUID (default: Colby)
    CARTESIA_MODEL            Cartesia model id (default: sonic-2)
    KOKORO_MODEL_PATH         path to kokoro-v1.0.onnx (default below)
    KOKORO_VOICES_PATH        path to voices-v1.0.bin (default below)
    KOKORO_VOICE              Kokoro voice name (default: af_heart)
    GEMINI_API_KEY            enables Gemini neural TTS (also accepts GEMINI_AI_STUDIO)
    GEMINI_TTS_VOICE          Gemini prebuilt voice name (default: Kore)
    GEMINI_TTS_MODEL          Gemini TTS model id (default: 2.5 flash preview TTS)
    """
    prefer = (prefer if prefer is not None
              else os.environ.get("AGENT_VOICE_TTS", "auto")).lower()
    resolved_lane = voice_lane(lane)
    model = _resolve_piper_voice()
    edge_voice = (tts_voice
                  or os.environ.get("AGENT_VOICE_TTS_VOICE", "en-US-AriaNeural"))

    parts = []
    cartesia_allowed = resolved_lane == CARTESIA_LANE
    cartesia_key = resolve_cartesia_api_key(allowed=cartesia_allowed)
    global _QRTESIA_WARNED
    if cartesia_key and not cartesia_allowed and not _QRTESIA_WARNED:
        log.info("Cartesia key present but excluded from QR/WebRTC lane; "
                 "Piper remains the QR fallback")
        _QRTESIA_WARNED = True
    if prefer == "cartesia" and not cartesia_allowed:
        raise RuntimeError(
            "Cartesia is reserved for the SIP/managed lane; "
            "QR/WebRTC callers never use Cartesia")
    if prefer in ("auto", "cartesia") and cartesia_key and cartesia_allowed:
        parts.append(CartesiaSynthesizer(
            api_key=cartesia_key,
            voice_id=os.environ.get("CARTESIA_VOICE_ID", DEFAULT_CARTESIA_VOICE_ID).strip()
            or DEFAULT_CARTESIA_VOICE_ID,
            model_id=os.environ.get("CARTESIA_MODEL", DEFAULT_CARTESIA_MODEL).strip()
            or DEFAULT_CARTESIA_MODEL,
        ))
    elif prefer == "cartesia" and cartesia_allowed:
        raise RuntimeError("AGENT_VOICE_TTS=cartesia but CARTESIA_API_KEY is unset "
                           "(and no readable AGENT_VOICE_CARTESIA_KEY_FILE)")

    # Explicitly selected neural engines run first; auto keeps the fast local
    # Piper voice first so first-audio latency stays sub-second.
    if prefer == "kokoro":
        kokoro_model, kokoro_voices = _kokoro_paths()
        if not (os.path.exists(kokoro_model) and os.path.exists(kokoro_voices)):
            raise RuntimeError(
                f"AGENT_VOICE_TTS=kokoro but model files are missing at "
                f"{kokoro_model} / {kokoro_voices}")
        try:
            k_voice = (os.environ.get("KOKORO_VOICE", "").strip()
                       or KokoroSynthesizer.DEFAULT_VOICE)
            k_speed = float(os.environ.get("KOKORO_SPEED", "1.05"))
            k_key = (kokoro_model, kokoro_voices, k_voice, k_speed)
            synth = _KOKORO_CACHE.get(k_key)
            if synth is None:
                synth = KokoroSynthesizer(kokoro_model, kokoro_voices,
                                          voice=k_voice, speed=k_speed)
                _KOKORO_CACHE[k_key] = synth
            parts.append(synth)
        except Exception as e:
            raise RuntimeError(f"AGENT_VOICE_TTS=kokoro failed to load: {e}") from e

    try:
        from .gemini_live import resolve_gemini_api_key
        gemini_key = resolve_gemini_api_key()
    except Exception:
        gemini_key = (os.environ.get("GEMINI_AI_STUDIO", "").strip()
                      or os.environ.get("GEMINI_AI_STUDIO2", "").strip()
                      or os.environ.get("GEMINI_API_KEY", "").strip())
    if prefer == "gemini" and not gemini_key:
        raise RuntimeError("AGENT_VOICE_TTS=gemini but GEMINI_API_KEY is unset")
    if prefer == "gemini" and gemini_key:
        parts.append(GeminiSynthesizer(
            api_key=gemini_key,
            voice=os.environ.get("GEMINI_TTS_VOICE", GeminiSynthesizer.DEFAULT_VOICE).strip()
            or GeminiSynthesizer.DEFAULT_VOICE,
            model_id=os.environ.get("GEMINI_TTS_MODEL", GeminiSynthesizer.DEFAULT_MODEL).strip()
            or GeminiSynthesizer.DEFAULT_MODEL,
        ))

    if prefer in ("auto", "piper", "cartesia", "gemini", "kokoro"):
        if os.path.exists(model):
            try:
                synth = _PIPER_CACHE.get(model)
                if synth is None:
                    synth = PiperSynthesizer(model)
                    _PIPER_CACHE[model] = synth
                parts.append(synth)
            except Exception as e:
                log.warning("piper unavailable (%s); falling back to edge-tts", e)
        elif prefer == "piper":
            raise RuntimeError(f"AGENT_VOICE_TTS=piper but no model at {model}")
        else:
            log.info("no piper model at %s; using fallback TTS", model)

    # Network neural fallback only when local Piper cannot synthesize. The
    # managed lane keeps Cartesia -> Piper and does not add the QR Gemini path.
    if prefer == "auto" and gemini_key and resolved_lane == QR_LANE:
        parts.append(GeminiSynthesizer(
            api_key=gemini_key,
            voice=os.environ.get("GEMINI_TTS_VOICE", GeminiSynthesizer.DEFAULT_VOICE).strip()
            or GeminiSynthesizer.DEFAULT_VOICE,
            model_id=os.environ.get("GEMINI_TTS_MODEL", GeminiSynthesizer.DEFAULT_MODEL).strip()
            or GeminiSynthesizer.DEFAULT_MODEL,
        ))

    if prefer in ("auto", "edge") and resolved_lane == QR_LANE:
        try:
            import edge_tts  # noqa: F401
            parts.append(EdgeSynthesizer(edge_voice))
        except ImportError:
            pass

    if not parts:
        raise RuntimeError("no TTS available (no piper model and no edge-tts)")
    if len(parts) == 1:
        return parts[0]
    return ChainSynthesizer(parts)
