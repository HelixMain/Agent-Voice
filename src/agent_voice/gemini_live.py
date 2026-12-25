"""Server-side Google Gemini Live session for the QR/WebRTC caller lane.

The QR/WebRTC agent uses Gemini Live's native-audio WebSocket as its primary
voice path. The AI Studio key is read from the protected process environment
only, is never sent to the browser, and is redacted from any error text before
logging. When the session cannot start or drops, ``VoicePipeline`` keeps the
call alive through the existing STT -> CARD-grounded LLM -> Piper path.

Protocol notes (verified live on 2026-12-25 against Gemini Live v1beta):
  * setup -> ``setupComplete``;
  * caller audio: continuous 16 kHz s16le mono PCM via
    ``realtimeInput.audio`` (100 ms frames). The legacy ``mediaChunks`` field
    is rejected/deprecated by current models; automatic activity detection is
    used (explicit activity markers are incompatible with the default config);
  * model audio: 24 kHz s16le mono PCM in ``serverContent.modelTurn.parts``,
    resampled to the 48 kHz outbound WebRTC track;
  * transcripts: ``inputTranscription`` / ``outputTranscription`` accumulated
    until ``turnComplete``;
  * barge-in: ``serverContent.interrupted`` clears queued outbound audio.
"""
from __future__ import annotations

import array
import asyncio
import base64
import fractions
import json
import logging
import math
import os
import re
import stat
import sys
import time
import urllib.parse

log = logging.getLogger(__name__)

QR_BACKEND_ENV = "AGENT_VOICE_QR_BACKEND"
GEMINI_LIVE_MODEL_ENV = "AGENT_VOICE_GEMINI_LIVE_MODEL"
GEMINI_LIVE_VOICE_ENV = "AGENT_VOICE_GEMINI_LIVE_VOICE"
GEMINI_LIVE_WS_URL_ENV = "AGENT_VOICE_GEMINI_LIVE_WS_URL"
GEMINI_KEY_FILE_ENV = "AGENT_VOICE_GEMINI_KEY_FILE"

DEFAULT_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
DEFAULT_MODEL = "gemini-3.8-live"
DEFAULT_VOICE = "Kore"

IN_RATE = 16000
OUT_RATE = 48000
AUDIO_CHUNK_BYTES = IN_RATE * 2 // 10  # 100 ms
ACTIVITY_START_MS = 100.0
ACTIVITY_END_MS = 500.0
GATE_FLOOR = 240.0
GATE_CEILING = 1500.0

try:
    import av
    HAS_AV = True
except ImportError:  # pragma: no cover - runtime requires av for WebRTC
    av = None
    HAS_AV = False


class GeminiLiveError(RuntimeError):
    """Sanitised Gemini Live failure (never carries the API key)."""


def resolve_gemini_api_key() -> str:
    """Resolve the Gemini key server-side without copying it into this repo.

    Precedence:
      1. ``AGENT_VOICE_GEMINI_KEY_FILE`` — points at a NostLink Vault secret file
         (value read in-process, mode 0600, never logged);
      2. env names from NostLink Vault: ``GEMINI_AI_STUDIO`` then
         ``GEMINI_AI_STUDIO2``;
      3. legacy ``GEMINI_API_KEY`` env fallback.

    The key never leaves the server process and is never included in health
    output, logs, exceptions, or client traffic.
    """
    key_file = os.environ.get(GEMINI_KEY_FILE_ENV, "").strip()
    if key_file:
        try:
            st = os.stat(key_file)
            if not stat.S_ISREG(st.st_mode) or (st.st_mode & 0o077):
                log.warning("gemini key file refused: must be a regular file "
                            "with no group/other permissions (%s)", key_file)
            else:
                with open(key_file, "r", encoding="utf-8") as fh:
                    val = fh.read().strip()
                if val:
                    return val
        except OSError:
            log.warning("gemini key file configured but unreadable: %s", key_file)
    for name in ("GEMINI_AI_STUDIO", "GEMINI_AI_STUDIO2", "GEMINI_API_KEY"):
        val = os.environ.get(name, "").strip()
        if val:
            return val
    return ""


