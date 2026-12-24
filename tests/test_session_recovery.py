"""Wave 1 item 1: session recovery after a dropped WebRTC peer.

A call is bound to a SESSION, not to one peer connection. When the peer
drops (ICE failure, network change, tab gone) the endpoint holds the
session - id, caller binding, CARD memory, conversation turns - for
AGENT_VOICE_SESSION_GRACE_SECONDS, and a reconnecting caller continues
the SAME session (same id, no repeated greeting, context intact) by
sending a fresh offer with reason="resume:<session_id>".

The session id reaches the caller in the answer: reason="session:<id>".
Everything doubtful fails closed: unknown session, other sender, expired
window or recovery disabled all start a fresh session.
"""
import asyncio
import json
import secrets

import pytest

pytest.importorskip("agent_phone")
pytest.importorskip("aiortc")

from agent_phone import Identity, SignalType, build_offer  # noqa: E402
from agent_phone.signaling import build_signal_wrap, parse_signal_verified  # noqa: E402

import agent_voice.endpoint as ep_mod  # noqa: E402
import agent_voice.pipeline as pipe_mod  # noqa: E402
from agent_voice.endpoint import (RESUME_PREFIX, SESSION_PREFIX, VoiceEndpoint,  # noqa: E402
                                  _resume_target, _session_grace_seconds)
from agent_voice.pipeline import CardGroundedAgent, QueueAudioTrack  # noqa: E402
from aiortc import RTCPeerConnection  # noqa: E402

CALL_1 = "aaaaaaaaaaaaaaaa"
CALL_2 = "bbbbbbbbbbbbbbbb"
CALL_3 = "cccccccccccccccc"


def _pub(idt: Identity) -> bytes:
    return bytes.fromhex(idt.pubkey_hex)


def _endpoint(callee, **kw):
    ep = VoiceEndpoint(callee, [], card={"id": "session-test"},
                       agent_backend="echo", **kw)
    published = []

    async def capture(ev):
        published.append(ev)

    ep._publish = capture
    return ep, published


async def _offer_sdp() -> tuple:
    pc = RTCPeerConnection()
    pc.addTrack(QueueAudioTrack())
    await pc.setLocalDescription(await pc.createOffer())
    return pc, pc.localDescription.sdp


def _signals(published, recipient, call_id=None):
    """Decode the endpoint's outbound signals (1-layer wraps to the caller)."""
    out = []
    for ev in published:
        try:
            verified = parse_signal_verified(ev, recipient)
        except Exception:
            continue
        sig = verified.signal
        if call_id is None or sig.call_id == call_id:
            out.append(sig)
    return out


def _answer_reason(published, recipient, call_id):
    for sig in _signals(published, recipient, call_id):
        if sig.type is SignalType.ANSWER:
            return sig.reason
    return None


def _session_id_from_answer(published, recipient, call_id):
    reason = _answer_reason(published, recipient, call_id) or ""
    assert reason.startswith(SESSION_PREFIX), reason
    return reason[len(SESSION_PREFIX):]


async def _force_drop(ep, call_id):
    """Force the peer connection down and drive the same branch a real ICE
    failure drives (aiortc reports ICE 'failed' when the peer vanishes)."""
    pc = ep.peer_connections.get(call_id)
    if pc is not None:
        try:
            await pc.close()
        except Exception:
            pass  # a state handler may have closed it first
    await ep._on_pc_state(call_id, "failed")
    # state handlers run as tasks; let the teardown settle before asserting
    for _ in range(40):
        if call_id not in ep.peer_connections and call_id not in ep.callers:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)  # let the session branch finish (hold or close)


def _resume_offer(caller, callee, sdp, call_id, session_id):
    """An offer that asks to continue an existing session."""
    from agent_phone.signaling import Signal, build_gift_wrap
    inner = Signal(SignalType.OFFER, call_id, sdp=sdp,
                   reason=f"{RESUME_PREFIX}{session_id}").to_json()
    return build_gift_wrap(caller, _pub(callee), inner)


# ---------------------------------------------------------------- env parsing

def test_grace_seconds_default_and_env(monkeypatch):
    monkeypatch.delenv(ep_mod.SESSION_GRACE_ENV, raising=False)
    assert _session_grace_seconds() == ep_mod.DEFAULT_SESSION_GRACE
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "30")
    assert _session_grace_seconds() == 30.0
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "0")
    assert _session_grace_seconds() == 0.0
    for bad in ("soon", "-5", "nan"):
        monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, bad)
        assert _session_grace_seconds() == 0.0, bad


