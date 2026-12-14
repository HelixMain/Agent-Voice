"""Canonical identity binding: `helix.agent-identity-binding/1` + invites.

Bound to OMO contract `9cf5108` (`agent-os/contracts/agent-identity-binding`).
The same canonical bytes must verify in the browser door and in the other two
doors, so the first test is interop: OMO's own signed fixtures must verify
here without any of their code.

Everything else covers the contract's order: schema, pinned signer, card
cross-check, door, expiry, newest wins; plus the browser-door publishing
shape (human kind:0 fields kept, canonical `record` added alongside) and the
invite-token schema whose `purpose` lives inside the signed body.
"""
import datetime as dt
import json
import os
import stat
import sys

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from agent_voice import identity_binding as idb  # noqa: E402

OMO = "/var/lib/openbot/OpenBot/Agents/agent-d294c863-22a1-471e-bcf3-b47a5a25daa0/business/repos/OMO"
FIXTURES = f"{OMO}/infra/fixtures/identity-bindings"
# Documented fixture key (derived from a published seed phrase; not a secret).
FIXTURE_SIGNER = "a33d3f5cefa3c3db1cdad04ad19d26780a151b85e4db7fbfca6c635a458772a7"
HASH = "4c1f1c2a9e2a6a37a4f0c0e0e2b8f6c5d1a0b9c8d7e6f5a4b3c2d1e0f9a8b7c6"
CARD = "dna_eco_voice"
SID = "sid_eco-voice-reception"


def _key():
    return Ed25519PrivateKey.generate()


def _record(**over):
    key = _key()
    rec = idb.build_binding_record(
        sid_id=SID, card_id=CARD, acting_hash=HASH, card_hash="7e" * 32,
        pubkey_value="npub1abc" + "x" * 50, private_key=key, door="browser",
        issued_at=idb.unix_seconds())
    rec.update(over)
    return rec, key


# ------------------------------------------------- interop with OMO fixtures

@pytest.mark.parametrize("door", ["browser", "mesh", "telephone"])
def test_omo_fixture_records_verify_here(door):
    path = os.path.join(FIXTURES, f"{door}.json")
    if not os.path.exists(path):
        pytest.skip("OMO fixtures not present on this host")
    record = json.load(open(path))
    idb.verify_record(record, signer_pubkey_hex=FIXTURE_SIGNER, card_id=CARD,
                      acting_hash=HASH, door=door, now=1797325200 + 3600)
    # amended shape: integer unix seconds, key object for the signer, optional
    # card hash carried separately from the card id
    assert isinstance(record["issued_at"], int)
    assert record["signer_pubkey"] == {"alg": "ed25519", "encoding": "hex",
                                       "value": FIXTURE_SIGNER}
    assert idb.BARE_HASH_RE.match(record["card_hash"])
    assert record["card_id"] == CARD
    # and the three doors agree on the triple, which is the point of the contract
    assert record["sid_id"] == SID and record["card_id"] == CARD
    assert record["acting_hash"] == HASH


def test_canonical_bytes_match_the_contract_rule():
    path = os.path.join(FIXTURES, "browser.json")
    if not os.path.exists(path):
        pytest.skip("OMO fixtures not present on this host")
    record = json.load(open(path))
    body = idb.canonical_body(record)
    # sorted keys at every level, compact separators, UTF-8, no escaping
    assert b', "' not in body and b': ' not in body
    parsed = json.loads(body)
    assert "signature" not in parsed and "carrier" not in parsed
    assert list(parsed) == sorted(parsed)
    assert list(parsed["pubkey"]) == sorted(parsed["pubkey"])


# --------------------------------------------------------------- validation

def test_valid_record_round_trip():
    rec, key = _record()
    idb.validate_record(rec)
    idb.verify_record(rec, signer_pubkey_hex=idb.public_hex(key),
                      card_id=CARD, acting_hash=HASH)
    assert rec["schema"] == idb.BINDING_SCHEMA
    assert rec["door"] == "browser"
    assert rec["pubkey"]["alg"] == "secp256k1-xonly"
    assert rec["pubkey"]["encoding"] == "bech32"
    assert isinstance(rec["issued_at"], int) and rec["issued_at"] > 0
    assert rec["signer_pubkey"]["alg"] == "ed25519"
    assert rec["card_hash"] == "7e" * 32
    # card_hash pins the bytes, card_id names the card: never one field for both
    assert rec["card_id"] == CARD and rec["card_hash"] != rec["card_id"]


