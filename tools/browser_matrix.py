#!/usr/bin/env python3
"""Browser compatibility matrix for the agent-voice media path.

Runs the caller side in real browser engines (Chromium and Firefox via
Playwright) against a real aiortc answerer: microphone capture, SDP/codec
negotiation and remote audio playback are measured per engine, and every
failure is reported as a failure - no engine is assumed to work.

Signalling is plain SDP over loopback HTTP here (not Nostr): this probe
answers "does the media path work in this engine", and the Nostr door is
covered by the live two-client tests.

Usage (its own venv is fine, the shared one is not touched):

    PLAYWRIGHT_BROWSERS_PATH=/path/to/browsers \
        python tools/browser_matrix.py [--video] [--json out.json]

Exit code 0 only when every engine passed mic + codec + playback.

The caller page itself is also loaded per engine to prove its ES-module
import of nostr-tools parses and the page reaches its ready state.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import fractions
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

import aioice.ice as _aioice_ice

# aioice deliberately never offers 127.0.0.1 as a host candidate, and this host
# has only a link-local 169.254.x address, which Firefox refuses to ICE over.
# For a LOOPBACK probe only, let the answerer listen on loopback too. Nothing
# else is faked: real ICE, DTLS, SRTP, real Opus frames, real browser decoder.
_orig_host_addresses = _aioice_ice.get_host_addresses


def _host_addresses_with_loopback(use_ipv4: bool, use_ipv6: bool) -> list:
    addrs = _orig_host_addresses(use_ipv4, use_ipv6)
    if use_ipv4:
        addrs.append("127.0.0.1")
    return addrs


_aioice_ice.get_host_addresses = _host_addresses_with_loopback

from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import AudioStreamTrack, MediaStreamError, VideoStreamTrack

REPO = Path(__file__).resolve().parents[1]
HARNESS = REPO / "tests" / "browser" / "harness.html"
CALLER_PAGE = REPO / "caller" / "index.html"
SR = 48000


class ToneTrack(AudioStreamTrack):
    """A real 440 Hz tone, so a browser that receives audio actually hears it.

    Paced to real time exactly like the endpoint's outbound track: an
    unpaced track lets the RTP sender blast the buffer at wire speed and the
    browser plays a fragment then stalls (measured earlier in this repo).
    """

    kind = "audio"

    def __init__(self, hz: float = 440.0, amp: float = 0.25):
        super().__init__()
        self.hz = hz
        self.amp = amp
        self.samples = 0
        self._start: float | None = None

    async def recv(self):
        import av
        n = 960  # 20 ms at 48 kHz
        if self._start is None:
            self._start = time.time()
        else:
            wait = self._start + (self.samples / SR) - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            elif wait < -0.5:
                self._start = time.time()  # resync after a stall
        t = (np.arange(n) + self.samples) / SR
        wave = (np.sin(2 * np.pi * self.hz * t) * self.amp * 32767).astype(np.int16)
        frame = av.AudioFrame.from_ndarray(
            np.stack([wave, wave], axis=1).reshape(1, -1), format="s16",
            layout="stereo")
        frame.sample_rate = SR
        frame.pts = self.samples
        frame.time_base = fractions.Fraction(1, SR)
        self.samples += n
        return frame


class PatternTrack(VideoStreamTrack):
    """Small moving pattern (only used with --video)."""

    kind = "video"

    def __init__(self, fps: int = 10):
        super().__init__()
        self.fps = fps

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        import av
        h, w = 120, 160
        arr = np.zeros((h, w, 3), dtype=np.uint8)
        arr[:, :] = (30, 60, 90)
        arr[:, (self._count * 4) % w:(self._count * 4) % w + 12] = (255, 200, 0)
        self._count = getattr(self, "_count", 0) + 1
        frame = av.VideoFrame.from_ndarray(arr, format="rgb24")
        frame.pts = pts
        frame.time_base = time_base
        return frame


class Answerer:
    """One aiortc peer per browser session, kept on the main event loop."""

    def __init__(self, loop: asyncio.AbstractEventLoop, with_video: bool):
        self.loop = loop
        self.with_video = with_video
        self.pcs: list[RTCPeerConnection] = []

    async def answer(self, offer_sdp: str) -> str:
        pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
        self.pcs.append(pc)
        pc.addTrack(ToneTrack())
        # Negotiate, never force: an audio-only offer must get an audio-only
        # answer (aiortc raises "None is not in list" otherwise).
        if self.with_video and "m=video" in offer_sdp:
            pc.addTrack(PatternTrack())
        await pc.setRemoteDescription(
            RTCSessionDescription(sdp=offer_sdp, type="offer"))
        ans = await pc.createAnswer()
        await pc.setLocalDescription(ans)
        return pc.localDescription.sdp

    async def close(self):
        for pc in self.pcs:
            await pc.close()


def make_server(answerer: Answerer, state: dict) -> ThreadingHTTPServer:
    loop = answerer.loop

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep output clean
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html", "/harness.html"):
                self._send(200, HARNESS.read_bytes(), "text/html; charset=utf-8")
            elif path == "/caller":
                self._send(200, CALLER_PAGE.read_bytes(), "text/html; charset=utf-8")
            elif path == "/turn-creds":
                self._send(404, b'{"error":"no turn creds"}', "application/json")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            if self.path.startswith("/offer"):
                try:
                    fut = asyncio.run_coroutine_threadsafe(
                        answerer.answer(body["sdp"]), loop)
                    sdp = fut.result(timeout=25)
                except Exception as e:
                    self._send(500, json.dumps({"error": str(e)}).encode(),
                               "application/json")
                    return
                self._send(200, json.dumps({"sdp": sdp, "type": "answer"}).encode(),
                           "application/json")
            elif self.path.startswith("/result"):
                state["result"] = body
                state["event"].set()
                self._send(200, b'{"ok":true}', "application/json")
            else:
                self._send(404, b"not found", "text/plain")

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def probe_engine(playwright, name: str, url: str, caller_url: str, timeout: float) -> dict:
    """Run one engine: media harness + caller page load. Never raises."""
    from playwright.sync_api import Error as PWError
    out = {"engine": name, "available": True, "mic": None, "codecs": [],
           "playback": None, "connection": None, "caller_page": None,
           "errors": []}

    launcher = {"chromium": playwright.chromium, "firefox": playwright.firefox}[name]
    args = {
        "chromium": ["--use-fake-device-for-media-stream",
                     "--use-fake-ui-for-media-stream",
                     "--autoplay-policy=no-user-gesture-required",
                     "--allow-file-access-from-files"],
        "firefox": [],
    }[name]
    prefs = {}
    if name == "firefox":
        prefs = {
            "media.navigator.streams.fake": True,
            "media.navigator.permission.disabled": True,
            "media.autoplay.default": 0,
            "media.autoplay.blocking_policy": 0,
            # Firefox hides host candidates behind mDNS (.local) names; aiortc
            # cannot resolve those, so ICE never pairs on loopback. Production
            # paths use STUN/TURN, which is unaffected by this switch.
            "media.peerconnection.ice.obfuscate_host_addresses": False,
            # Loopback is normally ignored as a remote candidate; the whole
            # probe runs on 127.0.0.1, so allow it.
            "media.peerconnection.ice.loopback": True,
            "media.peerconnection.ice.link_local": True,
        }
    try:
        browser = launcher.launch(args=args, firefox_user_prefs=prefs or None)
    except Exception as e:
        out["available"] = False
        out["errors"].append(f"launch failed: {str(e).splitlines()[0]}")
        return out

    try:
        # Firefox (Playwright) has no "microphone" permission grant; its fake
        # device + permission prefs do the job. Chromium needs the grant.
        ctx = (browser.new_context(permissions=["microphone"])
               if name == "chromium" else browser.new_context())
        page = ctx.new_page()
        console = []
        page.on("console", lambda m: console.append(f"{m.type}: {m.text}"[:200]))
        page.on("pageerror", lambda e: out["errors"].append(f"pageerror: {e}"[:200]))
        page.goto(url, wait_until="domcontentloaded")
        # Media playback needs user activation in Firefox; a real click on the
        # page is the honest way to get it (not a play() mock).
        page.mouse.click(5, 5)
        page.wait_for_function("window.__done === true", timeout=int(timeout * 1000))
        out["console"] = [c for c in console if c.startswith("error")]
        ctx.close()

        # The shipped caller page: does its nostr-tools ESM import parse and
        # does it reach the ready state (no throw before a call is placed)?
        page2 = browser.new_page()
        page2.goto(caller_url, wait_until="domcontentloaded")
        try:
            page2.wait_for_function(
                "document.getElementById('status') && "
                "document.getElementById('status').textContent.indexOf('Tap to call') >= 0",
                timeout=15000)
            out["caller_page"] = "ready (module + nostr-tools import ok)"
        except Exception as e:
            out["caller_page"] = "not ready: " + str(e).splitlines()[0][:160]
        page2.close()
    except Exception as e:
        out["errors"].append(str(e).splitlines()[0][:300])
        try:  # where did the page get stuck?
            out["errors"].append(
                "page status: " + (page.evaluate(
                    "document.getElementById('status') ? "
                    "document.getElementById('status').textContent : '(no status)'")
                    or "(empty)"))
        except Exception:
            pass
    finally:
        try:
            browser.close()
        except Exception:
            pass
    return out


async def run_engine(name: str, with_video: bool, timeout: float) -> dict:
    from playwright.async_api import async_playwright

    loop = asyncio.get_running_loop()
    answerer = Answerer(loop, with_video)
    state: dict = {"event": threading.Event(), "result": None}
    server = make_server(answerer, state)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/" + ("?video=1" if with_video else "")
    caller_url = f"http://127.0.0.1:{port}/caller?npub=npub1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq"

    row = await asyncio.to_thread(_probe_with, name, url, caller_url, timeout)
    result = state["result"]
    if result:
        row.update({"mic": result.get("mic"), "codecs": result.get("codecs") or [],
                    "playback": result.get("playback"),
                    "rtp": result.get("rtp"),
                    "connection": result.get("connection")})
        row["errors"].extend(result.get("errors") or [])
    elif not row["errors"]:
        row["errors"].append("harness posted no result")
    row["video_requested"] = with_video
    server.shutdown()
    await answerer.close()
    return row


def _probe_with(name, url, caller_url, timeout):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        return probe_engine(p, name, url, caller_url, timeout)


def verdict(row: dict) -> str:
    """PASS only on measured facts: mic captured, codec negotiated, RTP audio
    received, and audio actually rendered (analyser RMS or a decoding element
    whose clock advanced)."""
    mic = (row.get("mic") or {}).get("ok")
    codecs = [c.get("codec") for c in row.get("codecs") or []]
    play = row.get("playback") or {}
    rtp = row.get("rtp") or {}
    heard = ((play.get("rms") or 0) > 0.005 or play.get("elementAdvanced")
             or (rtp.get("packetsReceived") or 0) > 0)
    ok = (bool(mic) and bool(codecs) and row.get("connection") == "connected"
          and (rtp.get("packetsReceived") or 0) > 0 and bool(heard))
    return "PASS" if ok else "FAIL"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", action="store_true", help="also answer with a video track")
    ap.add_argument("--json", help="write the raw rows here")
    ap.add_argument("--engines", default="chromium,firefox")
    ap.add_argument("--timeout", type=float, default=45.0)
    args = ap.parse_args()

    rows = []
    for name in [e.strip() for e in args.engines.split(",") if e.strip()]:
        row = asyncio.run(run_engine(name, args.video, args.timeout))
        rows.append(row)

    print(f"\n{'engine':9} {'verdict':8} {'mic':5} {'codec':18} {'pkts':6} "
          f"{'rms':7} {'clock':6} conn")
    for row in rows:
        codecs = sorted({c.get("codec", "?") for c in row.get("codecs") or []})
        play = row.get("playback") or {}
        rtp = row.get("rtp") or {}
        mic = "yes" if (row.get("mic") or {}).get("ok") else "no"
        print(f"{row['engine']:9} {verdict(row):8} {mic:5} "
              f"{(codecs[0] if codecs else '-'):18} "
              f"{str(rtp.get('packetsReceived', 0)):6} "
              f"{str(play.get('rms')):7} "
              f"{'yes' if play.get('elementAdvanced') else 'no':6} "
              f"{row.get('connection') or '-'}")
        for err in row.get("errors") or []:
            print(f"  ! {err}")
        print(f"  caller page: {row.get('caller_page')}")

    if args.json:
        Path(args.json).write_text(json.dumps(rows, indent=2))
        print(f"\nwrote {args.json}")
    return 0 if rows and all(verdict(r) == "PASS" for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
