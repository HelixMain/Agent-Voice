"""Self-hosted 3D talking avatar contract for the NostLink caller page.

The QR caller page embeds the browser-only MIT Talking Avatar library
(interviewflowai/talking-avatar 0.3.2) as a vendored subset served from the
same static origin. These checks pin the honest contract:

* the page wires the remote WebRTC audio stream into the avatar and pauses
  the duplicate <audio> element only after the avatar takes playback;
* the AI label stays visible and a fallback path keeps the existing orb /
  server placeholder when WebGL 2 or an asset is unavailable;
* assets are self-hosted (no jsDelivr or avatars.talking-avatar.dev), and the
  MIT / Microsoft Rocketbox / three.js notices travel with the vendor files;
* the canonical auto=1 QR link and CARD/action/tool surfaces are untouched.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PAGE = REPO / "caller" / "index.html"
VENDOR = REPO / "caller" / "vendor" / "talking-avatar"

EXPECTED = {
    "talking-avatar.bundle.js": (914646, "327233ddd1771296bac6367b0f91451d47a397a0b917b66e877602a6aee4238a"),
    "viseme-model.bin": (1040276, "f1cdf2b76b9f2da8730b1d3e47d7e05a2b79c9b92d00dd00c595d64e471f419c"),
    "female.glb": (821360, "0698f2d091c25d6d78135447024b41770556348bb19b88f14aecac44d1e67165"),
}


def test_vendored_talking_avatar_assets_are_self_hosted_and_licensed():
    assert VENDOR.is_dir()
    for name, (size, digest) in EXPECTED.items():
        path = VENDOR / name
        assert path.is_file(), name
        data = path.read_bytes()
        assert len(data) == size, (name, len(data))
        assert hashlib.sha256(data).hexdigest() == digest, name
    licenses = {
        "LICENSE": "Copyright (c) 2026 InterviewFlowAI",
        "LICENSE-avatars": "Copyright (c) 2020 Microsoft",
        "LICENSE-three": "three.js authors",
    }
    for name, marker in licenses.items():
        text = (VENDOR / name).read_text(encoding="utf-8")
        assert "MIT License" in text or "MIT" in text.splitlines()[0], name
        assert marker in text, (name, marker)
    readme = (VENDOR / "README.md").read_text(encoding="utf-8")
    assert "489c0b820b15498d2a0084ed477d11a5aadb8cd0" in readme
    assert "MIT" in readme and "Rocketbox" in readme


def test_caller_uses_talking_avatar_without_external_avatar_assets():
    html = PAGE.read_text(encoding="utf-8")
    # Self-hosted 3D layer and its mount point.
    assert 'id="avatar3d"' in html
    assert "has-avatar3d" in html
    assert "./vendor/talking-avatar/" in html
    assert "viseme-model.bin" in html and "female.glb" in html
    assert "talking-avatar.bundle.js" in html
    # No runtime use of upstream CDN defaults: URLs are built from the local base.
    assert "cdn.jsdelivr.net/npm/@interviewflowai" not in html
    assert "avatars.talking-avatar.dev" not in html
    # Remote WebRTC audio is routed through one helper, not played twice.
    assert "function routeRemoteAudio(stream)" in html
    assert "routeRemoteAudio(e.streams[0])" in html
    assert "attachStream(stream)" in html
    assert "remoteAudioViaAvatar = true" in html
    assert "remoteAudio.pause()" in html
    # Honest fallback + AI disclosure stay in place.
    assert "WebGL 2 is unavailable" in html
    assert "placeholder-fallback" in html
    assert "fallbackFromTalkingAvatar" in html
    assert "playRemoteAudioFallback" in html
    assert 'aria-label="AI avatar"' in html and ">AI</span>" in html
    assert "AI avatar · Speaking" in html and "AI avatar · Listening" in html and "AI avatar · Thinking" in html
    # Existing call behavior preserved: Gemini Live QR lane is server-side,
    # auto-call canonical link keeps auto=1, tools/route/end-call intact.
    assert "https://caller.helixmain.duckdns.org/?npub=npub1c3pm7warxh556ljg8lxvylj3gn3lgeransv3w8vk6vwkmp5lcchqczgar9&name=NostLink&auto=1" in html
    assert "handleAgentAction" in html and "end_call" in html
    assert "createDataChannel('transcript')" in html
    assert "Cartesia" not in html and "cartesia" not in html
