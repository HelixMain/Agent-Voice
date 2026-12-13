"""Optional video track for the same WebRTC call (round-3 blueprint).

Honest capability model — never fake video:

  * ``AGENT_VOICE_VIDEO=test``   synthetic test-pattern track (real
    aiortc VideoStreamTrack frames over the same peer connection).
  * ``AGENT_VOICE_VIDEO=camera`` real camera via cv2 when a device
    exists; when it does not, make_camera_track raises with the exact
    reason and the endpoint continues audio-only.
  * anything else / unset        video off (default, unchanged calls).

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
    """Parse AGENT_VOICE_VIDEO -> 'off' | 'test' | 'camera' (unknown -> off)."""
    raw = os.environ.get("AGENT_VOICE_VIDEO", "").strip().lower()
    if raw in ("test", "pattern", "synthetic"):
        return "test"
    if raw == "camera":
        return "camera"
    if raw in ("", "off", "0", "false", "no"):
        return "off"
    log.warning("unknown AGENT_VOICE_VIDEO=%r — video off", raw)
    return "off"


def _camera_cv2():
    import cv2  # raises ImportError with exact reason when absent
    return cv2


def video_capability(probe_camera: bool = False) -> dict:
    cap = {"video_stack": HAS_VIDEO_STACK, "test_source": HAS_VIDEO_STACK,
           "camera": False, "camera_detail": "not probed"}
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