def _api_key() -> str:
    return resolve_gemini_api_key()


def _sanitize(text: str, key: str = "") -> str:
    """Strip key material and URL credentials from error text."""
    out = str(text or "")
    if key:
        out = out.replace(key, "[redacted]")
        out = out.replace(urllib.parse.quote(key, safe=""), "[redacted]")
    out = re.sub(r"(?i)(key=)[^&\s\"']+", r"\1[redacted]", out)
    return out[:600]


def qr_backend_requested() -> str:
    raw = os.environ.get(QR_BACKEND_ENV, "legacy").strip().lower()
    if raw in ("gemini", "gemini_live", "gemini-live", "live"):
        return "gemini_live"
    return "legacy" if raw in ("", "legacy", "stt_tts", "piper") else raw


def live_status() -> dict:
    """Safe health summary; includes no key value."""
    backend = qr_backend_requested()
    model = os.environ.get(GEMINI_LIVE_MODEL_ENV, "").strip() or DEFAULT_MODEL
    return {
        "qr_backend": "gemini_live" if backend == "gemini_live" else "legacy",
        "model": model if backend == "gemini_live" else None,
        "configured": bool(_api_key()),
    }


def build_live_system_prompt(base_prompt: str, opening: str | None = None,
                            action_hint: str | None = None) -> str:
    """Keep the CARD prompt intact and add concise live-call instructions."""
    lines = [base_prompt.strip(), "", "Live call mode instructions:"]
    lines.append(
        "- The caller is on a live WebRTC audio call. Reply with short spoken "
        "audio only, one or two sentences. Never read markdown, lists, or URLs.")
    lines.append(
        "- Follow the PRICE RULE and the CARD grounding rules above exactly. "
        "If the card does not confirm something, say so and offer the card's "
        "handoff; never invent facts or prices.")
    if action_hint:
        lines.append(action_hint)
    if opening:
        lines.append(
            f'- When the system sends "[CALL CONNECTED]", say this opening line '
            f'exactly, then wait for the caller: "{opening}"')
    return "\n".join(lines)


class GeminiLiveConfig:
    """Runtime configuration; key is excluded from repr/dataclass output."""

    def __init__(self, *, api_key: str, model: str, voice: str,
                 system_prompt: str, opening_line: str | None = None,
                 ws_url: str | None = None,
                 available_targets: dict | None = None,
                 tool_declarations: list | None = None):
        self._api_key = api_key
        self.model = model
        self.voice = voice
        self.system_prompt = system_prompt
        self.opening_line = opening_line
        self.ws_url = ws_url
        self.available_targets = dict(available_targets or {})
        self.tool_declarations = list(tool_declarations or [])

    def __repr__(self) -> str:  # never leak key through debug formatting
        return (f"GeminiLiveConfig(model={self.model!r}, voice={self.voice!r}, "
                "api_key=[redacted])")


