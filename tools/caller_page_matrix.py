#!/usr/bin/env python3
"""Browser-compatibility matrix for the SHIPPED caller page (caller/index.html).

§7A follow-up to tools/browser_matrix.py (media harness vs aiortc answerer):
here each engine loads the real shipped page, clicks Call, and places a real
call through a public relay to a real VoiceEndpoint subprocess. Per engine we
report, honestly and separately: page ready, microphone acquired, connected,
remote audio actually heard (in-page RMS on the received stream + element
clock), a spoken reply (endpoint STT transcript inside that engine's time
window), clean hangup, and console/page errors. An engine that cannot launch
is recorded as unavailable with the launcher's own error - never faked.

Usage:
    AGENT_VOICE_PYTHON=/path/to/venv/bin/python \\
    PLAYWRIGHT_BROWSERS_PATH=/path/to/browsers \\
    python tools/caller_page_matrix.py [--engines chromium,firefox,webkit] \\
        [--relay wss://nos.lol] [--mic-file /path/to/spoken.wav] \\
        [--json-out result.json]

The endpoint runs with the documented local path (backend=echo, card
fixture, invite gate in its current default state). Chromium can be fed a
real spoken phrase via --use-file-for-fake-audio-capture; Firefox's fake
microphone cannot play a file, so its spoken-reply leg is expected to be
unproven and is reported as such. Exit 0 only if every *available* engine
connected and heard the greeting; spoken-reply coverage is reported per
engine, not hidden inside the exit code.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_RELAY = "wss://nos.lol,wss://relay.primal.net,wss://relay.damus.io"
PORT = 18765

FIREFOX_PREFS = {
    "media.navigator.streams.fake": True,
    "media.navigator.permission.disabled": True,
    "media.autoplay.default": 0,
    "media.autoplay.blocking_policy": 0,
    "media.peerconnection.ice.obfuscate_host_addresses": False,
    "media.peerconnection.ice.loopback": True,
    "media.peerconnection.ice.link_local": True,
}

TAP_JS = """() => {
  const el = document.getElementById('remoteAudio');
  if (!el.srcObject) return null;
  const tracks = el.srcObject.getAudioTracks();
  if (!tracks.length) return null;
  let ctx = window.__avctx || (window.__avctx = new AudioContext());
  const src = ctx.createMediaStreamSource(el.srcObject);
  const an = ctx.createAnalyser(); an.fftSize = 2048;
  src.connect(an);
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


def start_endpoint(py: str, state: Path, relay: str, log_path: Path):
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": "src",
        "AGENT_VOICE_STATE": str(state),
        "AGENT_VOICE_RELAYS": relay,
        "AGENT_VOICE_CARD": "tests/fixtures/card-0.2-santino.md",
        "AGENT_VOICE_BACKEND": "echo",
    })
    for k in ("AGENT_VOICE_SECKEY", "AGENT_VOICE_HTTP_PORT",
              "AGENT_VOICE_REQUIRE_INVITE", "AGENT_VOICE_VIDEO"):
        env.pop(k, None)
    logf = open(log_path, "wb")
    proc = subprocess.Popen([py, "-m", "agent_voice"], cwd=REPO, env=env,
                            stdout=logf, stderr=subprocess.STDOUT)
    deadline = time.time() + 180
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"endpoint exited {proc.returncode}: {log_path.read_text(errors='replace')[-1000:]}")
        if "VoiceEndpoint live as" in log_path.read_text(errors="replace"):
            break
        time.sleep(1)
    else:
        raise RuntimeError("endpoint never reached live state")
    # the log line truncates the npub; derive the full one from state
    sk_hex = (state / "seckey").read_text().strip()
    out = subprocess.run(
        [py, "-c",
         "import sys; sys.path.insert(0,'src'); from agent_phone import Identity;"
         "print(Identity(bytes.fromhex(sys.argv[1])).npub)", sk_hex],
        cwd=REPO, capture_output=True, text=True, timeout=60)
    npub = [l.strip() for l in out.stdout.splitlines() if l.strip().startswith("npub1")]
    if not npub:
        raise RuntimeError(f"could not derive npub: {out.stderr[-500:]}")
    return proc, logf, npub[0]


def rms_summary(samples):
    if not samples:
        return {"samples": 0, "loud": 0, "max_rms": 0.0, "bursts": 0,
                "clock_advance_s": 0.0}
    loud = [s for s in samples if s["rms"] > 0.03]
    bursts = 0
    prev = None
    for s in loud:
        if prev is None or s["t"] - prev > 2500:
            bursts += 1
        prev = s["t"]
    cts = [s["ct"] for s in samples if isinstance(s.get("ct"), (int, float))]
    return {"samples": len(samples), "loud": len(loud),
            "max_rms": round(max((s["rms"] for s in samples), default=0.0), 4),
            "bursts": bursts,
            "clock_advance_s": round(max(cts) - min(cts), 2) if len(cts) > 1 else 0.0}


