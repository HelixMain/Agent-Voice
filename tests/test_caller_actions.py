"""CARD-bounded agent navigation/end-call actions for the QR caller."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agent_voice.caller_actions import (
    action_system_hint,
    resolve_available_targets,
    tool_declarations,
)
from agent_voice.gemini_live import GeminiLiveConfig, GeminiLiveSession

CARD = {
    "id": "dna_nostlink_v1",
    "identity": {
        "name": "NostLink",
        "website": "https://example.test/nostlink",
        "email": "owner@example.test",
    },
    "offerings": [{"name": "Lean", "price": 299}],
}


def test_targets_only_confirmed_card_destinations():
    targets = resolve_available_targets(CARD)
    assert set(targets) == {"website", "menu", "contact"}
    assert "booking" not in targets  # never invented when CARD has no booking URL
    assert targets["website"]["url"] == "https://example.test/nostlink"
    assert targets["menu"]["url"] == "#plans"
    assert targets["contact"]["url"] == "mailto:owner@example.test"


def test_booking_and_unsafe_urls():
    card = {
        "id": "x",
        "identity": {
            "name": "Shop",
            "website": "javascript:alert(1)",
            "booking_url": "https://book.example.test/shop",
            "email": "bad email",
        },
    }
    targets = resolve_available_targets(card)
    assert "website" not in targets and "contact" not in targets
    assert targets["booking"]["url"] == "https://book.example.test/shop"


def test_declarations_and_hint_are_bounded_to_available_targets():
    targets = resolve_available_targets(CARD)
    decls = tool_declarations(targets)
    by_name = {d["name"]: d for d in decls}
    nav_enum = by_name["navigate_caller"]["parameters"]["properties"]["target"]["enum"]
    assert set(nav_enum) == {"website", "menu", "contact"}
    assert "booking" not in nav_enum
    hint = action_system_hint(targets)
    assert "booking" in hint.lower()
    assert "https://example.test/nostlink" in hint


def test_tool_call_routes_caller_and_validates_unknown_target():
    actions = []
    cfg = GeminiLiveConfig(
        api_key="test-key",
        model="gemini-3.8-live",
        voice="Kore",
        system_prompt="CARD",
        available_targets=resolve_available_targets(CARD),
        tool_declarations=tool_declarations(resolve_available_targets(CARD)),
    )
    sess = GeminiLiveSession(cfg, on_audio=lambda _: None,
                             on_tool_call=actions.append)
    sent = []
    sess._enqueue = lambda msg: sent.append(msg) or True

    sess._handle_tool_call({"functionCalls": [
        {"id": "c1", "name": "navigate_caller", "args": {"target": "menu"}},
        {"id": "c2", "name": "navigate_caller", "args": {"target": "booking"}},
        {"id": "c3", "name": "end_call", "args": {"route_to": "website"}},
    ]})

    assert [a["action"] for a in actions] == ["route", "end_call"]
    assert actions[0]["target"] == "menu" and actions[0]["url"] == "#plans"
    assert actions[1]["target"] == "website"
    assert actions[1]["url"] == "https://example.test/nostlink"
    responses = sent[-1]["toolResponse"]["functionResponses"]
    assert responses[0]["response"]["ok"] is True
    assert responses[1]["response"]["ok"] is False
    assert responses[2]["response"]["ending_call"] is True


def test_caller_page_has_auto_call_video_avatar_and_agent_route():
    repo = Path(__file__).resolve().parents[1]
    html = (repo / "caller" / "index.html").read_text()
    for expected in (
        "attemptAutoCall", "autoGate", "getUserMedia",
        "handleAgentAction", "safeActionUrl", "routePanel",
        "if (ev.type === 'action') handleAgentAction(ev);",
        "remoteVideo", "has-video", "AI avatar",
        "createDataChannel('transcript')",
    ):
        assert expected in html, expected
    assert "swibe.techgnosis@gmail.com" not in html
    assert "$299" not in html


@pytest.mark.asyncio
async def test_endpoint_agent_hangup_sends_terminal_hangup_signal():
    pytest.importorskip("agent_phone")
    import secrets
    from types import SimpleNamespace
    from agent_phone import Identity, SignalType
    from agent_phone.signaling import parse_signal_verified
    from agent_voice.endpoint import VoiceEndpoint

    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep = VoiceEndpoint(callee, [], card={"id": "hangup-test"})
    published = []
    closed = []

    async def capture(ev):
        published.append(ev)

    async def fake_close(call_id, reason=""):
        closed.append((call_id, reason))

    ep._publish = capture
    ep._close_call = fake_close
    record = SimpleNamespace(
        caller_pubkey=bytes.fromhex(caller.pubkey_hex), finished=False)
    await ep._end_call_by_agent("call-1", record, reason="agent ended call")
    assert closed == [("call-1", "agent ended call")]
    assert len(published) == 1
    sig = parse_signal_verified(published[0], caller).signal
    assert sig.type is SignalType.HANGUP
    assert sig.call_id == "call-1"
    assert sig.reason == "agent ended call"