def live_config_from_env(base_prompt: str, opening_line: str | None = None,
                         ws_url: str | None = None,
                         card: dict | None = None) -> GeminiLiveConfig | None:
    """Build Gemini Live config when the QR lane explicitly selects it.

    Missing key is reported by the caller (which then keeps Piper fallback);
    an unknown ``AGENT_VOICE_QR_BACKEND`` value is logged and treated as
    legacy so a typo cannot silently remove all voice output.
    """
    backend = qr_backend_requested()
    if backend != "gemini_live":
        if backend != "legacy":
            log.warning("unknown %s=%r; using legacy Piper fallback",
                        QR_BACKEND_ENV, backend)
        return None
    key = _api_key()
    if not key:
        log.warning("gemini live requested but GEMINI_API_KEY is unset; "
                    "using Piper fallback")
        return None
    model = os.environ.get(GEMINI_LIVE_MODEL_ENV, "").strip() or DEFAULT_MODEL
    voice = os.environ.get(GEMINI_LIVE_VOICE_ENV, "").strip() or DEFAULT_VOICE
    resolved_url = ws_url or os.environ.get(GEMINI_LIVE_WS_URL_ENV, "").strip() or DEFAULT_WS_URL
    from .caller_actions import (action_system_hint, resolve_available_targets,
                                 tool_declarations)
    available = resolve_available_targets(card)
    return GeminiLiveConfig(
        api_key=key,
        model=model,
        voice=voice,
        system_prompt=build_live_system_prompt(
            base_prompt, opening_line, action_system_hint(available)),
        opening_line=opening_line,
        ws_url=resolved_url,
        available_targets=available,
        tool_declarations=tool_declarations(available),
    )


def _rms16(pcm: bytes) -> float:
    n = len(pcm) // 2
    if n <= 0:
        return 0.0
    try:
        import numpy as np
        arr = np.frombuffer(pcm[: n * 2], dtype="<i2").astype("f4")
        return float(math.sqrt(float((arr * arr).mean())))
    except Exception:
        vals = array.array("h")
        vals.frombytes(pcm[: n * 2])
        if sys.byteorder != "little":
            vals.byteswap()
        return math.sqrt(sum(v * v for v in vals) / n)


def _append_fragment(buf: str, fragment: str) -> str:
    """Accumulate streaming transcription fragments without duplication."""
    if not fragment:
        return buf
    if not buf:
        return fragment
    # Some server revisions send cumulative text; others send deltas.
    if fragment == buf or buf.endswith(fragment):
        return buf
    if fragment.startswith(buf):
        return fragment
    if buf.startswith(fragment):
        return buf
    return buf + fragment


