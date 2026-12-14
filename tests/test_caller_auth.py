"""§7A caller authentication on the signalling path.

Three layers, each tested here:

1. **Sender identity** — the gift wrap -> seal chain is verified with
   BIP-340 before anything else happens (`parse_signal_verified`). An
   envelope that fails is refused with no answer, no media object, and a
   counted refusal: there is nobody verified to reply to.
2. **Call/session binding** — the first verified offer owns the call id and
   the session record carries the caller's pubkey. Answer, ICE, hangup and
   resume from another pubkey are refused by code, never applied.
3. **CARD identity rule** — where the endpoint publishes a kind:0 binding
   for its acting_hash, a contradicting claim refuses calls before media.
   Verification is on by default; the off switch is loopback-only unless
   explicitly overridden.
"""
import asyncio
import json
import secrets

import pytest

pytest.importorskip("agent_phone")
pytest.importorskip("aiortc")

from agent_phone import Identity, SignalType, build_offer  # noqa: E402
from agent_phone.signaling import (Signal, build_gift_wrap, build_ice,  # noqa: E402
                                   build_signal_wrap, parse_signal_verified)
from aiortc import RTCPeerConnection  # noqa: E402

import agent_voice.card_binding as cb  # noqa: E402
import agent_voice.endpoint as ep_mod  # noqa: E402
from agent_voice import caller_auth as auth  # noqa: E402
from agent_voice.endpoint import VoiceEndpoint  # noqa: E402
from agent_voice.pipeline import QueueAudioTrack  # noqa: E402

CALL_1 = "1111111111111111"
CALL_2 = "2222222222222222"
CALL_3 = "3333333333333333"


def _pub(idt):
    return bytes.fromhex(idt.pubkey_hex)


def _endpoint(callee, **kw):
    ep = VoiceEndpoint(callee, [], card={"id": "auth-test"},
                       agent_backend="echo", **kw)
    published = []

    async def capture(ev):
        published.append(ev)

    ep._publish = capture
    return ep, published


async def _offer_sdp():
    pc = RTCPeerConnection()
    pc.addTrack(QueueAudioTrack())
    await pc.setLocalDescription(await pc.createOffer())
    return pc, pc.localDescription.sdp


def _signals(published, recipient, call_id=None):
    out = []
    for ev in published:
        try:
            sig = parse_signal_verified(ev, recipient).signal
        except Exception:
            continue
        if call_id is None or sig.call_id == call_id:
            out.append(sig)
    return out


def _refusals(published, recipient, call_id=None):
    return [s.reason for s in _signals(published, recipient, call_id)
            if s.type is SignalType.HANGUP and (s.reason or "").startswith(auth.REFUSAL_PREFIX)]


# --------------------------------------------------- identity rule (unit)

def test_verify_binding_default_on_and_explicit_off(monkeypatch):
    monkeypatch.delenv(auth.VERIFY_ENV, raising=False)
    assert auth.verify_binding_enabled() is True          # default on
    for off in ("0", "false", "no", "off", "OFF"):
        monkeypatch.setenv(auth.VERIFY_ENV, off)
        assert auth.verify_binding_enabled() is False, off
    for on in ("1", "true", "yes", "on"):
        monkeypatch.setenv(auth.VERIFY_ENV, on)
        assert auth.verify_binding_enabled() is True, on
    monkeypatch.setenv(auth.VERIFY_ENV, "maybe")           # typo never downgrades
    assert auth.verify_binding_enabled() is True


def test_off_switch_is_loopback_only(monkeypatch):
    monkeypatch.setenv(auth.VERIFY_ENV, "0")
    monkeypatch.delenv(auth.ALLOW_UNVERIFIED_ENV, raising=False)
    err = auth.off_switch_error(["wss://relay.primal.net"])
    assert err and auth.VERIFY_ENV in err
    assert auth.off_switch_error(["ws://127.0.0.1:7777"]) is None
    assert auth.off_switch_error(["ws://127.0.0.1:7777", "ws://localhost:7778"]) is None
    monkeypatch.setenv(auth.ALLOW_UNVERIFIED_ENV, "1")
    assert auth.off_switch_error(["wss://relay.primal.net"]) is None
    monkeypatch.setenv(auth.VERIFY_ENV, "1")
    assert auth.off_switch_error(["wss://relay.primal.net"]) is None


