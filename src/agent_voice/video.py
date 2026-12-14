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
