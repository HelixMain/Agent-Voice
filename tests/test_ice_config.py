"""ICE server configurability (round-2 live-call caveat) + Piper voice
resolution fallback. No network: the local TURN-creds lookup is stubbed."""
from pathlib import Path

import pytest

pytest.importorskip("aiortc")

from agent_voice import endpoint as ep  # noqa: E402
from agent_voice import tts  # noqa: E402


def _urls(servers):
    out = []
    for s in servers:
        out.extend(s.urls if isinstance(s.urls, (list, tuple)) else [s.urls])
    return out


def test_ice_servers_default_is_public_stun(monkeypatch):
    monkeypatch.setattr(ep, "_local_turn_server", lambda: None)
    monkeypatch.delenv(ep.ICE_SERVERS_ENV, raising=False)
    assert _urls(ep._ice_servers()) == ["stun:stun.l.google.com:19302"]


def test_ice_servers_env_override(monkeypatch):
    monkeypatch.setattr(ep, "_local_turn_server", lambda: None)
    monkeypatch.setenv(ep.ICE_SERVERS_ENV, "stun:a.example:3478, stun:b.example:3478")
    assert _urls(ep._ice_servers()) == ["stun:a.example:3478", "stun:b.example:3478"]


def test_ice_servers_none_disables_env_list(monkeypatch):
    monkeypatch.setattr(ep, "_local_turn_server", lambda: None)
    monkeypatch.setenv(ep.ICE_SERVERS_ENV, "none")
    assert ep._ice_servers() == []


def test_ice_servers_prepends_local_turn(monkeypatch):
    from aiortc import RTCIceServer
    turn = RTCIceServer(urls="turn:127.0.0.1:3478", username="u", credential="c")
    monkeypatch.setattr(ep, "_local_turn_server", lambda: turn)
    monkeypatch.delenv(ep.ICE_SERVERS_ENV, raising=False)
    servers = ep._ice_servers()
    assert servers[0] is turn
    assert _urls(servers)[1:] == ["stun:stun.l.google.com:19302"]


def test_resolve_piper_voice_env_wins(monkeypatch):
    monkeypatch.setenv("AGENT_VOICE_PIPER_VOICE", "/tmp/custom.onnx")
    assert tts._resolve_piper_voice() == "/tmp/custom.onnx"


def test_resolve_piper_voice_bundled_fallback(monkeypatch):
    monkeypatch.delenv("AGENT_VOICE_PIPER_VOICE", raising=False)
    monkeypatch.setattr(tts, "DEFAULT_PIPER_VOICE", "/nonexistent/live-host.onnx")
    resolved = tts._resolve_piper_voice()
    assert resolved.endswith("voices/en_US-lessac-medium.onnx")
    assert Path(resolved).exists()
