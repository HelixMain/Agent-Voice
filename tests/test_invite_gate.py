"""§7A invite-token authorisation at the browser door.

Authentication (`tests/test_caller_auth.py`) proves *who* the caller is. This
file proves the next layer: a verified caller with no valid
``helix.invite-token/1`` is refused when the gate is on, with a named, counted
code, and the refusal leaves no session, peer connection, track or binding row.

The gate is exercised at two levels:

- `InviteGate.admit` directly, for every refusal code and the replay ledger;
- `VoiceEndpoint._handle_event` with a real gift wrap, for the invariant that
  matters: refusal happens before any media/session object exists.
"""
import asyncio
import json
import secrets
import time

import pytest

pytest.importorskip("agent_phone")
pytest.importorskip("aiortc")

from agent_phone import Identity  # noqa: E402
from agent_phone.signaling import (Signal, build_gift_wrap,  # noqa: E402
                                   parse_signal_verified)
from aiortc import RTCPeerConnection  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: E402
    Ed25519PrivateKey)

import agent_voice.endpoint as ep_mod  # noqa: E402
from agent_voice import identity_binding as idb  # noqa: E402
from agent_voice import invite_gate as ig  # noqa: E402
from agent_voice.endpoint import VoiceEndpoint  # noqa: E402
from agent_voice.pipeline import QueueAudioTrack  # noqa: E402

CALL_1 = "1111111111111111"
CALL_2 = "2222222222222222"
ACTING = "ab" * 32
IDENTITY = ig.InviteIdentity(sid_id="sid_invite-test", card_id="invite-test",
                             acting_hash=ACTING)
_UNSET = object()


def _pub(idt):
    return bytes.fromhex(idt.pubkey_hex)


def _gate(*, required=True, key=None, identity=IDENTITY):
    key = key or Ed25519PrivateKey.generate()
    gate = ig.InviteGate(pinned_signer_hex=idb.public_hex(key),
                         identity=identity, required=required)
    return gate, key


def _token(key, *, sid="sid_invite-test", card="invite-test", acting=ACTING,
           issued=None, expires=None, token_id="tok-1", ttl=300):
    now = idb.unix_seconds()
    return idb.build_invite_token(
        token_id=token_id, purpose=idb.INVITE_PURPOSE_CALL,
        sid_id=sid, card_id=card, acting_hash=acting, private_key=key,
        issued_at=now if issued is None else issued,
        expires_at=(now + ttl) if expires is None else expires)


def _resign(token: dict, key) -> dict:
    body = {k: v for k, v in token.items() if k != "signature"}
    body["signature"] = key.sign(idb.canonical_body(body)).hex()
    return body


def _endpoint(callee, gate):
    ep = VoiceEndpoint(callee, [], card={"id": "invite-test"},
                       agent_backend="echo", invite_gate=gate)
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


def _offer_event(caller, callee, sdp, call_id, *, invite=_UNSET,
                 reason=None):
    payload = {"type": "offer", "call_id": call_id, "sdp": sdp}
    if invite is not _UNSET:
        payload["invite"] = invite
    if reason is not None:
        payload["reason"] = reason
    return build_gift_wrap(caller, _pub(callee), json.dumps(payload))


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
            if s.type.value == "hangup"
            and (s.reason or "").startswith("refused:")]


# ----------------------------------------------------------- policy (unit)

def test_gate_default_is_off_and_a_typo_fails_closed(monkeypatch):
    monkeypatch.delenv(ig.REQUIRE_ENV, raising=False)
    assert ig.invite_required() is False
    for off in ("0", "false", "no", "off", "OFF"):
        monkeypatch.setenv(ig.REQUIRE_ENV, off)
        assert ig.invite_required() is False, off
    for on in ("1", "true", "yes", "on"):
        monkeypatch.setenv(ig.REQUIRE_ENV, on)
        assert ig.invite_required() is True, on
    monkeypatch.setenv(ig.REQUIRE_ENV, "maybe")
    assert ig.invite_required() is True        # typo never silently opens the door