def test_verdict_matrix():
    # a published binding that contradicts the CARD is always fatal
    v = auth.verdict("mismatch", has_acting_hash=True)
    assert not v.allow and v.code == auth.BINDING_MISMATCH
    assert v.refusal_reason == "refused:binding_mismatch"
    # verified: allow
    assert auth.verdict("verified", True).rule == "binding_verified"
    # nothing published: callers still cryptographically verified per signal
    v = auth.verdict("absent", True)
    assert v.allow and v.rule == "nostr_only" and v.code == ""
    # required and unverifiable: refuse
    assert auth.verdict("absent", True, require_hash=True).code == auth.BINDING_UNKNOWN
    assert auth.verdict("unreachable", True, require_hash=True).code == auth.BINDING_UNKNOWN
    # no acting_hash on the card
    assert auth.verdict(None, False).rule == "nostr_only"
    assert auth.verdict(None, False, require_hash=True).code == auth.CARD_UNBOUND
    # operator turned verification off: recorded as such, not silent
    assert auth.verdict("mismatch", True, verify_enabled=False).rule == "binding_off"


def test_binding_state_distinguishes_absent_mismatch_and_verified(monkeypatch):
    """A contradicted claim and a missing claim are different findings."""
    from agent_phone import Identity
    idt = Identity(secrets.token_bytes(32))
    HASH = "a" * 64

    def ev(content, pubkey=None):
        return {"pubkey": pubkey or idt.pubkey_hex, "content": json.dumps(content)}

    async def fake_query(relay, authors, since, kinds=None):
        return state["events"]

    monkeypatch.setattr(cb.minipae, "query_authenticated", fake_query)

    state = {"events": []}
    assert asyncio.run(cb.binding_state(idt.pubkey_hex, HASH, ["wss://r"])) == "absent"
    # pre-contract carrier only: readable but weaker than a canonical record
    state["events"] = [ev({"agent_voice_binding": {"acting_hash": HASH}})]
    assert asyncio.run(cb.binding_state(idt.pubkey_hex, HASH, ["wss://r"])) == "legacy"
    assert asyncio.run(cb.verify_binding(idt.pubkey_hex, HASH, ["wss://r"])) is True
    state["events"] = [ev({"agent_voice_binding": {"acting_hash": "b" * 64}})]
    assert asyncio.run(cb.binding_state(idt.pubkey_hex, HASH, ["wss://r"])) == "mismatch"
    assert asyncio.run(cb.verify_binding(idt.pubkey_hex, HASH, ["wss://r"])) is False
    # someone else's kind:0 relayed by a sloppy relay is not our claim
    state["events"] = [ev({"agent_voice_binding": {"acting_hash": "b" * 64}},
                          pubkey="c" * 64)]
    assert asyncio.run(cb.binding_state(idt.pubkey_hex, HASH, ["wss://r"])) == "absent"

    async def boom(*a, **kw):
        raise RuntimeError("relay down")
    monkeypatch.setattr(cb.minipae, "query_authenticated", boom)
    assert asyncio.run(cb.binding_state(idt.pubkey_hex, HASH, ["wss://r"])) == "unreachable"


# ------------------------------------------- layer 1: unverifiable envelope

async def test_unverifiable_offer_gets_no_answer_and_no_media():
    callee = Identity(secrets.token_bytes(32))
    attacker = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    try:
        event = build_offer(attacker, _pub(callee), sdp, CALL_1)
        event = dict(event)
        event["sig"] = "00" * 64            # BIP-340 over the wrap fails
        await ep._handle_event(event)
        assert published == []              # nothing answered, nothing sent
        assert ep.peer_connections == {}
        assert ep.callers == {}             # no caller binding was created
        assert ep.refusal_counts[auth.UNVERIFIED_SENDER] == 1
    finally:
        await caller_pc.close()


async def test_wrap_for_someone_else_is_ignored():
    callee = Identity(secrets.token_bytes(32))
    other = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    try:
        # addressed to `other`, not to us: cannot be our call
        await ep._handle_event(build_offer(caller, _pub(other), sdp, CALL_2))
        assert published == [] and ep.peer_connections == {}
        assert ep.refusal_counts[auth.UNVERIFIED_SENDER] == 1
    finally:
        await caller_pc.close()


# --------------------------------------------- layer 2: call/session binding

async def test_ice_and_hangup_from_other_pubkey_are_refused():
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    stranger = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    try:
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
        assert CALL_1 in ep.peer_connections
        recorded = len(ep.turn_reports), dict(ep.refusal_counts)

        # ICE from a stranger: refused, and no candidate is handed to aiortc
        cand = {"candidate": "candidate:1 1 udp 2130706431 10.0.0.9 5000 typ host",
                "sdpMid": "0", "sdpMLineIndex": 0}
        await ep._handle_event(build_ice(stranger, _pub(callee), CALL_1, cand))
        assert auth.WRONG_SENDER in str(_refusals(published, stranger, CALL_1))
        assert CALL_1 in ep.peer_connections      # the real call is untouched

        # HANGUP from a stranger must not end someone else's call
        await ep._handle_event(build_hangup_for(stranger, callee, CALL_1))
        assert CALL_1 in ep.peer_connections
        assert ep.callers[CALL_1] == caller.pubkey_hex
        reasons = _refusals(published, stranger, CALL_1)
        assert sum(r == "refused:wrong_sender" for r in reasons) == 2
        assert ep.refusal_counts[auth.WRONG_SENDER] == 2
        assert (len(ep.turn_reports), dict(ep.refusal_counts))[0] == recorded[0]
    finally:
        await ep._close_call(CALL_1, reason="test")
        await caller_pc.close()