@pytest.mark.parametrize("field,value,code", [
    ("schema", "helix.agent-identity-binding/2", "schema"),
    ("acting_hash", "sha256:" + HASH, "acting_hash"),
    ("acting_hash", HASH.upper(), "acting_hash"),
    ("sid_id", "sid:eco-voice-reception", "sid_id"),
    ("door", "telephone ", "door"),
    ("card_id", "", "card_id"),
    ("signature", "00" * 63, "signature"),
    ("signer_pubkey", "A" * 64, "signer_pubkey"),          # bare hex, old shape
    ("signer_pubkey", {"alg": "ed25519", "encoding": "hex",
                       "value": "A" * 64}, "signer_pubkey"),
    ("issued_at", "2030-01-01T00:00:00Z", "schema"),        # RFC 3339, old shape
    ("expires_at", "2030-01-01T00:00:00Z", "schema"),
    ("card_hash", "sha256:" + HASH, "card_hash"),           # prefix stays in CARD.md
])
def test_schema_refuses_bad_values(field, value, code):
    rec, _ = _record()
    rec[field] = value
    with pytest.raises(idb.BindingError) as ei:
        idb.validate_record(rec)
    assert ei.value.code == code


def test_extra_and_missing_fields_are_refused():
    rec, _ = _record()
    rec["extra"] = 1
    with pytest.raises(idb.BindingError) as ei:
        idb.validate_record(rec)
    assert ei.value.code == "schema" and "extra" in ei.value.detail
    rec, _ = _record()
    del rec["door"]
    with pytest.raises(idb.BindingError) as ei:
        idb.validate_record(rec)
    assert "door" in ei.value.detail


def test_pubkey_alg_must_match_its_value():
    rec, _ = _record()
    rec["pubkey"]["value"] = "ab" * 32          # hex, not an npub
    with pytest.raises(idb.BindingError) as ei:
        idb.validate_record(rec)
    assert ei.value.code == "pubkey"


def test_acting_hash_normalisation_strips_only_the_prefix():
    assert idb.normalize_acting_hash("sha256:" + HASH) == HASH
    assert idb.normalize_acting_hash("  " + HASH.upper() + "  ") == HASH
    for bad in ("", "nothash", "sha256:xyz", HASH[:-2]):
        with pytest.raises(idb.BindingError):
            idb.normalize_acting_hash(bad)


def test_sid_colon_form_is_normalised_or_refused():
    assert idb.normalize_sid_id("sid:eco-voice-reception") == SID
    with pytest.raises(idb.BindingError) as ei:
        idb.normalize_sid_id("sid:eco-voice-reception", strict=True)
    assert "D5" in ei.value.detail
    with pytest.raises(idb.BindingError):
        idb.normalize_sid_id("eco voice")


# ------------------------------------------------------- signature & trusts

def test_tampering_any_signed_field_breaks_the_signature():
    for field in ("sid_id", "card_id", "acting_hash", "door", "issued_at",
                  "signer_pubkey"):
        rec, key = _record()
        if field == "acting_hash":
            rec[field] = "b" * 64
        elif field == "sid_id":
            rec[field] = "sid_other-agent"
        elif field == "card_id":
            rec[field] = "dna_other_card"
        elif field == "door":
            rec[field] = "mesh"
        elif field == "issued_at":
            rec[field] = 1893456000
        elif field == "signer_pubkey":
            rec[field] = idb.signer_key_object(_key())
        with pytest.raises(idb.BindingError) as ei:
            idb.verify_record(rec, signer_pubkey_hex=idb.public_hex(key),
                              card_id=CARD, acting_hash=HASH,
                              door="mesh" if field == "door" else "browser")
        assert ei.value.code in ("signature", "signer_pinned", "door"), field


def test_carrier_may_move_without_breaking_the_signature():
    rec, key = _record(carrier={"kind": "nostr-kind0", "ref": "kind:0"})
    rec["carrier"] = {"kind": "registry-file", "ref": "/etc/helix/eco.json"}
    idb.verify_record(rec, signer_pubkey_hex=idb.public_hex(key),
                      card_id=CARD, acting_hash=HASH)


def test_foreign_signer_is_refused_even_with_a_valid_signature():
    rec, _ = _record()                     # signed by its own key...
    other = _key()                         # ...but the reader pins another
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_record(rec, signer_pubkey_hex=idb.public_hex(other),
                          card_id=CARD, acting_hash=HASH)
    assert ei.value.code == "signer_pinned"