def test_uninvited_off_switch_is_loopback_only(monkeypatch):
    monkeypatch.setenv(ig.REQUIRE_ENV, "1")
    monkeypatch.setenv(ig.ALLOW_UNINVITED_ENV, "1")
    monkeypatch.delenv(ig.ALLOW_UNINVITED_ANYWHERE_ENV, raising=False)
    required, error = ig.gate_required(["wss://relay.primal.net"])
    assert required is False and error and ig.ALLOW_UNINVITED_ENV in error
    assert ig.gate_required(["ws://127.0.0.1:7777"]) == (False, None)
    monkeypatch.setenv(ig.ALLOW_UNINVITED_ANYWHERE_ENV, "1")
    assert ig.gate_required(["wss://relay.primal.net"]) == (False, None)
    monkeypatch.delenv(ig.ALLOW_UNINVITED_ENV, raising=False)
    assert ig.gate_required(["wss://relay.primal.net"]) == (True, None)


def test_gate_constructor_fails_closed_without_pin_or_identity():
    with pytest.raises(idb.BindingError):
        ig.InviteGate(pinned_signer_hex="", identity=IDENTITY, required=True)
    with pytest.raises(idb.BindingError):
        ig.InviteGate(pinned_signer_hex="f" * 64, identity=None, required=True)
    # off is allowed to have neither: it decides nothing
    assert ig.InviteGate(pinned_signer_hex="", identity=None,
                         required=False).admit(None).allow is True


# ------------------------------------------------- gate decisions (unit)

def test_identity_key_loader_does_not_strip_seed_bytes(tmp_path):
    """A 32-byte seed may start/end with a whitespace byte; keep it exact."""
    key = Ed25519PrivateKey.generate()
    raw = bytearray(key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption()))
    raw[0], raw[-1] = 0x20, 0x0a          # both are whitespace bytes
    seed = bytes(raw)
    path = tmp_path / "company.ed25519.key"
    path.write_bytes(seed)
    path.chmod(0o600)
    loaded = idb.load_identity_key(str(path))
    assert idb.public_hex(loaded) == idb.public_hex(
        Ed25519PrivateKey.from_private_bytes(seed))
    # the hex spelling (with its trailing newline) still loads
    hex_path = tmp_path / "hex.key"
    hex_path.write_bytes(seed.hex().encode() + b"\n")
    hex_path.chmod(0o600)
    assert idb.public_hex(idb.load_identity_key(str(hex_path))) == \
        idb.public_hex(loaded)


def test_valid_token_is_admitted_once_then_replayed():
    gate, key = _gate()
    token = _token(key, token_id="single-use")
    first = gate.admit(token)
    assert first.allow and not first.code
    assert gate.used_count == 1
    again = gate.admit(token)
    assert not again.allow and again.code == ig.INVITE_REPLAYED
    assert again.refusal_reason == "refused:invite_replayed"
    assert gate.used_count == 1


def test_absent_and_malformed_tokens_get_their_own_codes():
    gate, _key = _gate()
    assert gate.admit(None).code == ig.INVITE_ABSENT
    assert gate.admit("not-an-object").code == ig.INVITE_MALFORMED
    assert gate.admit({}).code == ig.INVITE_MALFORMED
    # a binding record dressed as an invite is refused, not replayed
    record = idb.build_binding_record(
        sid_id="sid_invite-test", card_id="invite-test", acting_hash=ACTING,
        pubkey_value="npub1" + "r" * 50, private_key=Ed25519PrivateKey.generate())
    assert gate.admit(record).code == ig.INVITE_MALFORMED