async def test_signal_for_unbound_call_is_refused():
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    await ep._handle_event(build_hangup_for(caller, callee, CALL_3))
    assert _refusals(published, caller, CALL_3) == ["refused:no_binding"]
    assert ep.refusal_counts[auth.NO_BINDING] == 1


async def test_ice_before_offer_is_counted_but_not_terminally_refused():
    """Trickle-ICE race (live browser proof, §7A): a browser starts
    gathering and emits ICE candidates the moment setLocalDescription
    returns, while its offer is still in flight to the relay. That ICE
    can legitimately reach the endpoint BEFORE the offer. It must be
    dropped and counted (no binding created, no candidate applied),
    but it must NOT draw a terminal `refused:no_binding` hangup: the
    caller page treats any refusal hangup as final and abandons a call
    whose offer is about to be answered. The same caller's offer right
    after must be answered normally.
    """
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    try:
        cand = {"candidate": "candidate:1 1 udp 2130706431 10.0.0.9 5000 typ host",
                "sdpMid": "0", "sdpMLineIndex": 0}
        await ep._handle_event(build_ice(caller, _pub(callee), CALL_3, cand))
        assert ep.refusal_counts[auth.NO_BINDING] == 1
        assert _refusals(published, caller, CALL_3) == []   # nothing sent back
        assert CALL_3 not in ep.peer_connections
        assert CALL_3 not in ep.callers
        # the offer that was already in flight is answered as usual
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_3))
        assert ep.callers[CALL_3] == caller.pubkey_hex
        assert len([s for s in _signals(published, caller, CALL_3)
                    if s.type is SignalType.ANSWER]) == 1
    finally:
        await ep._close_call(CALL_3, reason="test")
        await caller_pc.close()


async def test_second_offer_from_other_pubkey_cannot_steal_the_call():
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    hijacker = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    hijack_pc, hijack_sdp = await _offer_sdp()
    try:
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
        await ep._handle_event(build_offer(hijacker, _pub(callee), hijack_sdp, CALL_1))
        assert ep.callers[CALL_1] == caller.pubkey_hex
        assert _refusals(published, hijacker, CALL_1) == ["refused:wrong_sender"]
        # exactly one answer, and it went to the caller who opened the call
        assert len([s for s in _signals(published, caller, CALL_1)
                    if s.type is SignalType.ANSWER]) == 1
        assert [s for s in _signals(published, hijacker, CALL_1)
                if s.type is SignalType.ANSWER] == []
    finally:
        await ep._close_call(CALL_1, reason="test")
        await caller_pc.close()
        await hijack_pc.close()


async def test_session_record_carries_caller_identity():
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    try:
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
        sid = ep._call_session[CALL_1]
        record = ep.session_records[sid]
        assert record.caller_hex == caller.pubkey_hex
        assert record.caller_pubkey == _pub(caller)
        assert record.identity_rule == "nostr_only"   # card has no acting_hash
    finally:
        await ep._close_call(CALL_1, reason="test")
        await caller_pc.close()


async def test_resume_from_other_pubkey_is_refused_not_reassigned(monkeypatch):
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "5")
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    stranger = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    stranger_pc, stranger_sdp = await _offer_sdp()
    try:
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
        sid = ep._call_session[CALL_1]
        pc = ep.peer_connections[CALL_1]
        await pc.close()
        await ep._on_pc_state(CALL_1, "failed")
        for _ in range(40):
            if ep.session_records[sid].in_grace:
                break
            await asyncio.sleep(0.05)
        assert ep.session_records[sid].in_grace

        inner = Signal(SignalType.OFFER, CALL_2, sdp=stranger_sdp,
                       reason=f"{ep_mod.RESUME_PREFIX}{sid}").to_json()
        await ep._handle_event(build_gift_wrap(stranger, _pub(callee), inner))
        assert "refused:session_other_caller" in _refusals(published, stranger, CALL_2)
        holder = ep.session_records[sid]
        assert holder.caller_hex == caller.pubkey_hex   # not displaced
        assert holder.call_id == CALL_1
        # no answer and no media for the stranger: the only signal is the
        # refusal itself, and no session or peer connection was created
        assert [s for s in _signals(published, stranger, CALL_2)
                if s.type is SignalType.ANSWER] == []
        assert CALL_2 not in ep.peer_connections
        assert CALL_2 not in ep._call_session
        assert CALL_2 not in ep.callers
    finally:
        await ep._close_call(CALL_1, reason="test")
        await caller_pc.close()
        await stranger_pc.close()


