"""P0-1 routing: endpoint routes by AUTHENTICATED inner sender
(parse_signal_verified), never the outer gift-wrap pubkey.

Covers proper 3-layer NIP-17, legacy one-layer (migration window),
wrong-sender rejection for ICE/HANGUP, unknown-call fail-closed, and
no-verified-parser fail-closed.
"""
import json
import secrets

import pytest

pytest.importorskip("agent_phone")
pytest.importorskip("aiortc")

from agent_phone import Identity, build_hangup, build_ice, build_offer  # noqa: E402
from agent_phone.signaling import build_signal_wrap  # noqa: E402

import agent_voice.endpoint as ep_mod  # noqa: E402
from agent_voice.endpoint import VoiceEndpoint, _legacy_onelayer_authorized  # noqa: E402

CALL_ID = "0123456789abcdef"


def _endpoint():
    callee = Identity(secrets.token_bytes(32))
    ep = VoiceEndpoint(callee, [], card={"id": "x"}, agent_backend="echo")
    calls = {"offer": [], "ice": [], "close": []}

    async def fake_answer(sig, caller_pubkey, sender_hex=""):
        calls["offer"].append((sig, caller_pubkey))

    async def fake_ice(sig):
        calls["ice"].append(sig)

    async def fake_close(call_id, reason=""):
        calls["close"].append(call_id)

    ep._answer_offer = fake_answer
    ep._add_ice = fake_ice
    ep._close_call = fake_close
    return ep, callee, calls


def _pub(idt: Identity) -> bytes:
    return bytes.fromhex(idt.pubkey_hex)


async def test_threelayer_offer_routes_to_seal_sender_not_outer_key(monkeypatch):
    monkeypatch.delenv("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", raising=False)
    ep, callee, calls = _endpoint()
    caller = Identity(secrets.token_bytes(32))
    ev = build_offer(caller, _pub(callee), "v=0 o=- 1 1 IN IP4 127.0.0.1", CALL_ID)
    assert ev["pubkey"] != caller.pubkey_hex  # throwaway outer wrap key
    await ep._handle_event(ev)
    assert len(calls["offer"]) == 1
    _, caller_pubkey = calls["offer"][0]
    assert caller_pubkey == _pub(caller)  # authenticated seal sender
    assert caller_pubkey.hex() != ev["pubkey"]
    assert ep.callers[ CALL_ID] == caller.pubkey_hex


async def test_threelayer_ice_and_hangup_bound_to_offer_sender(monkeypatch):
    monkeypatch.delenv("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", raising=False)
    ep, callee, calls = _endpoint()
    caller = Identity(secrets.token_bytes(32))
    stranger = Identity(secrets.token_bytes(32))
    await ep._handle_event(
        build_offer(caller, _pub(callee), "v=0", CALL_ID))
    cand = {"candidate": "candidate:1 1 udp 1 127.0.0.1 9 typ host",
            "sdpMid": "0", "sdpMLineIndex": 0}
    # Same verified sender: accepted.
    await ep._handle_event(build_ice(caller, _pub(callee), CALL_ID, cand))
    assert len(calls["ice"]) == 1
    # Wrong sender (validly wrapped, different identity): dropped.
    await ep._handle_event(build_ice(stranger, _pub(callee), CALL_ID, cand))
    assert len(calls["ice"]) == 1
    await ep._handle_event(build_hangup(stranger, _pub(callee), CALL_ID, "evil"))
    assert calls["close"] == []
    # Right sender hangup: accepted.
    await ep._handle_event(build_hangup(caller, _pub(callee), CALL_ID, "bye"))
    assert calls["close"] == [CALL_ID]


async def test_signal_for_unknown_call_dropped_fail_closed(monkeypatch):
    monkeypatch.delenv("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", raising=False)
    ep, callee, calls = _endpoint()
    caller = Identity(secrets.token_bytes(32))
    cand = {"candidate": "candidate:1 1 udp 1 127.0.0.1 9 typ host",
            "sdpMid": "0", "sdpMLineIndex": 0}
    await ep._handle_event(build_ice(caller, _pub(callee), CALL_ID, cand))
    assert calls["ice"] == []  # no verified offer bound this caller


def _legacy_offer(sender: Identity, callee: Identity) -> dict:
    payload = json.dumps({"type": "offer", "call_id": CALL_ID, "sdp": "v=0 legacy"})
    return build_signal_wrap(sender, _pub(callee), payload)


async def test_legacy_onelayer_accepted_in_migration_window(monkeypatch):
    monkeypatch.delenv("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", raising=False)
    ep, callee, calls = _endpoint()
    caller = Identity(secrets.token_bytes(32))
    ev = _legacy_offer(caller, callee)
    assert ev["pubkey"] == caller.pubkey_hex  # legacy: wrap signer IS sender
    await ep._handle_event(ev)
    assert len(calls["offer"]) == 1
    assert calls["offer"][0][1] == _pub(caller)


async def test_legacy_onelayer_rejected_when_disabled_or_invalid(monkeypatch):
    ep, callee, calls = _endpoint()
    caller = Identity(secrets.token_bytes(32))
    ev = _legacy_offer(caller, callee)
    monkeypatch.setenv("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", "0")
    await ep._handle_event(ev)
    assert calls["offer"] == []
    monkeypatch.setenv("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", "maybe")
    await ep._handle_event(ev)
    assert calls["offer"] == []  # invalid value fails closed


async def test_duplicate_offer_from_wrong_sender_dropped(monkeypatch):
    monkeypatch.delenv("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", raising=False)
    ep, callee, calls = _endpoint()
    caller = Identity(secrets.token_bytes(32))
    stranger = Identity(secrets.token_bytes(32))
    await ep._handle_event(build_offer(caller, _pub(callee), "v=0", CALL_ID))
    await ep._handle_event(build_offer(stranger, _pub(callee), "v=0", CALL_ID))
    assert len(calls["offer"]) == 1  # second (wrong-sender) offer dropped


async def test_no_verified_parser_fails_closed(monkeypatch):
    ep, callee, calls = _endpoint()
    caller = Identity(secrets.token_bytes(32))
    ev = build_offer(caller, _pub(callee), "v=0", CALL_ID)
    monkeypatch.setattr(ep_mod, "HAS_VERIFIED_PARSER", False)
    await ep._handle_event(ev)
    assert calls["offer"] == []  # never falls back to outer pubkey


def test_legacy_authorization_parsing(monkeypatch):
    monkeypatch.delenv("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", raising=False)
    assert _legacy_onelayer_authorized() is True  # migration window (pre phase-out)
    monkeypatch.setenv("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", "1")
    assert _legacy_onelayer_authorized() is True
    monkeypatch.setenv("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", "false")
    assert _legacy_onelayer_authorized() is False
    monkeypatch.setenv("AGENT_VOICE_ALLOW_LEGACY_ONELAYER", "bogus")
    assert _legacy_onelayer_authorized() is False