def run_engine(pw, name, url, mic_file, log_path, listen_s=40):
    out = {"engine": name, "available": True, "page_ready": None, "mic": None,
           "connected": False, "heard": None, "hangup_clean": False,
           "console_errors": [], "page_errors": [], "tap": None}
    t0 = time.time()
    log_mark = len(log_path.read_text(errors="replace")) if log_path.exists() else 0
    launcher = {"chromium": pw.chromium, "firefox": pw.firefox,
                "webkit": pw.webkit}[name]
    try:
        if name == "chromium":
            args = ["--use-fake-device-for-media-stream",
                    "--use-fake-ui-for-media-stream",
                    "--autoplay-policy=no-user-gesture-required"]
            if mic_file:
                args.append(f"--use-file-for-fake-audio-capture={mic_file}")
            browser = launcher.launch(args=args)
            ctx = browser.new_context(permissions=["microphone"])
        elif name == "firefox":
            browser = launcher.launch(firefox_user_prefs=FIREFOX_PREFS)
            ctx = browser.new_context()
        else:
            browser = launcher.launch()
            ctx = browser.new_context()
    except Exception as e:
        out["available"] = False
        out["launch_error"] = str(e).splitlines()[0][:300]
        return out
    try:
        page = ctx.new_page()
        page.on("console", lambda m: out["console_errors"].append(m.text[:200])
                if m.type == "error" else None)
        page.on("pageerror", lambda e: out["page_errors"].append(str(e)[:200]))
        page.goto(url, wait_until="networkidle", timeout=60000)
        out["page_ready"] = page.locator("#status").inner_text()
        page.click("#callBtn")
        tap_at = None
        while time.time() - t0 < listen_s + 60:
            st = page.locator("#status").inner_text()
            if "Connected" in st:
                out["connected"] = True
                out["mic"] = "acquired (call placed with mic stream)"
                if tap_at is None:
                    tap = page.evaluate(TAP_JS)
                    if tap:
                        out["tap"] = tap
                        tap_at = time.time()
                elif time.time() - tap_at > listen_s:
                    break
            elif "Microphone" in st or "Failed" in st:
                out["mic"] = st
                break
            time.sleep(1)
        if out["connected"]:
            samples = page.evaluate("() => window.__rms || []")
            out["rms"] = rms_summary(samples)
            out["heard"] = bool(out["rms"]["loud"] > 0)
            page.click("#callBtn")
            time.sleep(3)
            out["status_after_hangup"] = page.locator("#status").inner_text()
            out["hangup_clean"] = out["status_after_hangup"] == "Call ended"
        else:
            out["final_status"] = page.locator("#status").inner_text()
    except Exception as e:
        out["errors"] = [str(e).splitlines()[0][:300]]
    finally:
        try:
            browser.close()
        except Exception:
            pass
    new_log = log_path.read_text(errors="replace")[log_mark:]
    heard = [l for l in new_log.splitlines() if " heard: " in l]
    says = [l for l in new_log.splitlines() if " says: " in l]
    out["endpoint_heard_count"] = len(heard)
    out["endpoint_says_count"] = len(says)
    out["endpoint_heard_sample"] = heard[0].split("heard: ", 1)[-1][:160] if heard else None
    out["spoken_reply"] = bool(heard and says)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--engines", default="chromium,firefox,webkit")
    ap.add_argument("--relay", default=DEFAULT_RELAY)
    ap.add_argument("--mic-file", default=os.environ.get("AGENT_VOICE_MIC_WAV", ""))
    ap.add_argument("--endpoint-python",
                    default=os.environ.get("AGENT_VOICE_PYTHON", sys.executable))
    ap.add_argument("--state-dir", default="/tmp/agent-voice-matrix-state")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--listen-seconds", type=int, default=40)
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    work = Path("/tmp/agent-voice-matrix")
    work.mkdir(exist_ok=True)
    state = Path(args.state_dir)
    log_path = work / "endpoint.log"
    proc, logf, npub = start_endpoint(args.endpoint_python, state, args.relay, log_path)
    print(f"endpoint live {npub} via {args.relay}", flush=True)
    time.sleep(2)
    http = subprocess.Popen([sys.executable, "-m", "http.server", str(PORT),
                             "--bind", "127.0.0.1"], cwd=REPO,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1)
    results = {"relay": args.relay, "npub": npub,
               "endpoint_python": args.endpoint_python, "engines": {}}
    try:
        url = (f"http://127.0.0.1:{PORT}/caller/index.html"
               f"?npub={npub}&relay={args.relay}")
        with sync_playwright() as pw:
            for name in args.engines.split(","):
                name = name.strip()
                if not name:
                    continue
                print(f"--- {name} ---", flush=True)
                r = run_engine(pw, name, url, args.mic_file, log_path,
                               listen_s=args.listen_seconds)
                results["engines"][name] = r
                print(json.dumps(r, indent=1, default=str), flush=True)
    finally:
        http.terminate()
        logtxt = log_path.read_text(errors="replace")
        results["endpoint_tracebacks"] = logtxt.count("Traceback")
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        logf.close()
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(results, indent=1, default=str))
    ok = all((not r["available"]) or (r["connected"] and r["heard"])
             for r in results["engines"].values())
    print("MATRIX_VERDICT", "PASS" if ok else "FAIL")
    print("RESULT_JSON", json.dumps(results, default=str)[:400])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
