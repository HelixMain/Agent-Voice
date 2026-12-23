"""Optional video track for the same WebRTC call (round-3 blueprint).

Honest capability model — never fake video:

  * ``AGENT_VOICE_VIDEO=test``   synthetic test-pattern track (real
    aiortc VideoStreamTrack frames over the same peer connection).
  * ``AGENT_VOICE_VIDEO=camera`` real camera via cv2 when a device
    exists; when it does not, make_camera_track raises with the exact
    reason and the endpoint continues audio-only.
  * ``AGENT_VOICE_VIDEO=avatar`` SID avatar as the remote video source
    via the frame-source interface below; unavailable source = exact
    blocker logged, audio-only continues (never faked).
  * ``AGENT_VOICE_VIDEO=placeholder`` built-in free mocked/rate-limited
    animated orb driven by the outbound speech amplitude, with a visible
    AI badge drawn into the frames. No renderer/model/network/credits.
  * anything else / unset        video off (default, unchanged calls).

Avatar frame-source interface (smallest contract offered to SID,
routed via Bino): a source is an object with
``next_frame(width, height, pts, fps) -> numpy.ndarray`` returning an
``(height, width, 3)`` uint8 RGB frame (a plain callable with the same
signature also works). Register one in-process with
``register_avatar_source(source)`` or point
``AGENT_VOICE_AVATAR_SOURCE="module.path:attribute"`` at a source
instance/callable/class (classes are instantiated no-arg). Returning
None (or a malformed array) yields a blank frame and bumps the track's
``blank_frames`` counter; agent-voice never invents avatar pixels.

``video_capability()`` reports what this host can actually do;
``probe_camera=True`` additionally opens device 0 to test it.
"""
from __future__ import annotations

import asyncio
import fractions
import logging
import math
import os
import time

log = logging.getLogger(__name__)

try:
    import av
    from aiortc import VideoStreamTrack
    HAS_VIDEO_STACK = True
except ImportError:
    HAS_VIDEO_STACK = False

    class VideoStreamTrack:  # type: ignore[no-redef]
        pass


def video_mode() -> str:
    """Parse AGENT_VOICE_VIDEO -> 'off'|'test'|'camera'|'avatar' (unknown -> off)."""
    raw = os.environ.get("AGENT_VOICE_VIDEO", "").strip().lower()
    if raw in ("test", "pattern", "synthetic"):
        return "test"
    if raw == "camera":
        return "camera"
    if raw == "avatar":
        return "avatar"
    if raw in ("placeholder", "mock", "mocked"):
        return "placeholder"
    if raw in ("", "off", "0", "false", "no"):
        return "off"
    log.warning("unknown AGENT_VOICE_VIDEO=%r — video off", raw)
    return "off"


def _camera_cv2():
    import cv2  # raises ImportError with exact reason when absent
    return cv2


def _avatar_capability() -> tuple[bool, str]:
    try:
        _resolve_avatar_source()
        return True, "avatar source resolvable"
    except Exception as e:
        return False, str(e)


def video_capability(probe_camera: bool = False) -> dict:
    _av_ok, _av_detail = _avatar_capability()
    cap = {"video_stack": HAS_VIDEO_STACK, "test_source": HAS_VIDEO_STACK,
           "placeholder_avatar": HAS_VIDEO_STACK,
           "camera": False, "camera_detail": "not probed",
           "avatar": _av_ok, "avatar_detail": _av_detail}
    if not probe_camera:
        return cap
    try:
        cv2 = _camera_cv2()
    except Exception as e:
        cap["camera_detail"] = f"cv2 unavailable: {e}"
        return cap
    cap_obj = cv2.VideoCapture(0)
    try:
        ok = bool(cap_obj.isOpened())
        cap["camera"] = ok
        cap["camera_detail"] = "device 0 opened" if ok else "device 0 not opened (no camera on this host)"
    finally:
        cap_obj.release()
    return cap


class TestPatternVideoTrack(VideoStreamTrack):
    """Synthetic test source: moving bar on a solid field, ~15 fps."""

    kind = "video"

    def __init__(self, width: int = 320, height: int = 240, fps: int = 15):
        super().__init__()
        self.width, self.height, self.fps = width, height, fps
        self._pts = 0
        self._start = None

    async def recv(self):
        import numpy as np
        if self._start is None:
            self._start = time.time()
        else:
            wait = self._start + (self._pts / self.fps) - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
        arr = np.zeros((self.height, self.width, 3), dtype=np.uint8)
        x = (self._pts * 8) % self.width
        arr[:, :] = (24, 48, 96)
        arr[:, x:x + 24] = (220, 220, 220)
        frame = av.VideoFrame.from_ndarray(arr, format="rgb24").reformat(
            format="yuv420p", width=self.width, height=self.height)
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, self.fps)
        self._pts += 1
        return frame