# ------------------------------------- layer 3: CARD binding gates the call

async def test_binding_mismatch_refused_before_media():
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee, binding_state="mismatch")
    caller_pc, sdp = await _offer_sdp()
    try:
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
        assert ep.peer_connections == {}
        assert ep.session_records == {}
        assert _refusals(published, caller, CALL_1) == ["refused:binding_mismatch"]
        assert ep.refusal_counts[auth.BINDING_MISMATCH] == 1
    finally:
        await caller_pc.close()


async def test_binding_verified_answers_and_records_the_rule(monkeypatch):
    from agent_voice.session_context import resolve_session_context
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ctx = resolve_session_context({"id": "auth-test", "acting_hash": "f" * 64})
    ep, published = _endpoint(callee, session_context=ctx, binding_state="verified")
    caller_pc, sdp = await _offer_sdp()
    try:
        assert ep.identity_verdict.rule == "binding_verified"
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
        answers = [s for s in _signals(published, caller, CALL_1)
                   if s.type is SignalType.ANSWER]
        assert len(answers) == 1
        assert ep.session_records[ep._call_session[CALL_1]].identity_rule == "binding_verified"
    finally:
        await ep._close_call(CALL_1, reason="test")
        await caller_pc.close()


async def test_required_acting_hash_without_one_refuses_calls(monkeypatch):
    monkeypatch.setenv(auth.REQUIRE_HASH_ENV, "1")
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)          # card {"id": ...}, no acting_hash
    caller_pc, sdp = await _offer_sdp()
    try:
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
        assert ep.peer_connections == {}
        assert _refusals(published, caller, CALL_1) == ["refused:card_unbound"]
    finally:
        await caller_pc.close()


def _build_hangup_helper():
    from agent_phone.signaling import build_hangup
    return build_hangup


def build_hangup_for(sender, callee, call_id):
    return _build_hangup_helper()(sender, _pub(callee), call_id, "bye")


# ------------------------- canonical record inside the published kind:0 (D1)

def _kind0_with_record(record: dict, pubkey: str) -> dict:
    return {"pubkey": pubkey,
            "content": json.dumps({"agent_voice_binding": {
                "card_id": "auth-test",
                "acting_hash": "e" * 64,
                "record": record}})}


def test_binding_state_verifies_the_canonical_record(monkeypatch):
    """A record verifies against the pinned signer and the reader's card."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from agent_voice import identity_binding as idb

    key = Ed25519PrivateKey.generate()
    pin = idb.public_hex(key)
    card = {"id": "auth-test"}
    record = idb.build_binding_record(
        sid_id="sid_auth-test", card_id="auth-test", acting_hash="e" * 64,
        pubkey_value="npub1" + "r" * 50, private_key=key)
    events = {"events": [_kind0_with_record(record, "d" * 64)]}

    async def fake_query(relay, authors, since, kinds=None):
        return events["events"]

    monkeypatch.setattr(cb.minipae, "query_authenticated", fake_query)

    async def state(**kw):
        return await cb.binding_state("d" * 64, "e" * 64, ["wss://r"],
                                      **{"expected_card_id": card["id"],
                                         "signer_pubkey_hex": pin, **kw})

    assert asyncio.run(state()) == "verified"
    # no pinned key: a record exists that cannot be checked -> fail closed
    assert asyncio.run(state(signer_pubkey_hex=None)) == "unpinned"
    # pinned to another key: the record is not ours
    assert asyncio.run(state(signer_pubkey_hex="f" * 64)) == "invalid"
    # record names another acting hash: a contradiction, not corruption
    assert asyncio.run(cb.binding_state("d" * 64, "a" * 64, ["wss://r"],
                                        expected_card_id=card["id"],
                                        signer_pubkey_hex=pin)) == "mismatch"
    # pre-contract carrier only (no record): readable, weaker
    events["events"] = [{"pubkey": "d" * 64, "content": json.dumps(
        {"agent_voice_binding": {"acting_hash": "e" * 64}})}]
    assert asyncio.run(state()) == "legacy"


def test_verdict_covers_record_states():
    # a record that fails verification is never downgraded to the weak carrier
    v = auth.verdict("invalid", has_acting_hash=True)
    assert not v.allow and v.code == auth.BINDING_INVALID
    v = auth.verdict("unpinned", has_acting_hash=True)
    assert not v.allow and v.code == auth.BINDING_UNPINNED
    # the pre-contract carrier keeps calls working, and is named in the rule
    v = auth.verdict("legacy", has_acting_hash=True)
    assert v.allow and v.rule == "legacy_binding"
    # ... unless the operator requires the verified hash
    v = auth.verdict("legacy", has_acting_hash=True, require_hash=True)
    assert not v.allow and v.code == auth.BINDING_UNKNOWN