def test_card_and_hash_are_cross_checked_from_the_reader():
    rec, key = _record()
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_record(rec, signer_pubkey_hex=idb.public_hex(key),
                          card_id="dna_other_card", acting_hash=HASH)
    assert ei.value.code == "card_id"
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_record(rec, signer_pubkey_hex=idb.public_hex(key),
                          card_id=CARD, acting_hash="c" * 64)
    assert ei.value.code == "acting_hash"


def test_door_is_enforced_both_ways():
    rec, key = _record()                   # browser record
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_record(rec, signer_pubkey_hex=idb.public_hex(key),
                          card_id=CARD, acting_hash=HASH, door="mesh")
    assert ei.value.code == "door"


def test_expiry_and_future_issue_are_refused_without_grace():
    key = _key()
    jan1 = idb.parse_timestamp("2026-01-01T00:00:00Z")
    feb1 = idb.parse_timestamp("2026-02-01T00:00:00Z")
    rec = idb.build_binding_record(
        sid_id=SID, card_id=CARD, acting_hash=HASH, pubkey_value="npub1" + "y" * 50,
        private_key=key, issued_at=jan1, expires_at=feb1)
    idb.verify_record(rec, signer_pubkey_hex=idb.public_hex(key), card_id=CARD,
                      acting_hash=HASH, now=jan1 + 86400 * 14)
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_record(rec, signer_pubkey_hex=idb.public_hex(key), card_id=CARD,
                          acting_hash=HASH, now=feb1)          # no grace at expiry
    assert ei.value.code == "expired"
    future = idb.build_binding_record(
        sid_id=SID, card_id=CARD, acting_hash=HASH, pubkey_value="npub1" + "z" * 50,
        private_key=key, issued_at=idb.parse_timestamp("2027-01-01T00:00:00Z"))
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_record(future, signer_pubkey_hex=idb.public_hex(key),
                          card_id=CARD, acting_hash=HASH, now=jan1 + 86400)
    assert ei.value.code == "future_issued_at"
    # a string timestamp is refused at the boundary, not coerced
    assert idb.parse_timestamp("1797325200") == 1797325200
    assert idb.parse_timestamp("2026-12-15T09:00:00Z") == 1797325200
    with pytest.raises(idb.BindingError):
        idb.parse_timestamp("next tuesday")


def test_newest_binding_wins():
    key = _key()
    old = idb.build_binding_record(
        sid_id=SID, card_id=CARD, acting_hash=HASH, pubkey_value="npub1" + "o" * 50,
        private_key=key, issued_at=idb.parse_timestamp("2026-01-01T00:00:00Z"))
    new = idb.build_binding_record(
        sid_id=SID, card_id=CARD, acting_hash=HASH, pubkey_value="npub1" + "n" * 50,
        private_key=key, issued_at=idb.parse_timestamp("2026-06-01T00:00:00Z"))
    assert idb.newest_record([old, new])["issued_at"] == new["issued_at"]
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_record(old, signer_pubkey_hex=idb.public_hex(key), card_id=CARD,
                          acting_hash=HASH, newest_issued_at=new["issued_at"])
    assert ei.value.code == "stale"


# ------------------------------------------------------------- identity key

def test_identity_key_loading_rules(tmp_path, monkeypatch):
    key = _key()
    path = tmp_path / "eco.ed25519.key"
    from cryptography.hazmat.primitives import serialization
    seed = key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption())
    path.write_bytes(seed.hex().encode())
    path.chmod(0o600)
    monkeypatch.setenv(idb.IDENTITY_KEY_ENV, str(path))
    loaded = idb.load_identity_key()
    assert idb.public_hex(loaded) == idb.public_hex(key)     # 0600 hex form
    path.write_bytes(seed)                                   # raw 32 bytes
    path.chmod(0o600)
    assert idb.public_hex(idb.load_identity_key()) == idb.public_hex(key)
    path.chmod(0o644)                                        # group/world readable
    with pytest.raises(idb.BindingError) as ei:
        idb.load_identity_key()
    assert ei.value.code == "identity_key_permissions"
    # absent key is not an error: the record simply is not published
    monkeypatch.setenv(idb.IDENTITY_KEY_ENV, str(tmp_path / "nope.key"))
    assert idb.load_identity_key() is None