def test_expired_and_not_yet_valid_are_distinct():
    gate, key = _gate()
    now = idb.unix_seconds()
    expired = _token(key, issued=now - 1000, expires=now - 500, token_id="old")
    assert gate.admit(expired).code == ig.INVITE_EXPIRED
    future = _token(key, issued=now + 600, expires=now + 900, token_id="future")
    assert gate.admit(future).code == ig.INVITE_NOT_YET_VALID
    # inside the 300 s clock-skew tolerance is not "not yet valid"
    near = _token(key, issued=now + 60, expires=now + 300, token_id="near")
    assert gate.admit(near).allow


def test_wrong_signature_purpose_and_unpinned_signer():
    gate, key = _gate()
    good = _token(key, token_id="sig")

    bad_sig = dict(good)
    bad_sig["signature"] = ("0" if good["signature"][0] != "0" else "1") \
        + good["signature"][1:]
    assert gate.admit(bad_sig).code == ig.INVITE_INVALID_SIGNATURE

    wrong_purpose = dict(good)
    wrong_purpose["purpose"] = "agent-voice-binding"
    wrong_purpose = _resign(wrong_purpose, key)
    assert gate.admit(wrong_purpose).code == ig.INVITE_WRONG_PURPOSE

    other_key = Ed25519PrivateKey.generate()
    foreign = _token(other_key, token_id="foreign")
    assert gate.admit(foreign).code == ig.INVITE_UNPINNED_SIGNER


def test_token_minted_for_another_sid_card_or_hash_is_refused():
    gate, key = _gate()
    other_sid = _token(key, sid="sid_someone-else", token_id="sid")
    assert gate.admit(other_sid).code == ig.INVITE_WRONG_SID
    other_card = _token(key, card="another-business", token_id="card")
    assert gate.admit(other_card).code == ig.INVITE_WRONG_CARD
    other_hash = _token(key, acting="cd" * 32, token_id="hash")
    assert gate.admit(other_hash).code == ig.INVITE_WRONG_ACTING_HASH
    # none of those consumed the ledger: they can never be valid at this door
    assert gate.used_count == 0


def test_replay_ledger_is_bounded_and_prunes_by_expiry():
    gate, key = _gate()
    gate.MAX_LEDGER_ENTRIES = 2
    now = idb.unix_seconds()
    assert gate.admit(_token(key, token_id="a", expires=now + 100)).allow
    assert gate.admit(_token(key, token_id="b", expires=now + 100)).allow
    full = gate.admit(_token(key, token_id="c", expires=now + 100))
    assert not full.allow and full.code == ig.INVITE_LEDGER_FULL
    # once the two live ids expire, a new one fits again
    later = gate.admit(_token(key, token_id="c", issued=now + 101,
                              expires=now + 200), now=now + 101)
    assert later.allow and gate.used_count == 1


# -------------------------------------- endpoint gate (real gift wrap)

async def test_absent_invite_refused_before_any_state():
    gate, _key = _gate()
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee, gate)
    caller_pc, sdp = await _offer_sdp()
    try:
        await ep._handle_event(_offer_event(caller, callee, sdp, CALL_1))
        assert _refusals(published, caller, CALL_1) == ["refused:invite_absent"]
        assert ep.refusal_counts[ig.INVITE_ABSENT] == 1
        # the invariant: no session, peer, track, greeting or binding row
        assert ep.peer_connections == {}
        assert ep.session_records == {}
        assert ep.sessions == {}
        assert ep.callers == {}
        assert ep._call_session == {}
        assert gate.used_count == 0
        assert [s for s in _signals(published, caller, CALL_1)
                if s.type.value == "answer"] == []
    finally:
        await caller_pc.close()


async def test_valid_invite_answers_control():
    gate, key = _gate()
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee, gate)
    caller_pc, sdp = await _offer_sdp()
    try:
        await ep._handle_event(_offer_event(
            caller, callee, sdp, CALL_1, invite=_token(key)))
        answers = [s for s in _signals(published, caller, CALL_1)
                   if s.type.value == "answer"]
        assert len(answers) == 1
        assert ep.refusal_counts == {}
        assert ep.invite_gate.used_count == 1
        record = ep.session_records[ep._call_session[CALL_1]]
        assert record.invite_admitted is True
    finally:
        await ep._close_call(CALL_1, reason="test")
        await caller_pc.close()


