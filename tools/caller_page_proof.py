#!/usr/bin/env python3
"""Live browser proof for the shipped caller page (known CARD vs fail closed).

Starts a real `python -m agent_voice` endpoint subprocess with the Santino's
Pizza fixture CARD and `AGENT_VOICE_VIDEO=placeholder`, serves the shipped
`caller/index.html` over local HTTP, and drives headless Chromium through:

  * known CARD: click Call, connect over a Nostr relay, verify remote audio
    RMS + clock, the placeholder avatar tile is visible with its AI badge,
    decoded video frames are moving and non-black, the endpoint greets from
    the loaded CARD, hears a spoken question (STT), and replies (TTS); hang
    up cleanly and capture screenshots;
  * missing `?npub=`: page refuses immediately, Call button disabled;
  * invalid `?npub=`: page refuses immediately, Call button disabled;
  * unknown (valid) `?npub=`: no endpoint answers -> after the page's ring
    timeout it fails closed with a clear status, never `Connected`.

Run with a Python that has playwright installed, and point
`--endpoint-python` at the agent-voice runtime venv. Nothing here fakes a
result: an unavailable browser, missing video frames, missing transcript or
failed call exits non-zero with the observed JSON.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_RELAY = "wss://nos.lol,wss://relay.primal.net,wss://relay.damus.io"
DEFAULT_CARD = "tests/fixtures/card-0.2-santino.md"

TAP_JS = """() => {
  const el = document.getElementById('remoteAudio');
  if (!el || !el.srcObject) return null;
  const tracks = el.srcObject.getAudioTracks();
  if (!tracks.length) return null;
  let ctx = window.__avctx || (window.__avctx = new AudioContext());
  const src = ctx.createMediaStreamSource(el.srcObject);
  const an = ctx.createAnalyser(); an.fftSize = 2048;
  src.connect(an);
  window.__src = src;
  if (ctx.state === 'suspended') ctx.resume().catch(() => {});
  window.__an = an; window.__buf = new Float32Array(an.fftSize);
  window.__rms = [];
  if (!window.__timer) {
    window.__timer = setInterval(() => {
      if (!window.__an) return;
      window.__an.getFloatTimeDomainData(window.__buf);
      let s = 0; for (const v of window.__buf) s += v * v;
      window.__rms.push({t: Date.now(), rms: Math.sqrt(s / window.__buf.length),
                         ct: el.currentTime});
    }, 100);
  }
  return {ctx: ctx.state, readyState: tracks[0].readyState, muted: tracks[0].muted};
}"""

AVATAR_JS = """() => {
  const tile = document.getElementById('avatarTile');
  const v = document.getElementById('remoteVideo');
  const badge = tile ? tile.querySelector('.aiBadge') : null;
  const r = tile && !tile.hidden ? tile.getBoundingClientRect() : null;
  let sample = null;
  try {
    if (v && v.videoWidth && v.videoHeight) {
      const c = document.createElement('canvas'); c.width = 64; c.height = 48;
      const g = c.getContext('2d'); g.drawImage(v, 0, 0, 64, 48);
      const d = g.getImageData(0, 0, 64, 48).data;
      let rsum = 0, gsum = 0, bsum = 0, nonblack = 0, yellow = 0, checksum = 0;
      const n = d.length / 4;
      for (let i = 0; i < d.length; i += 4) {
        const R = d[i], G = d[i+1], B = d[i+2];
        rsum += R; gsum += G; bsum += B;
        if (R + G + B > 60) nonblack++;
        if (R > 160 && G > 130 && B < 130) yellow++;
        checksum = (checksum * 31 + R * 3 + G * 5 + B * 7) >>> 0;
      }
      sample = {r: +(rsum/n).toFixed(2), g: +(gsum/n).toFixed(2),
                b: +(bsum/n).toFixed(2), nonblack, yellow, checksum};
    }
  } catch (e) { sample = {error: String(e)}; }
  return {
    hidden: tile ? tile.hidden : null,
    visible: !!(tile && !tile.hidden && r && r.width > 0 && r.height > 0),
    rect: r ? {x: r.x, y: r.y, w: r.width, h: r.height} : null,
    badge_text: badge ? badge.textContent.trim() : null,
    badge_visible: !!(badge && badge.offsetWidth > 0 && badge.offsetHeight > 0),
    status: document.getElementById('status')?.textContent || '',
    videoWidth: v ? v.videoWidth : 0, videoHeight: v ? v.videoHeight : 0,
    readyState: v ? v.readyState : null, paused: v ? v.paused : null,
    currentTime: v ? +v.currentTime.toFixed(3) : null, sample,
  };
}"""


def log_progress(msg: str) -> None:
    print(f"[proof] {msg}", file=sys.stderr, flush=True)


def rms_summary(samples):
    if not samples:
        return {"samples": 0, "loud": 0, "max_rms": 0.0, "bursts": 0,
                "clock_advance_s": 0.0}
    loud = [s for s in samples if s["rms"] > 0.03]
    bursts, prev = 0, None
    for s in loud:
        if prev is None or s["t"] - prev > 2500:
            bursts += 1
        prev = s["t"]
    cts = [s["ct"] for s in samples if isinstance(s.get("ct"), (int, float))]
    return {"samples": len(samples), "loud": len(loud),
            "max_rms": round(max((s["rms"] for s in samples), default=0.0), 4),
            "bursts": bursts,
            "clock_advance_s": round(max(cts) - min(cts), 2) if len(cts) > 1 else 0.0}


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.split("?")[0] == "/turn-creds":
            self.send_response(404)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"no turn creds"}')
            return
        super().do_GET()


def start_http():
    handler = lambda *a, **kw: QuietHandler(*a, directory=str(REPO), **kw)  # noqa: E731
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def start_endpoint(py: str, state: Path, relay: str, card: str, log_path: Path):
    env = dict(os.environ)
    sib = REPO.parent
    pp = [str(REPO / "src"), str(sib / "agent-phone"), str(sib / "minipae")]
    if env.get("PYTHONPATH"):
        pp.append(env["PYTHONPATH"])
    env.update({
        "PYTHONPATH": os.pathsep.join(pp),
        "AGENT_VOICE_STATE": str(state),
        "AGENT_VOICE_RELAYS": relay,
        "AGENT_VOICE_CARD": card,
        "AGENT_VOICE_BACKEND": "echo",
        "AGENT_VOICE_VIDEO": "placeholder",
        "AGENT_VOICE_STT_BACKEND": env.get("AGENT_VOICE_STT_BACKEND", "faster-whisper"),
    })
    for k in ("AGENT_VOICE_SECKEY", "AGENT_VOICE_HTTP_PORT",
              "AGENT_VOICE_REQUIRE_INVITE", "AGENT_VOICE_GREETING"):
        env.pop(k, None)
    logf = open(log_path, "wb")
    proc = subprocess.Popen([py, "-m", "agent_voice"], cwd=REPO, env=env,
                            stdout=logf, stderr=subprocess.STDOUT)
    deadline = time.time() + 180
    while time.time() < deadline:
        if proc.poll() is not None:
            logf.close()
            raise RuntimeError("endpoint exited %s: %s" % (
                proc.returncode, log_path.read_text(errors="replace")[-1500:]))
        if "VoiceEndpoint live as" in log_path.read_text(errors="replace"):
            break
        time.sleep(1)
    else:
        proc.terminate()
        logf.close()
        raise RuntimeError("endpoint never reached live state")
    sk_hex = (state / "seckey").read_text().strip()
    out = subprocess.run(
        [py, "-c", "import sys; sys.path.insert(0, sys.argv[1]);"
         "from agent_phone import Identity; print(Identity(bytes.fromhex(sys.argv[2])).npub)",
         str(REPO / "src"), sk_hex],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    npubs = [l.strip() for l in out.stdout.splitlines() if l.strip().startswith("npub1")]
    if not npubs:
        raise RuntimeError(f"could not derive npub: {out.stderr[-500:]}")
    return proc, logf, npubs[0], env


def unknown_npub(py: str, env: dict) -> str:
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import secrets;"
            "from agent_phone import Identity;"
            "print(Identity(secrets.token_bytes(32)).npub)")
    out = subprocess.run([py, "-c", code, str(REPO / "src")], cwd=REPO,
                         env=env, capture_output=True, text=True, timeout=60)
    for line in out.stdout.splitlines():
        if line.strip().startswith("npub1"):
            return line.strip()
    raise RuntimeError(f"could not mint unknown npub: {out.stderr[-400:]}")


def chromium_path():
    cand = os.environ.get("CHROMIUM_PATH")
    if cand and os.path.exists(cand):
        return cand
    found = sorted(glob.glob("/root/.cache/ms-playwright/chromium-*/chrome-linux64/chrome"))
    return found[-1] if found else None


def load_page(page, url, console_errors, page_errors, progress):
    console_errors.clear()
    page_errors.clear()
    page.goto(url, wait_until="load", timeout=60000)
    page.wait_for_function("() => window.__callerModuleStarted === true",
                           timeout=30000)
    log_progress(f"page loaded: {progress}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--endpoint-python", default=os.environ.get("AGENT_VOICE_PYTHON", sys.executable))
    ap.add_argument("--relay", default=DEFAULT_RELAY)
    ap.add_argument("--card", default=str(REPO / DEFAULT_CARD))
    ap.add_argument("--mic-file", default=os.environ.get("AGENT_VOICE_MIC_WAV", ""))
    ap.add_argument("--screenshot-dir", default="")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--listen-seconds", type=int, default=12)
    ap.add_argument("--reply-timeout", type=int, default=120)
    ap.add_argument("--state-dir", default="")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    work = Path(args.state_dir or tempfile.mkdtemp(prefix="av-caller-proof-"))
    work.mkdir(parents=True, exist_ok=True)
    shots = Path(args.screenshot_dir) if args.screenshot_dir else None
    if shots:
        shots.mkdir(parents=True, exist_ok=True)
    log_path = work / "endpoint.log"
    proc = logf = http = browser = None
    results = {"ok": False, "relay": args.relay, "card": args.card,
               "endpoint_python": args.endpoint_python, "state_dir": str(work),
               "log_path": str(log_path), "screenshots": {}, "scenarios": {}}
    try:
        log_progress("starting endpoint")
        proc, logf, npub, ep_env = start_endpoint(
            args.endpoint_python, work / "state", args.relay, args.card, log_path)
        results["npub"] = npub
        bad_npub = unknown_npub(args.endpoint_python, ep_env)
        results["unknown_npub"] = bad_npub
        http, port = start_http()
        base = f"http://127.0.0.1:{port}/caller/index.html"
        results["base_url"] = base
        results["known_url"] = f"{base}?npub={npub}&relay={args.relay}"
        log_progress(f"endpoint live; caller base {base}")

        with sync_playwright() as pw:
            exe = chromium_path()
            launch = {
                "args": ["--no-sandbox",
                         "--use-fake-device-for-media-stream",
                         "--use-fake-ui-for-media-stream",
                         "--autoplay-policy=no-user-gesture-required"],
                "headless": True,
            }
            if exe:
                launch["executable_path"] = exe
                results["chromium"] = exe
            if args.mic_file:
                launch["args"].append(f"--use-file-for-fake-audio-capture={args.mic_file}")
            browser = pw.chromium.launch(**launch)
            ctx = browser.new_context(permissions=["microphone"],
                                      viewport={"width": 900, "height": 1000})
            page = ctx.new_page()
            ce, pe = [], []
            page.on("console", lambda m: ce.append(m.text[:300])
                    if m.type == "error" else None)
            page.on("pageerror", lambda e: pe.append(str(e)[:300]))

            # 1) known CARD + placeholder avatar --------------------------------
            log_mark = len(log_path.read_text(errors="replace"))
            load_page(page, results["known_url"], ce, pe, "known CARD")
            known = {"console_errors": list(ce), "page_errors": list(pe),
                     "page_ready": page.locator("#status").inner_text()}
            t0 = time.time()
            page.locator("#callBtn").click(timeout=15000)
            connected = False
            while time.time() - t0 < 40:
                st = page.locator("#status").inner_text()
                if "Connected" in st:
                    connected = True
                    break
                if "Failed" in st or "No answer" in st:
                    break
                time.sleep(0.5)
            known["connected"] = connected
            known["status_after_connect"] = page.locator("#status").inner_text()
            known["connected_in_s"] = round(time.time() - t0, 2)
            log_progress(f"known call connected={connected} in {known['connected_in_s']}s")
            if connected:
                tap = None
                for _ in range(20):
                    tap = page.evaluate(TAP_JS)
                    if tap:
                        break
                    time.sleep(0.5)
                known["audio_tap"] = tap
                av0 = None
                deadline = time.time() + 20
                while time.time() < deadline:
                    av0 = page.evaluate(AVATAR_JS)
                    if (av0.get("visible") and av0.get("videoWidth", 0) > 0
                            and (av0.get("sample") or {}).get("nonblack", 0) > 500):
                        break
                    time.sleep(0.5)
                time.sleep(2.0)
                av1 = page.evaluate(AVATAR_JS)
                known["avatar_first"] = av0
                known["avatar_after"] = av1
                if shots:
                    shot = shots / "known-card-avatar.png"
                    page.screenshot(path=str(shot), full_page=True)
                    known["screenshot"] = str(shot)
                    results["screenshots"]["known-card-avatar"] = str(shot)

                # Let the spoken question be segmented, transcribed and
                # answered. Wait for the endpoint log rather than a magic sleep.
                reply_deadline = time.time() + max(10, args.reply_timeout)
                min_until = time.time() + max(0, args.listen_seconds)
                heard = says = False
                reply_mark_ms = None
                while time.time() < reply_deadline:
                    text = log_path.read_text(errors="replace")[log_mark:]
                    heard = " heard: " in text
                    says = " says: " in text
                    if says and reply_mark_ms is None:
                        reply_mark_ms = page.evaluate("() => Date.now()")
                    if heard and says and time.time() >= min_until:
                        break
                    time.sleep(1.0)
                log_progress(f"transcript heard={heard} reply says={says}")
                # Wait for the synthesized reply to actually reach the caller
                # audio stream and the browser's analyser (TTS + RTP + decode).
                reply_audio_loud = 0
                audio_deadline = time.time() + 45
                while time.time() < audio_deadline and reply_mark_ms is not None:
                    samples_now = page.evaluate("() => window.__rms || []")
                    reply_audio_loud = sum(
                        1 for s in samples_now
                        if s.get("t", 0) >= reply_mark_ms and s.get("rms", 0) > 0.03)
                    if reply_audio_loud >= 3:
                        break
                    time.sleep(0.5)
                known["reply_audio_loud_samples"] = reply_audio_loud
                # Give RTP playback + avatar amplitude a moment to settle.
                time.sleep(1.0)
                av_speak = page.evaluate(AVATAR_JS)
                known["avatar_during_reply"] = av_speak
                if shots:
                    shot = shots / "known-card-speaking.png"
                    page.screenshot(path=str(shot), full_page=True)
                    known["speaking_screenshot"] = str(shot)
                    results["screenshots"]["known-card-speaking"] = str(shot)
                samples = page.evaluate("() => window.__rms || []")
                known["rms"] = rms_summary(samples)
                known["heard"] = bool(known["rms"]["loud"] > 0)
                page.evaluate("() => document.getElementById('callBtn').click()")
                for _ in range(16):
                    if page.locator("#status").inner_text() == "Call ended":
                        break
                    time.sleep(0.25)
                time.sleep(0.5)
                known["status_after_hangup"] = page.locator("#status").inner_text()
                known["hangup_clean"] = known["status_after_hangup"] == "Call ended"
                known["tile_hidden_after_hangup"] = page.evaluate(
                    "() => document.getElementById('avatarTile').hidden")
            else:
                known["final_status"] = page.locator("#status").inner_text()
            known["console_errors"] = list(ce)
            known["page_errors"] = list(pe)
            new_log = log_path.read_text(errors="replace")[log_mark:]
            lines = new_log.splitlines()
            known["greets_lines"] = [l for l in lines if " greets: " in l]
            known["greeting_grounded"] = any("Santino's Pizza" in l
                                             for l in known["greets_lines"])
            known["greeting_logged"] = bool(known["greets_lines"])
            known["heard_lines"] = [l for l in lines if " heard: " in l]
            known["says_lines"] = [l for l in lines if " says: " in l]
            known["endpoint_tracebacks"] = sum(1 for l in lines if "Traceback" in l)
            results["scenarios"]["known_card"] = known
            log_progress("known scenario finished")

            # 2) missing npub ----------------------------------------------------
            load_page(page, base, ce, pe, "missing npub")
            missing = {"status": page.locator("#status").inner_text(),
                       "button_disabled": page.locator("#callBtn").is_disabled(),
                       "console_errors": list(ce), "page_errors": list(pe)}
            if shots:
                shot = shots / "missing-npub.png"
                page.screenshot(path=str(shot), full_page=True)
                missing["screenshot"] = str(shot)
                results["screenshots"]["missing-npub"] = str(shot)
            results["scenarios"]["missing_npub"] = missing
            log_progress(f"missing npub: {missing['status']}")

            # 3) invalid npub ----------------------------------------------------
            load_page(page, f"{base}?npub=not-an-npub", ce, pe, "invalid npub")
            invalid = {"status": page.locator("#status").inner_text(),
                       "button_disabled": page.locator("#callBtn").is_disabled(),
                       "console_errors": list(ce), "page_errors": list(pe)}
            if shots:
                shot = shots / "invalid-npub.png"
                page.screenshot(path=str(shot), full_page=True)
                invalid["screenshot"] = str(shot)
                results["screenshots"]["invalid-npub"] = str(shot)
            results["scenarios"]["invalid_npub"] = invalid
            log_progress(f"invalid npub: {invalid['status']}")

            # 4) unknown valid npub -> ring timeout fails closed -----------------
            load_page(page, f"{base}?npub={bad_npub}&relay={args.relay}", ce, pe,
                      "unknown npub")
            t0 = time.time()
            unknown_mark = len(log_path.read_text(errors="replace"))
            page.evaluate("() => document.getElementById('callBtn').click()")
            final = ""
            while time.time() - t0 < 35:
                final = page.locator("#status").inner_text()
                if "No answer" in final or "Failed" in final:
                    break
                time.sleep(0.5)
            unknown = {"status": final,
                       "button_text": page.locator("#callBtn").inner_text(),
                       "button_disabled": page.locator("#callBtn").is_disabled(),
                       "waited_s": round(time.time() - t0, 2),
                       "console_errors": list(ce), "page_errors": list(pe),
                       "endpoint_offers_logged": sum(
                           1 for l in log_path.read_text(errors="replace")[unknown_mark:].splitlines()
                           if "signal offer" in l)}
            if shots:
                shot = shots / "unknown-npub.png"
                page.screenshot(path=str(shot), full_page=True)
                unknown["screenshot"] = str(shot)
                results["screenshots"]["unknown-npub"] = str(shot)
            results["scenarios"]["unknown_npub"] = unknown
            log_progress(f"unknown npub: {unknown['status']} after {unknown['waited_s']}s")

            ctx.close()

        known = results["scenarios"]["known_card"]
        a0 = known.get("avatar_first") or {}
        a1 = known.get("avatar_after") or {}
        a2 = known.get("avatar_during_reply") or {}
        avatar_ok = (
            known.get("connected") and known.get("heard")
            and known.get("hangup_clean") and known.get("tile_hidden_after_hangup")
            and a1.get("visible") and a1.get("badge_visible")
            and a1.get("badge_text") == "AI"
            and a1.get("videoWidth", 0) > 0
            and (a1.get("sample") or {}).get("nonblack", 0) > 500
            and (a1.get("sample") or {}).get("yellow", 0) > 0
            and a1.get("currentTime", 0) > a0.get("currentTime", 0)
            and (a1.get("sample") or {}).get("checksum") != (a0.get("sample") or {}).get("checksum")
        )
        talk_ok = (
            known.get("greeting_grounded")
            and known.get("heard_lines") and known.get("says_lines")
            and known.get("heard") and known.get("reply_audio_loud_samples", 0) >= 3
            and known.get("endpoint_tracebacks") == 0
            and (a2.get("sample") or {}).get("nonblack", 0) > 500
        )
        fail_closed_ok = (
            results["scenarios"]["missing_npub"]["status"] == "Missing ?npub= in URL"
            and results["scenarios"]["missing_npub"]["button_disabled"]
            and results["scenarios"]["invalid_npub"]["status"] == "Invalid ?npub= in URL"
            and results["scenarios"]["invalid_npub"]["button_disabled"]
            and results["scenarios"]["unknown_npub"]["status"].startswith("No answer")
            and results["scenarios"]["unknown_npub"]["button_text"] == "📞 Call"
            and results["scenarios"]["unknown_npub"]["endpoint_offers_logged"] == 0
        )
        results["avatar_ok"] = bool(avatar_ok)
        results["talk_ok"] = bool(talk_ok)
        results["fail_closed_ok"] = bool(fail_closed_ok)
        results["greeting_logged"] = known.get("greeting_logged", False)
        results["greeting_grounded"] = known.get("greeting_grounded", False)
        results["ok"] = bool(avatar_ok and talk_ok and fail_closed_ok)
    except Exception as exc:
        results["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        log_progress("cleaning up")
        for closeable in (browser, http, proc):
            if closeable is None:
                continue
            try:
                if closeable is browser:
                    closeable.close()
                elif closeable is http:
                    closeable.shutdown()
                    closeable.server_close()
                else:
                    closeable.terminate()
                    closeable.wait(timeout=10)
            except Exception:
                try:
                    closeable.kill()
                except Exception:
                    pass
        try:
            if logf:
                logf.close()
        except Exception:
            pass
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(results, indent=1))
    print(json.dumps(results, indent=1))
    print("CALLER_PROOF", "PASS" if results.get("ok") else "FAIL")
    return 0 if results.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