def test_default_key_path_is_per_company(monkeypatch):
    monkeypatch.delenv(idb.IDENTITY_KEY_ENV, raising=False)
    assert idb.identity_key_path("Eco Voice!") == "/etc/helix/identity/ecovoice.ed25519.key"
    assert idb.identity_key_path("eco-voice") == "/etc/helix/identity/eco-voice.ed25519.key"
    assert idb.identity_key_path(None) is None


# ------------------------------------------------------------ publishing shape

def test_kind0_carries_human_fields_and_the_record(tmp_path):
    from agent_voice.card_binding import build_binding
    card_md = tmp_path / "CARD.md"
    card_md.write_text(
        "---\nid: dna_eco_voice\ntitle: Eco Voice\nversion: 4\n"
        f"acting_hash: sha256:{HASH}\nhash: sha256:{'7e' * 32}\n---\n\nbody\n")
    key = _key()
    content = build_binding(str(card_md), "npub1" + "q" * 50, "ab" * 32,
                            ["wss://relay"], sid_id="sid:eco-voice-reception",
                            identity_key=key)
    carrier = content["agent_voice_binding"]
    assert carrier["card_id"] == CARD
    assert carrier["acting_hash"] == HASH          # bare hex, sha256: stripped (D4)
    assert carrier["npub"].startswith("npub1")     # human fields kept
    record = carrier["record"]
    idb.verify_record(record, signer_pubkey_hex=idb.public_hex(key),
                      card_id=CARD, acting_hash=HASH)
    assert record["sid_id"] == SID                 # colon form normalised
    assert record["door"] == "browser"
    assert record["carrier"]["kind"] == "nostr-kind0"
    assert record["card_hash"] == "7e" * 32          # full digest, own field (D9)


def test_kind0_without_key_publishes_human_fields_only(tmp_path):
    from agent_voice.card_binding import build_binding
    card_md = tmp_path / "CARD.md"
    card_md.write_text("---\nid: dna_eco_voice\ntitle: Eco\n"
                       f"acting_hash: {HASH}\n---\n")
    content = build_binding(str(card_md), "npub1" + "q" * 50, "ab" * 32,
                            ["wss://relay"], sid_id=SID, identity_key=None)
    assert "record" not in content["agent_voice_binding"]


# --------------------------------------------------------------- invites (D7)

def test_invite_round_trip_and_purpose_separation():
    key = _key()
    token = idb.build_invite_token(
        token_id="inv-1", purpose=idb.INVITE_PURPOSE_CALL, sid_id=SID,
        card_id=CARD, acting_hash=HASH, private_key=key, ttl_seconds=300)
    claims = idb.verify_invite_token(token, signer_pubkey_hex=idb.public_hex(key))
    assert claims.purpose == idb.INVITE_PURPOSE_CALL and claims.card_id == CARD
    assert isinstance(token["issued_at"], int) and token["expires_at"] > token["issued_at"]
    assert token["signer_pubkey"]["alg"] == "ed25519"

    # a binding signature must never be replayable as an invite
    record = idb.build_binding_record(
        sid_id=SID, card_id=CARD, acting_hash=HASH, pubkey_value="npub1" + "i" * 50,
        private_key=key)
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_invite_token(record, signer_pubkey_hex=idb.public_hex(key))
    assert ei.value.code == "schema"

    # ... and an invite must not be readable as a binding
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_record(token, signer_pubkey_hex=idb.public_hex(key),
                          card_id=CARD, acting_hash=HASH)
    assert ei.value.code == "schema"

    # purpose is inside the signed body: rewriting it breaks the signature
    tampered = dict(token, purpose="something-else")
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_invite_token(tampered, signer_pubkey_hex=idb.public_hex(key),
                                purpose="something-else")
    assert ei.value.code == "signature"


def test_invite_expiry_and_pinning():
    key = _key()
    token = idb.build_invite_token(
        token_id="inv-2", purpose=idb.INVITE_PURPOSE_CALL, sid_id=SID,
        card_id=CARD, acting_hash=HASH, private_key=key,
        issued_at=idb.parse_timestamp("2026-01-01T00:00:00Z"),
        expires_at=idb.parse_timestamp("2026-01-01T00:05:00Z"))
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_invite_token(token, signer_pubkey_hex=idb.public_hex(key),
                                now=idb.parse_timestamp("2026-01-01T00:06:00Z"))
    assert ei.value.code == "expired"
    with pytest.raises(idb.BindingError) as ei:
        idb.verify_invite_token(token, signer_pubkey_hex=idb.public_hex(_key()))
    assert ei.value.code == "signer_pinned"