async def test_gate_off_keeps_todays_behaviour(monkeypatch):
    monkeypatch.delenv(ig.REQUIRE_ENV, raising=False)
    gate, _key = _gate(required=False)
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee, gate)
    caller_pc, sdp = await _offer_sdp()
    try:
        await ep._handle_event(_offer_event(caller, callee, sdp, CALL_1))
        assert [s for s in _signals(published, caller, CALL_1)
                if s.type.value == "answer"]
        assert ep.refusal_counts == {}
    finally:
        await ep._close_call(CALL_1, reason="test")
        await caller_pc.close()


async def test_token_for_another_sid_refused_with_no_state():
    gate, key = _gate()
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee, gate)
    caller_pc, sdp = await _offer_sdp()
    try:
        token = _token(key, sid="sid_someone-else")
        await ep._handle_event(_offer_event(
            caller, callee, sdp, CALL_1, invite=token))
        assert _refusals(published, caller, CALL_1) == ["refused:invite_wrong_sid"]
        assert ep.refusal_counts[ig.INVITE_WRONG_SID] == 1
        assert ep.peer_connections == {} and ep.session_records == {}
        assert ep.callers == {}
    finally:
        await caller_pc.close()


async def test_replayed_token_refused_on_a_second_call():
    gate, key = _gate()
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee, gate)
    pc1, sdp1 = await _offer_sdp()
    pc2, sdp2 = await _offer_sdp()
    token = _token(key, token_id="one-shot")
    try:
        await ep._handle_event(_offer_event(
            caller, callee, sdp1, CALL_1, invite=token))
        assert CALL_1 in ep.peer_connections
        await ep._handle_event(_offer_event(
            caller, callee, sdp2, CALL_2, invite=token))
        assert _refusals(published, caller, CALL_2) == ["refused:invite_replayed"]
        assert ep.refusal_counts[ig.INVITE_REPLAYED] == 1
        assert CALL_2 not in ep.peer_connections
        assert CALL_2 not in ep.callers
        assert len(ep.session_records) == 1          # only the first call's
    finally:
        await ep._close_call(CALL_1, reason="test")
        await pc1.close()
        await pc2.close()


async def test_resume_of_an_admitted_session_needs_no_second_token(monkeypatch):
    """A single-use token must not make reconnect recovery impossible."""
    monkeypatch.setenv(ep_mod.SESSION_GRACE_ENV, "5")
    gate, key = _gate()
    callee = Identity(secrets.token_bytes(32))
    caller = Identity(secrets.token_bytes(32))
    ep, published = _endpoint(callee, gate)
    pc1, sdp1 = await _offer_sdp()
    pc2, sdp2 = await _offer_sdp()
    try:
        await ep._handle_event(_offer_event(
            caller, callee, sdp1, CALL_1, invite=_token(key, token_id="resume")))
        sid = ep._call_session[CALL_1]
        await ep.peer_connections[CALL_1].close()
        await ep._on_pc_state(CALL_1, "failed")
        for _ in range(40):
            if ep.session_records[sid].in_grace:
                break
            await asyncio.sleep(0.05)
        assert ep.session_records[sid].in_grace

        await ep._handle_event(_offer_event(
            caller, callee, sdp2, CALL_2, reason=f"{ep_mod.RESUME_PREFIX}{sid}"))
        assert ep._call_session[CALL_2] == sid
        assert ep.refusal_counts == {}
        assert [s for s in _signals(published, caller, CALL_2)
                if s.type.value == "answer"]
        # the session id did not change and no second token was spent
        assert gate.used_count == 1
    finally:
        await ep._close_call(CALL_1, reason="test")
        await pc1.close()
        await pc2.close()