def test_resume_target_parsing():
    assert _resume_target(None) is None
    assert _resume_target("caller hangup") is None
    assert _resume_target("resume:") is None
    assert _resume_target("resume:abc123") == "abc123"


# ------------------------------------------------------------ session basics

async def test_answer_carries_session_id(monkeypatch):
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "1")
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    try:
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
        sid = _session_id_from_answer(published, caller, CALL_1)
        assert sid in ep.session_records
        assert ep._call_session[CALL_1] == sid
        assert ep.session_records[sid].caller_hex == caller.pubkey_hex
    finally:
        await ep._close_call(CALL_1, reason="test")
        await caller_pc.close()


async def test_forced_peer_drop_holds_session_in_grace(monkeypatch):
    """Force the peer connection down mid-call: the session is held, the
    peer is gone, and the caller binding no longer answers ICE (fail closed)."""
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "60")
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
    sid = _session_id_from_answer(published, caller, CALL_1)

    # The real disconnect: the peer connection is torn down (ICE/DTLS gone)
    # and the ICE-failed branch runs, exactly as aiortc reports it.
    await _force_drop(ep, CALL_1)

    assert CALL_1 not in ep.peer_connections
    assert CALL_1 not in ep.callers
    record = ep.session_records[sid]
    assert record.in_grace and not record.finished
    assert record.grace_deadline is not None
    await ep._finalize_session(record, reason="test cleanup")
    await caller_pc.close()


async def test_resume_same_session_keeps_context_and_skips_greeting(monkeypatch):
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "60")
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    greeted = []

    async def counting_greet(self, text=None):
        greeted.append(text)
        return None

    monkeypatch.setattr(pipe_mod.VoicePipeline, "greet", counting_greet)
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
    sid = _session_id_from_answer(published, caller, CALL_1)
    record = ep.session_records[sid]
    pipeline = record.pipeline
    assert pipeline is not None

    # Greet on the initial connection once, and keep turns on the call.
    await ep._on_pc_state(CALL_1, "connected")
    await asyncio.sleep(0.05)
    assert len(greeted) == 1, greeted
    record.record_turn("do you deliver on Sunday?", "No, Monday to Saturday.")
    record.record_turn("and the price?", "The card says 40 zl.")
    pipeline._remember_turn("is parking free?", "Yes, behind the shop.")
    expected_turns = list(record.turns)
    assert len(expected_turns) == 3
    assert pipeline.history is record.turns
    await _force_drop(ep, CALL_1)
    assert ep.session_records[sid].in_grace

    # Reconnect: new peer connection, new call id, resume token.
    caller_pc2, sdp2 = await _offer_sdp()
    try:
        await ep._handle_event(
            _resume_offer(caller, callee, sdp2, CALL_2, sid))
        assert _session_id_from_answer(published, caller, CALL_2) == sid
        assert list(ep.session_records) == [sid]          # no second session
        resumed = ep.session_records[sid]
        assert not resumed.in_grace
        assert resumed.call_id == CALL_2
        assert resumed.turns == expected_turns            # context intact
        assert resumed.pipeline is pipeline               # same agent
        assert resumed.pipeline.history is resumed.turns
        assert CALL_2 in ep.peer_connections

        # Greeting is once per SESSION: the resumed call must not greet again.
        await ep._on_pc_state(CALL_2, "connected")
        await asyncio.sleep(0.1)
        assert len(greeted) == 1, "resumed session greeted a second time"
    finally:
        await ep._close_call(CALL_2, reason="test")
        await caller_pc.close()
        await caller_pc2.close()


async def test_resume_context_reaches_the_agent_prompt():
    """The carried-over turns are actually sent to the model, not just kept."""
    agent = CardGroundedAgent("front-desk", "echo",
                              system="You are the front desk.",
                              history=[("do you deliver?", "Monday to Saturday.")])
    messages = agent.messages("and parking?")
    roles = [m["role"] for m in messages]
    assert roles == ["system", "user", "assistant", "user"]
    assert messages[0]["content"] == "You are the front desk."
    assert "Monday to Saturday" in messages[2]["content"]
    assert messages[-1]["content"] == "and parking?"
    # a fresh session carries nothing over
    assert CardGroundedAgent("front-desk", "echo").messages("hi")[-1]["content"] == "hi"