class CameraVideoTrack(VideoStreamTrack):
    """Real camera frames via cv2 (device must exist; see make_camera_track)."""

    kind = "video"

    def __init__(self, cap, fps: int = 15):
        super().__init__()
        self._cap = cap
        self.fps = fps
        self._pts = 0
        self._start = None

    async def recv(self):
        if self._start is None:
            self._start = time.time()
        else:
            wait = self._start + (self._pts / self.fps) - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
        loop = asyncio.get_running_loop()
        ok, bgr = await loop.run_in_executor(None, self._cap.read)
        if not ok or bgr is None:
            raise RuntimeError("camera frame read failed")
        import numpy as np
        rgb = np.ascontiguousarray(bgr[:, :, ::-1])  # BGR -> RGB
        frame = av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format="yuv420p")
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, self.fps)
        self._pts += 1
        return frame


# ---------------------------------------------------------------------------
# Avatar source (SID integration point; renderer lives outside agent-voice)
_AVATAR_SOURCE = None


def register_avatar_source(source) -> None:
    """Register the SID avatar frame source for this process (see module docstring for the next_frame contract)."""
    global _AVATAR_SOURCE
    _AVATAR_SOURCE = source
    log.info("avatar frame source registered: %r", type(source).__name__)


def genome_from_card(card) -> dict | None:
    """Derive a SID genome mapping from the call's CARD (no second identity source).

    A real genome document carried on the card (``avatar_genome`` /
    ``genome`` mapping) passes through untouched. Otherwise a minimal
    placeholder genome is derived from the card's own id (plus name/
    tagline/format when present): SID's placeholder raster hashes the
    genome mapping, and SID requires a non-empty ``schema_version`` -
    the "1" default here is a binding token for that placeholder,
    never a claim about SID's canonical genome schema. Returns None
    when the card carries no usable id.
    """
    from collections.abc import Mapping as _Mapping
    if not isinstance(card, dict) or not card:
        return None
    for key in ("avatar_genome", "genome"):
        val = card.get(key)
        if isinstance(val, _Mapping) and val:
            return dict(val)
    cid = None
    for key in ("id", "organization_id", "organizationId"):
        if isinstance(card.get(key), str) and card[key].strip():
            cid = card[key].strip()
            break
    if not cid:
        return None
    genome: dict = {"id": cid}
    sv = card.get("schema_version") or card.get("genome_schema_version")
    genome["schema_version"] = sv.strip() if isinstance(sv, str) and sv.strip() else "1"
    for key in ("name", "tagline", "format"):
        if isinstance(card.get(key), str) and card[key].strip():
            genome[key] = card[key].strip()
    return genome


def _call_source_factory(factory, card):
    """Build a frame source from a factory reference (module:attribute).

    Two shapes are supported, and they are told apart by the signature, not
    by trial and error:

    * zero required arguments - a source already configured elsewhere, e.g.
      SID's ``sid_render_adapters.delivery:source_from_env``, which reads
      ``SID_CLIP_URL`` + ``SID_CLIP_TOKEN`` for the rendered clip it serves on
      loopback (contract ``sid-render/delivery/1``);
    * one required argument - a genome factory such as
      ``sid_character_engine:make_avatar_frame_source``; the genome is bound
      here from the call's CARD, never from a second identity source.

    A factory that fails (missing env, unavailable renderer) raises with its
    own reason; the caller turns that into the logged audio-only blocker.
    """
    import inspect
    try:
        required = [p for p in inspect.signature(factory).parameters.values()
                    if p.default is p.empty
                    and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    except (TypeError, ValueError):
        required = None
    if required is not None and not required:
        return factory()
    return _bind_factory(factory, card)


def _bind_factory(factory, card):
    """Bind a genome factory (e.g. SID make_avatar_frame_source) caller-side."""
    genome = genome_from_card(card)
    if genome is None:
        raise RuntimeError(
            "avatar unavailable: factory needs a genome but none is "
            "derivable from the call's CARD/session context (no card id)")
    return factory(genome)


def _resolve_avatar_source(card=None):
    if _AVATAR_SOURCE is not None:
        return _AVATAR_SOURCE
    spec = os.environ.get("AGENT_VOICE_AVATAR_SOURCE", "").strip()
    if spec:
        if ":" not in spec:
            raise RuntimeError(
                f"avatar unavailable: AGENT_VOICE_AVATAR_SOURCE={spec!r} "
                "is not in 'module.path:attribute' form")
        mod_name, attr = spec.split(":", 1)
        try:
            import importlib
            import inspect as _inspect
            obj = getattr(importlib.import_module(mod_name), attr)
            if _inspect.isclass(obj):
                obj = obj()
            elif _inspect.isfunction(obj):
                # Factory: zero-arg (SID sid-render/delivery/1 source_from_env,
                # env-configured clip) or genome-arg (sid-character-engine
                # placeholder, genome bound caller-side from the CARD).
                obj = _call_source_factory(obj, card)
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"avatar unavailable: cannot resolve "
                               f"AGENT_VOICE_AVATAR_SOURCE={spec!r} ({e})") from e
        return obj
    # Default SID binding: factory from sid-character-engine when installed.
    try:
        from sid_character_engine import make_avatar_frame_source
    except Exception as e:
        raise RuntimeError(
            "avatar unavailable: no source registered via "
            "register_avatar_source(), AGENT_VOICE_AVATAR_SOURCE unset, and "
            f"sid_character_engine not importable ({e})") from e
    return _bind_factory(make_avatar_frame_source, card)