class GeminiLiveSession:
    """One WebSocket session for one QR call (owned by ``VoicePipeline``)."""

    def __init__(
        self,
        config: GeminiLiveConfig,
        *,
        on_audio,
        on_turn_complete=None,
        on_interrupted=None,
        on_error=None,
        on_tool_call=None,
        connect_factory=None,
    ):
        self.config = config
        self._on_audio = on_audio
        self._on_turn_complete = on_turn_complete
        self._on_interrupted = on_interrupted
        self._on_error = on_error
        self._on_tool_call = on_tool_call
        self._connect_factory = connect_factory

        self._ws = None
        self._recv_task: asyncio.Task | None = None
        self._send_task: asyncio.Task | None = None
        self._send_q: asyncio.Queue = asyncio.Queue()
        self._active = False
        self._closing = False
        self._failed = False
        self._error = ""
        self._setup_ms: float | None = None

        self._pending_audio = bytearray()
        self._speech_run_ms = 0.0
        self._silence_ms = 0.0
        self._noise_floor = 0.0
        self._activity_end_t: float | None = None
        self._media_sent = False

        self._out_resampler = None
        self._out_rate = 24000
        self._out_pts = 0

        self._turn_t0: float | None = None
        self._turn_first_audio_t: float | None = None
        self._turn_interrupted = False
        self._turn_audio_bytes = 0
        self._greeting_pending = False
        self._input_buf = ""
        self._output_buf = ""
        self._greeting_turn = False

    @property
    def active(self) -> bool:
        return bool(self._active and not self._closing and not self._failed)

    @property
    def setup_ms(self) -> float | None:
        return self._setup_ms

    @property
    def error(self) -> str:
        return self._error

    def _build_url(self) -> str:
        base = self.config.ws_url or DEFAULT_WS_URL
        sep = "&" if "?" in base else "?"
        return base + sep + "key=" + urllib.parse.quote(self.config._api_key, safe="")

    async def start(self) -> None:
        """Connect, send setup, and wait for setupComplete (bounded)."""
        if self.active:
            return
        key = self.config._api_key
        t0 = time.perf_counter()
        connect = self._connect_factory
        try:
            if connect is not None:
                ws = await connect(self._build_url())
            else:
                import websockets
                ws = await websockets.connect(
                    self._build_url(), open_timeout=12,
                    close_timeout=3, max_size=30 * 1024 * 1024)
        except Exception as exc:
            raise GeminiLiveError(_sanitize(f"connect failed: {exc}", key)) from None
        self._ws = ws
        setup = {
            "setup": {
                "model": f"models/{self.config.model}",
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {
                        "voiceConfig": {
                            "prebuiltVoiceConfig": {
                                "voiceName": self.config.voice,
                            }
                        }
                    },
                },
                "systemInstruction": {
                    "parts": [{"text": self.config.system_prompt}]
                },
                "outputAudioTranscription": {},
                "inputAudioTranscription": {},
            }
        }
        if self.config.tool_declarations:
            setup["setup"]["tools"] = [
                {"functionDeclarations": self.config.tool_declarations}
            ]
        try:
            await ws.send(json.dumps(setup))
            raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
            msg = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8", "replace"))
            if "setupComplete" not in msg:
                detail = msg.get("error") if isinstance(msg, dict) else None
                raise GeminiLiveError(_sanitize(f"setup refused: {detail or msg}", key))
        except Exception as exc:
            try:
                await ws.close()
            except Exception:
                pass
            if isinstance(exc, GeminiLiveError):
                raise
            raise GeminiLiveError(_sanitize(f"setup failed: {exc}", key)) from None

        self._setup_ms = round((time.perf_counter() - t0) * 1000, 1)
        self._active = True
        self._closing = False
        self._failed = False
        self._recv_task = asyncio.create_task(self._recv_loop())
        self._send_task = asyncio.create_task(self._send_loop())
        log.info("gemini live connected: model=%s voice=%s setup_ms=%.0f",
                 self.config.model, self.config.voice, self._setup_ms)

    def send_greeting(self, opening_line: str | None = None) -> bool:
        """Ask the live model to speak the CARD-derived opening line."""
        if not self.active:
            return False
        line = (opening_line or self.config.opening_line or "").strip()
        prompt = (
            '[CALL CONNECTED] The WebRTC call is live. Greet the caller now '
            'using the opening line from your instructions, then wait.'
        )
        if line:
            prompt = (
                f'[CALL CONNECTED] The WebRTC call is live. Say exactly: "{line}" '
                "Then stop and wait for the caller."
            )
        self._greeting_pending = True
        self._turn_t0 = time.perf_counter()
        self._turn_first_audio_t = None
        self._turn_interrupted = False
        self._turn_audio_bytes = 0
        self._turn_activity_end = None
        self._input_buf = ""
        self._output_buf = ""
        return self._enqueue({
            "clientContent": {
                "turns": [{"role": "user", "parts": [{"text": prompt}]}],
                "turnComplete": True,
            }
        })

    def _enqueue(self, msg: dict) -> bool:
        if not self.active:
            return False
        # Bound the queue if the network stalls: audio is realtime, so drop
        # the oldest queued item rather than buffering a minute of dead air.
        if self._send_q.qsize() >= 240:
            try:
                self._send_q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self._send_q.put_nowait(msg)
        return True

    async def _send_loop(self) -> None:
        key = self.config._api_key
        try:
            while not self._closing:
                msg = await self._send_q.get()
                if msg is None:
                    break
                if not self.active:
                    break
                await self._ws.send(json.dumps(msg, separators=(",", ":")))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closing:
                self._fail(f"send failed: {_sanitize(exc, key)}")

    def feed_audio(self, pcm16k: bytes) -> None:
        """Stream inbound 16 kHz PCM to Gemini Live continuously.

        Called from the endpoint for every resampled caller frame. The current
        Gemini Live API expects ``realtimeInput.audio`` blobs and uses its own
        automatic activity detection, so no client activity markers are sent.
        Local energy detection is retained only for timing telemetry (speech
        onset -> first model audio, syllable end -> first model audio).
        """
        if not self.active or not pcm16k:
            return
        pcm = pcm16k[: len(pcm16k) & ~1]
        if not pcm:
            return
        self._pending_audio += pcm

        secs = len(pcm) / 2.0 / IN_RATE
        ms = secs * 1000.0
        level = _rms16(pcm)
        gate = max(GATE_FLOOR, min(GATE_CEILING, self._noise_floor * 2.0))
        if level < gate:
            self._noise_floor = (level if self._noise_floor <= 0.0
                                 else self._noise_floor * 0.8 + level * 0.2)
            gate = max(GATE_FLOOR, min(GATE_CEILING, self._noise_floor * 2.0))

        if level >= gate:
            self._speech_run_ms += ms
            self._silence_ms = 0.0
            if self._speech_run_ms >= ACTIVITY_START_MS:
                # Start a new timing window only after the previous turn was
                # closed by turnComplete (which resets _turn_t0 to None).
                if self._turn_t0 is None:
                    self._turn_t0 = time.perf_counter()
                    self._turn_first_audio_t = None
                    self._turn_interrupted = False
                    self._turn_audio_bytes = 0
                    self._turn_activity_end = None
                    self._media_sent = False
        else:
            self._speech_run_ms = 0.0
            if self._turn_t0 is not None:
                self._silence_ms += ms
                if (self._silence_ms >= ACTIVITY_END_MS
                        and getattr(self, "_turn_activity_end", None) is None):
                    self._turn_activity_end = time.perf_counter()

        # Continuously flush 100 ms audio chunks. Silence frames are included
        # so server-side automatic VAD detects end-of-speech reliably.
        while len(self._pending_audio) >= AUDIO_CHUNK_BYTES:
            chunk = bytes(self._pending_audio[:AUDIO_CHUNK_BYTES])
            del self._pending_audio[:AUDIO_CHUNK_BYTES]
            self._send_audio_chunk(chunk)

    def _send_audio_chunk(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._media_sent = True
        self._enqueue({
            "realtimeInput": {
                "audio": {
                    "data": base64.b64encode(chunk).decode("ascii"),
                    "mimeType": "audio/pcm;rate=16000",
                }
            }
        })

    def _handle_interrupted(self) -> None:
        self._turn_interrupted = True
        log.info("gemini live barge-in: server reported interrupted")
        cb = self._on_interrupted
        if cb is not None:
            try:
                cb()
            except Exception as exc:
                log.warning("gemini interrupted callback failed: %s", exc)

    def _handle_tool_call(self, tc: dict) -> None:
        """Execute CARD-bounded navigation/end-call tools and reply to Gemini.

        Arguments are validated against the declared routes. Nothing is
        fabricated: unknown or unconfirmed targets return an error result.
        Only action category/target is logged, never caller text or keys.
        """
        calls = tc.get("functionCalls") or tc.get("function_calls") or []
        if not isinstance(calls, list) or not calls:
            return
        responses = []
        for call in calls:
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or "")
            call_id = str(call.get("id") or "")
            args = call.get("args") or call.get("arguments") or {}
            if not isinstance(args, dict):
                args = {}
            response: dict = {"ok": False}
            event: dict | None = None
            if name == "navigate_caller":
                target = str(args.get("target") or "").strip()
                route = self.config.available_targets.get(target)
                if route:
                    event = {
                        "type": "action",
                        "action": "route",
                        "target": route["target"],
                        "url": route["url"],
                        "label": route["label"],
                        "title": route["title"],
                        "message": str(args.get("reason") or "")[:240],
                    }
                    response = {"ok": True, "routed_to": target,
                                "url": route["url"]}
                else:
                    response = {
                        "ok": False,
                        "error": "target not confirmed on CARD; do not invent destinations",
                    }
            elif name == "end_call":
                event = {
                    "type": "action",
                    "action": "end_call",
                    "message": str(args.get("reason") or "call ended by agent")[:240],
                }
                route_target = str(args.get("route_to") or "").strip()
                if route_target:
                    route = self.config.available_targets.get(route_target)
                    if route:
                        event.update({
                            "target": route["target"],
                            "url": route["url"],
                            "label": route["label"],
                            "title": route["title"],
                        })
                        response = {"ok": True, "ending_call": True,
                                    "routed_to": route_target}
                    else:
                        response = {
                            "ok": True,
                            "ending_call": True,
                            "route_error": "requested route not confirmed on CARD",
                        }
                else:
                    response = {"ok": True, "ending_call": True}
            else:
                response = {"ok": False, "error": "unknown tool"}

            if event is not None and self._on_tool_call is not None:
                try:
                    self._on_tool_call(event)
                except Exception as exc:
                    log.warning("gemini tool action callback failed: %s",
                                type(exc).__name__)
            log.info("gemini live tool call: name=%s action=%s ok=%s",
                     name or "unknown",
                     (event or {}).get("action", "none"),
                     "1" if response.get("ok") else "0")
            responses.append({
                "id": call_id,
                "name": name,
                "response": response,
            })
        if responses:
            self._enqueue({"toolResponse": {"functionResponses": responses}})

    def _handle_server_content(self, sc: dict) -> None:
        if sc.get("interrupted"):
            self._handle_interrupted()

        for part in ((sc.get("modelTurn") or {}).get("parts") or []):
            if not isinstance(part, dict):
                continue
            inline = part.get("inlineData") or part.get("inline_data") or {}
            data = inline.get("data")
            if not data:
                continue
            try:
                pcm = base64.b64decode(data)
            except Exception:
                log.warning("gemini live audio chunk was not valid base64")
                continue
            if not pcm:
                continue
            mime = str(inline.get("mimeType") or inline.get("mime_type") or "")
            if "pcm" not in mime.lower():
                log.warning("gemini live audio mime unsupported: %s", mime[:80])
                continue
            match = re.search(r"rate=(\d+)", mime)
            rate = int(match.group(1)) if match else 24000
            pcm48 = self._resample_model_audio(pcm, rate)
            if not pcm48:
                continue
            if self._turn_first_audio_t is None:
                self._turn_first_audio_t = time.perf_counter()
            self._turn_audio_bytes += len(pcm48)
            try:
                self._on_audio(pcm48)
            except Exception as exc:
                log.warning("gemini audio callback failed: %s", exc)

        in_t = ((sc.get("inputTranscription") or {}).get("text")) or ""
        if in_t:
            self._input_buf = _append_fragment(self._input_buf, in_t)
        out_t = ((sc.get("outputTranscription") or {}).get("text")) or ""
        if out_t:
            self._output_buf = _append_fragment(self._output_buf, out_t)

        if sc.get("turnComplete"):
            self._finish_turn()

    def _finish_turn(self) -> None:
        now = time.perf_counter()
        user_text = " ".join(self._input_buf.split())
        # The synthetic connect cue is not caller speech.
        if user_text.startswith("[CALL CONNECTED]"):
            user_text = ""
        assistant_text = " ".join(self._output_buf.split())
        is_greeting = self._greeting_pending
        self._greeting_pending = False
        turn_started = self._turn_t0
        first_audio = None
        if self._turn_first_audio_t is not None and turn_started is not None:
            first_audio = round((self._turn_first_audio_t - turn_started) * 1000, 1)
        after_end = None
        if self._turn_first_audio_t is not None and self._turn_activity_end is not None:
            after_end = round((self._turn_first_audio_t - self._turn_activity_end) * 1000, 1)
        turn_ms = round((now - turn_started) * 1000, 1) if turn_started else None
        turn = {
            "user_text": user_text,
            "assistant_text": assistant_text,
            "is_greeting": is_greeting,
            "kind": "greeting" if is_greeting else "reply",
            "first_audio_ms": first_audio,
            "first_audio_after_activity_end_ms": after_end,
            "turn_ms": turn_ms,
            "setup_ms": self._setup_ms,
            "interrupted": self._turn_interrupted,
            "audio_bytes": self._turn_audio_bytes,
        }
        # Reset per-turn buffers; the activity marker state stays intact.
        self._input_buf = ""
        self._output_buf = ""
        self._turn_t0 = None
        self._turn_first_audio_t = None
        self._turn_interrupted = False
        self._turn_audio_bytes = 0
        self._turn_activity_end = None
        cb = self._on_turn_complete
        if cb is not None:
            try:
                cb(turn)
            except Exception as exc:
                log.warning("gemini turn callback failed: %s", exc)

    def _resample_model_audio(self, pcm: bytes, rate: int) -> bytes:
        if rate == OUT_RATE:
            return pcm
        if not HAS_AV:
            log.warning("gemini live audio dropped: PyAV unavailable for resample")
            return b""
        if self._out_resampler is None or self._out_rate != rate:
            self._out_resampler = av.AudioResampler(
                format="s16", layout="mono", rate=OUT_RATE)
            self._out_rate = rate
            self._out_pts = 0
        samples = len(pcm) // 2
        if samples <= 0:
            return b""
        frame = av.AudioFrame(format="s16", layout="mono", samples=samples)
        frame.sample_rate = rate
        frame.pts = self._out_pts
        frame.time_base = fractions.Fraction(1, rate)
        frame.planes[0].update(pcm[: samples * 2])
        self._out_pts += samples
        out = bytearray()
        for resampled in self._out_resampler.resample(frame):
            out += bytes(resampled.planes[0])[: resampled.samples * 2]
        return bytes(out)

    async def _recv_loop(self) -> None:
        key = self.config._api_key
        ws = self._ws
        try:
            while not self._closing:
                raw = await ws.recv()
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "replace")
                try:
                    msg = json.loads(raw)
                except Exception:
                    log.warning("gemini live ignored non-JSON frame")
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("error"):
                    err = msg.get("error")
                    detail = err.get("message") if isinstance(err, dict) else str(err)
                    self._fail(f"server error: {_sanitize(detail, key)}")
                    return
                if msg.get("goAway"):
                    self._fail("server sent goAway")
                    return
                if "toolCall" in msg and isinstance(msg["toolCall"], dict):
                    self._handle_tool_call(msg["toolCall"])
                if "serverContent" in msg and isinstance(msg["serverContent"], dict):
                    self._handle_server_content(msg["serverContent"])
                elif msg.get("setupComplete") is not None:
                    continue
                # usageMetadata/sessionResumptionUpdate carry no caller output.
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closing:
                self._fail(f"receive failed: {_sanitize(exc, key)}")

    def _fail(self, reason: str) -> None:
        if self._failed or self._closing:
            return
        self._failed = True
        self._active = False
        self._error = _sanitize(reason, self.config._api_key)
        log.warning("gemini live session failed: %s", self._error)
        try:
            asyncio.get_running_loop().create_task(self._shutdown())
        except RuntimeError:
            pass
        cb = self._on_error
        if cb is not None:
            try:
                cb(self._error)
            except Exception:
                pass

    async def _shutdown(self) -> None:
        current = asyncio.current_task()
        for task in (self._send_task, self._recv_task):
            if task is not None and task is not current and not task.done():
                task.cancel()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass

    async def close(self) -> None:
        """Idempotently stop the socket and background loops."""
        if self._closing:
            return
        self._closing = True
        self._active = False
        ws = self._ws
        self._ws = None
        tasks = [t for t in (self._send_task, self._recv_task)
                 if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