async def test_resume_after_grace_expiry_starts_fresh_session(monkeypatch):
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "0.05")
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
    sid = _session_id_from_answer(published, caller, CALL_1)
    await _force_drop(ep, CALL_1)
    for _ in range(100):
        if sid not in ep.session_records:
            break
        await asyncio.sleep(0.05)
    assert sid not in ep.session_records       # grace expired, session gone

    caller_pc2, sdp2 = await _offer_sdp()
    try:
        await ep._handle_event(_resume_offer(caller, callee, sdp2, CALL_2, sid))
        new_sid = _session_id_from_answer(published, caller, CALL_2)
        assert new_sid != sid                   # a fresh session, honestly
        assert ep.session_records[new_sid].turns == []
    finally:
        await ep._close_call(CALL_2, reason="test")
        await caller_pc.close()
        await caller_pc2.close()


async def test_resume_from_other_sender_fails_closed(monkeypatch):
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "60")
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    stranger = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
    sid = _session_id_from_answer(published, caller, CALL_1)
    await _force_drop(ep, CALL_1)

    stranger_pc, sdp2 = await _offer_sdp()
    try:
        # A stranger holding the session id must not inherit the session.
        # Since caller authentication (§7A) the claim is refused outright:
        # no answer, no fresh session for the stranger, held session intact.
        await ep._handle_event(
            _resume_offer(stranger, callee, sdp2, CALL_2, sid))
        reasons = [s.reason for s in _signals(published, stranger, CALL_2)
                   if s.type is SignalType.HANGUP]
        assert reasons == ["refused:session_other_caller"], reasons
        assert _answer_reason(published, stranger, CALL_2) is None
        assert CALL_2 not in ep.peer_connections
        assert len(ep.session_records) == 1              # only the caller's session
        assert ep.session_records[sid].caller_hex == caller.pubkey_hex
        assert ep.session_records[sid].in_grace          # untouched, still held
        await ep._finalize_session(ep.session_records[sid], reason="test")
    finally:
        await caller_pc.close()
        await stranger_pc.close()


async def test_recovery_disabled_by_env(monkeypatch):
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "0")
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
    sid = _session_id_from_answer(published, caller, CALL_1)
    await _force_drop(ep, CALL_1)
    assert sid not in ep.session_records        # dropped = closed, no holding

    caller_pc2, sdp2 = await _offer_sdp()
    try:
        await ep._handle_event(_resume_offer(caller, callee, sdp2, CALL_2, sid))
        assert _session_id_from_answer(published, caller, CALL_2) != sid
    finally:
        await ep._close_call(CALL_2, reason="test")
        await caller_pc.close()
        await caller_pc2.close()


async def test_caller_hangup_ends_session_without_grace(monkeypatch):
    """An explicit goodbye is not a drop: no grace window, immediate end."""
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "600")
    from agent_phone import build_hangup

    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
    sid = _session_id_from_answer(published, caller, CALL_1)
    await ep._handle_event(
        build_hangup(caller, _pub(callee), CALL_1, "caller hangup"))
    assert sid not in ep.session_records
    assert CALL_1 not in ep.peer_connections
    await caller_pc.close()


async def test_resume_active_session_retires_old_peer_and_skips_greeting(monkeypatch):
    """Browser can reconnect while the endpoint still thinks the old peer is up
    (kerberos/ICE flap): same session must continue, not start fresh/greet."""
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "60")
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    greeted = []

    async def counting_greet(self, text=None):
        greeted.append(text)
        return None

    monkeypatch.setattr(pipe_mod.VoicePipeline, "greet", counting_greet)
    ep, published = _endpoint(callee)
    caller_pc, sdp = await _offer_sdp()
    try:
        await ep._handle_event(build_offer(caller, _pub(callee), sdp, CALL_1))
        sid = _session_id_from_answer(published, caller, CALL_1)
        record = ep.session_records[sid]
        record.record_turn("what are your hours?", "Daily 9 to 5.")
        pipeline = record.pipeline
        assert CALL_1 in ep.peer_connections

        caller_pc2, sdp2 = await _offer_sdp()
        try:
            # No _force_drop: the old peer is still in the endpoint table.
            await ep._handle_event(_resume_offer(caller, callee, sdp2, CALL_2, sid))
            assert _session_id_from_answer(published, caller, CALL_2) == sid
            assert list(ep.session_records) == [sid]
            assert CALL_1 not in ep.peer_connections
            assert CALL_2 in ep.peer_connections
            resumed = ep.session_records[sid]
            assert resumed.call_id == CALL_2
            assert resumed.pipeline is pipeline
            assert resumed.turns == [("what are your hours?", "Daily 9 to 5.")]
            await ep._on_pc_state(CALL_2, "connected")
            await asyncio.sleep(0.1)
            assert len(greeted) == 1, "active-session resume replayed greeting"
        finally:
            await caller_pc2.close()
    finally:
        await ep._close_call(CALL_2 if CALL_2 in ep.peer_connections else CALL_1, reason="test")
        await caller_pc.close()