def _source_frame(source, width: int, height: int, pts: int, fps: int):
    """One RGB ndarray frame from a source object/callable, or None."""
    fn = getattr(source, "next_frame", None) or source
    return fn(width, height, pts, fps)


class PlaceholderAvatarSource:
    """Free mocked/rate-limited agent avatar: audio-driven orb + visible AI badge.

    Deliberately a placeholder, never a representation of a real person or a
    reconstructed likeness. ``level_fn`` returns the current outbound speech
    amplitude in 0..1 (``QueueAudioTrack.level``); the mouth/orb pulse follows
    it, so the motion is lip-sync-ish with the agent's actual voice. Frames are
    drawn locally with numpy only: no model, network request, credential or
    paid preview. The caller-side tile also carries an HTML AI badge; the
    badge is drawn into every frame too so a raw video receiver still sees it.
    """

    _GLYPHS = {
        "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
        "I": ("11111", "00100", "00100", "00100", "00100", "00100", "11111"),
    }

    def __init__(self, level_fn=None):
        self._level_fn = level_fn
        self.frames = 0

    def _level(self) -> float:
        if self._level_fn is None:
            return 0.0
        try:
            return max(0.0, min(1.0, float(self._level_fn())))
        except Exception:
            return 0.0

    def next_frame(self, width, height, pts, fps):
        import numpy as np
        w, h = int(width), int(height)
        if w < 16 or h < 16:
            return np.zeros((max(1, h), max(1, w), 3), dtype=np.uint8)
        arr = np.zeros((h, w, 3), dtype=np.uint8)
        yy = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
        arr[..., 0] = (14 + 18 * (1 - yy)).astype(np.uint8)
        arr[..., 1] = (24 + 30 * (1 - yy)).astype(np.uint8)
        arr[..., 2] = (48 + 55 * (1 - yy)).astype(np.uint8)

        t = float(pts) / max(1.0, float(fps))
        amp = self._level()
        idle = 0.5 + 0.5 * math.sin(t * 1.9)
        energy = max(amp, 0.07 * idle)
        cx = w * 0.5
        cy = h * (0.50 + 0.012 * math.sin(t * 1.7))
        base_r = h * 0.24
        r = base_r * (0.94 + 0.16 * min(1.0, energy))
        gy, gx = np.ogrid[:h, :w]
        dist = np.sqrt((gx - cx) ** 2 + (gy - cy) ** 2)

        # soft outer glow reacts to speech amplitude
        glow = np.clip(1.0 - np.abs(dist - r) / max(1.0, h * 0.11), 0.0, 1.0)
        glow_mask = glow > 0
        g0 = (50 + 90 * energy * glow).astype(np.uint8)
        g1 = (130 + 70 * energy * glow).astype(np.uint8)
        g2 = (210 + 30 * energy * glow).astype(np.uint8)
        arr[..., 0] = np.where(glow_mask, np.maximum(arr[..., 0], g0), arr[..., 0])
        arr[..., 1] = np.where(glow_mask, np.maximum(arr[..., 1], g1), arr[..., 1])
        arr[..., 2] = np.where(glow_mask, np.maximum(arr[..., 2], g2), arr[..., 2])

        # orb body
        orb = dist <= r
        arr[orb] = (int(64 + 120 * energy), int(146 + 65 * energy),
                    int(232 - 55 * energy))

        # eyes (blink now and then)
        blink = (int(t * 10) % 47) == 0
        eye_r = max(1.0, r * (0.045 if blink else 0.105))
        for sx in (-0.34, 0.34):
            ex, ey = cx + sx * r, cy - 0.20 * r
            em = ((gx - ex) ** 2 + (gy - ey) ** 2) <= eye_r ** 2
            arr[em] = (15, 23, 42)

        # mouth opens with amplitude: lip-sync-ish placeholder
        mouth_w = max(2.0, r * 0.42)
        mouth_h = max(1.0, r * (0.045 + 0.30 * math.sqrt(max(0.0, amp))))
        mouth = (((gx - cx) / mouth_w) ** 2
                 + ((gy - (cy + r * 0.34)) / mouth_h) ** 2) <= 1.0
        arr[mouth] = (15, 23, 42)

        # subtle sound bars flanking the orb
        for i in range(3):
            bh = max(1.0, r * (0.12 + 0.55 * amp * (0.55 + 0.45 * abs(
                math.sin(t * 6.0 + i * 1.1)))))
            for side in (-1, 1):
                bx = int(cx + side * (r + h * (0.07 + i * 0.055)))
                bw = max(1, int(w * 0.012))
                if 0 <= bx - bw < w:
                    y0 = int(cy - bh / 2)
                    y1 = int(cy + bh / 2)
                    arr[max(0, y0):min(h, max(y0 + 1, y1)), max(0, bx - bw):min(w, bx + bw)] = (
                        226, 232, 240)

        # Clear visible AI badge, top-left, in every frame
        s = max(2, min(4, w // 100))
        pad = s * 2
        badge_w = pad * 2 + (5 + 2 + 5) * s
        badge_h = pad * 2 + 7 * s
        x0, y0 = max(0, s), max(0, s)
        x1, y1 = min(w, x0 + badge_w), min(h, y0 + badge_h)
        arr[y0:y1, x0:x1] = (250, 204, 21)
        tx, ty = x0 + pad, y0 + pad
        for ch in "AI":
            for ry, row in enumerate(self._GLYPHS[ch]):
                for rx, bit in enumerate(row):
                    if bit == "1":
                        py0, py1 = ty + ry * s, ty + (ry + 1) * s
                        px0, px1 = tx + rx * s, tx + (rx + 1) * s
                        if py0 < h and px0 < w:
                            arr[py0:min(h, py1), px0:min(w, px1)] = (15, 23, 42)
            tx += (5 + 2) * s

        self.frames += 1
        return arr


def make_placeholder_track(width: int = 320, height: int = 240, fps: int = 12, *,
                           audio_level=None) -> AvatarVideoTrack:
    """Built-in free mocked/rate-limited avatar track (max 12 fps).

    ``audio_level`` is an optional 0..1 callable (usually
    ``outbound.level``); the orb mouth follows it. Never raises for missing
    renderer/credits: this is the explicitly labelled placeholder path.
    """
    capped_fps = max(1, min(int(fps), 12))
    return AvatarVideoTrack(PlaceholderAvatarSource(level_fn=audio_level),
                            width=width, height=height, fps=capped_fps)


class AvatarVideoTrack(VideoStreamTrack):
    """aiortc track wrapping an external avatar frame source (SID)."""

    kind = "video"

    def __init__(self, source, width: int = 320, height: int = 240, fps: int = 15):
        super().__init__()
        self._source = source
        self.width, self.height, self.fps = width, height, fps
        self._pts = 0
        self._start = None
        self.blank_frames = 0

    async def recv(self):
        import numpy as np
        if self._start is None:
            self._start = time.time()
        else:
            wait = self._start + (self._pts / self.fps) - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
        arr = None
        try:
            raw = _source_frame(self._source, self.width, self.height, self._pts, self.fps)
            cand = np.asarray(raw) if raw is not None else None
            if cand is not None and cand.ndim == 3 and cand.shape[2] == 3:
                arr = cand.astype(np.uint8, copy=False)
        except Exception as e:
            log.warning("avatar source frame failed at pts=%d: %s", self._pts, e)
        if arr is None:
            self.blank_frames += 1
            arr = np.zeros((self.height, self.width, 3), dtype=np.uint8)
        frame = av.VideoFrame.from_ndarray(arr, format="rgb24").reformat(
            format="yuv420p", width=self.width, height=self.height)
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, self.fps)
        self._pts += 1
        return frame


def make_avatar_track(width: int = 320, height: int = 240, fps: int = 15, *, card=None) -> AvatarVideoTrack:
    """Build the avatar track or raise RuntimeError with the exact blocker.

    ``card`` is the call's loaded CARD (same dict session_context
    resolved identity from); used only to bind a genome when the
    resolved source is a factory such as SID's make_avatar_frame_source.
    """
    return AvatarVideoTrack(_resolve_avatar_source(card), width=width, height=height, fps=fps)


def make_camera_track(index: int = 0) -> CameraVideoTrack:
    """Open the camera or raise RuntimeError with the exact blocker."""
    try:
        cv2 = _camera_cv2()
    except Exception as e:
        raise RuntimeError(f"camera unavailable: cv2 not importable ({e})") from e
    cap = cv2.VideoCapture(index)
    if not cap.isOpened():
        cap.release()
        raise RuntimeError(f"camera unavailable: cv2.VideoCapture({index}) did not open (no camera device on this host)")
    return CameraVideoTrack(cap)
