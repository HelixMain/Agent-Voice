"""Canonical agent identity binding (`helix.agent-identity-binding/1`).

One record for the triple `(sid_id, card_id, acting_hash)` plus the runtime
key that acts under it, per OMO `agent-os/contracts/agent-identity-binding`
(contract `9cf5108`, amended at `f54d536`: integer unix timestamps instead of
RFC 3339 strings, `signer_pubkey` as a key object, optional `card_hash`).
The browser door publishes it inside the human kind:0 metadata as
`content.agent_voice_binding.record`.

Why a record on top of the kind:0 event: a Nostr event signature covers the
whole event (id, tags, created_at, relay context), so it cannot be
re-verified by the mesh or telephone doors as an assertion about this
triple. The `record` carries its own Ed25519 signature by the **company
identity key** over the canonical body, and all three doors verify the same
bytes.

Canonical body rule (must match OMO exactly):

    record minus `signature` and `carrier`,
    json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False),
    UTF-8.

Timestamps are integer unix seconds for the same reason: a signed body must
have exactly one spelling of an instant, and `2026-12-15T09:00:00Z`,
`2026-12-15T09:00:00+00:00` and fractional seconds are three spellings of one
moment. A friendly date string is accepted only at the tool boundary, never
inside the record.

Invite tokens (`helix.invite-token/1`) are defined here too, with `purpose`
inside the signed body so a binding signature can never be replayed as an
invite or the reverse. Building and verifying a token lives here; the door
that decides whether a verified caller may open a call given a token lives in
`invite_gate.py` (see `docs/invite-gate.md`). Token issuance for customers
remains OMO's job: nothing here mints tokens for anyone but local tests.
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import json
import logging
import os
import re
import stat
from typing import Any

log = logging.getLogger(__name__)

BINDING_SCHEMA = "helix.agent-identity-binding/1"
INVITE_SCHEMA = "helix.invite-token/1"

DOORS = ("browser", "mesh", "telephone")
BINDING_FIELDS = frozenset({
    "schema", "sid_id", "card_id", "card_hash", "acting_hash", "pubkey",
    "door", "issued_at", "expires_at", "signer_pubkey", "signature", "carrier",
})
BINDING_REQUIRED = frozenset({
    "schema", "sid_id", "card_id", "acting_hash", "pubkey", "door",
    "issued_at", "signer_pubkey", "signature",
})

SID_ID_RE = re.compile(r"^sid_[a-z0-9][a-z0-9-]*$")
CARD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$")
# A token id is the replay-ledger key: bounded, one spelling, no whitespace.
TOKEN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
BARE_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
ED_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SIG_RE = re.compile(r"^[0-9a-f]{128}$")
PUBKEY_ALGS = ("ed25519", "secp256k1-xonly")
PUBKEY_ENCODINGS = ("hex", "bech32")
KEY_FIELDS = frozenset({"alg", "encoding", "value"})

# A binding's issued_at may be a little ahead of the reader's clock.
MAX_CLOCK_SKEW_SECONDS = 300

# The only invite purpose v1 recognises. It is inside the signed body, so an
# invite cannot be replayed as a binding, or a binding as an invite.
INVITE_PURPOSE_CALL = "agent-voice-call"

IDENTITY_KEY_ENV = "HELIX_IDENTITY_KEY"
COMPANY_ENV = "HELIX_COMPANY"
IDENTITY_KEY_DIR = "/etc/helix/identity"


class BindingError(ValueError):
    """A record/token the reader must refuse, with a stable reason code."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


# --------------------------------------------------------------- normalising

def _normalize_bare_hash(raw: Any, field: str) -> str:
    """Bare lowercase 64-hex from the two spellings in the wild.

    CARD.md frontmatter carries `sha256:<hex>`; records and JSON carry bare
    hex (contract diff D4). Stripping on read is what makes the two compare
    equal. Anything else is refused rather than coerced.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise BindingError(field, "missing or not a string")
    value = raw.strip()
    if value.lower().startswith("sha256:"):
        value = value.split(":", 1)[1].strip()
    value = value.lower()
    if not BARE_HASH_RE.match(value):
        raise BindingError(field, f"not bare 64-hex: {raw[:20]!r}")
    return value


def normalize_acting_hash(raw: Any) -> str:
    """Bare lowercase 64-hex acting hash (the 7 acting keys)."""
    return _normalize_bare_hash(raw, "acting_hash")


def normalize_card_hash(raw: Any) -> str:
    """Bare lowercase 64-hex full card digest (optional `card_hash`)."""
    return _normalize_bare_hash(raw, "card_hash")


def normalize_sid_id(raw: Any, *, strict: bool = False) -> str:
    """Underscore-form SID id.

    The registry's colon form (`sid:eco-voice-reception`) is refused by the
    schema and by session-context (contract diff D5); here it is normalised
    at the boundary with a warning, so an old registry keeps working and a
    new one can be strict (``strict=True`` refuses it instead).
    """
    if not isinstance(raw, str) or not raw.strip():
        raise BindingError("sid_id", "missing or not a string")
    value = raw.strip()
    if value.lower().startswith("sid:"):
        if strict:
            raise BindingError(
                "sid_id", "colon form refused; use sid_<slug> (contract D5)")
        log.warning("normalising colon-form SID id %r to underscore form "
                    "(contract D5: colon form is refused by the schema)", value)
        value = "sid_" + value.split(":", 1)[1]
    if len(value) > 96 or not SID_ID_RE.match(value):
        raise BindingError("sid_id", f"not sid_<slug>: {raw[:40]!r}")
    return value


def sid_id_from_card(card: dict | None) -> str | None:
    """SID id a card declares, if any (normalised). None when absent."""
    if not isinstance(card, dict):
        return None
    for key in ("sid_id", "sid"):
        raw = card.get(key)
        if isinstance(raw, str) and raw.strip():
            try:
                return normalize_sid_id(raw)
            except BindingError as e:
                log.warning("card carries an unusable SID id: %s", e)
                return None
    return None


# ---------------------------------------------------------------- timestamps

def unix_seconds(when: float | _dt.datetime | None = None) -> int:
    """Integer unix seconds: the only spelling of an instant in a record."""
    if when is None:
        return int(_dt.datetime.now(_dt.timezone.utc).timestamp())
    if isinstance(when, (int, float)):
        return int(when)
    dt = when if when.tzinfo else when.replace(tzinfo=_dt.timezone.utc)
    return int(dt.timestamp())


def parse_timestamp(raw: Any, field: str = "timestamp") -> int:
    """Boundary helper for tools: integer seconds or an RFC 3339 string.

    The record itself never accepts the string form (that is the amendment's
    whole point); this is for a command-line flag or an env var, where a human
    types a date.
    """
    if isinstance(raw, bool):
        raise BindingError(field, "boolean is not a timestamp")
    if isinstance(raw, int):
        if raw < 0:
            raise BindingError(field, "negative timestamp")
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if re.fullmatch(r"\d+", text):
            return int(text)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = _dt.datetime.fromisoformat(text)
        except ValueError:
            raise BindingError(field, f"not unix seconds or RFC 3339: {raw!r}") from None
        return unix_seconds(dt if dt.tzinfo else dt.replace(tzinfo=_dt.timezone.utc))
    raise BindingError(field, f"not unix seconds or RFC 3339: {raw!r}")


def rfc3339(seconds: int) -> str:
    """Human-readable rendering of unix seconds (logs and docs only)."""
    return _dt.datetime.fromtimestamp(int(seconds), _dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _parse_unix(raw: Any, field: str) -> int:
    """Record timestamps: integers only, booleans refused."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise BindingError("schema",
                           f"{field} must be an integer unix timestamp, got "
                           f"{type(raw).__name__}")
    if raw < 0:
        raise BindingError("schema", f"{field} must not be negative")
    return raw


def _now_unix(now: float | _dt.datetime | None) -> int:
    if now is None:
        return unix_seconds()
    if isinstance(now, _dt.datetime):
        return unix_seconds(now)
    return int(now)


# ---------------------------------------------------------------- canonical

def canonical_body(record: dict) -> bytes:
    """The exact bytes the signature covers (contract: sorted, compact, UTF-8).

    `signature` is the output and `carrier` is transport detail; both are
    excluded so moving a record between carriers does not require re-signing
    an identity. `purpose` in an invite token is inside these bytes.
    """
    body = {k: v for k, v in record.items() if k not in ("signature", "carrier")}
    return json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def body_sha256(record: dict) -> str:
    """Hex sha256 of the canonical body: handy as a short reference in logs."""
    return hashlib.sha256(canonical_body(record)).hexdigest()


# --------------------------------------------------------------------- keys

def _ed25519():
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: F401
            Ed25519PrivateKey, Ed25519PublicKey)
        return Ed25519PrivateKey, Ed25519PublicKey
    except ImportError:  # pragma: no cover - cryptography is a hard dep of tests
        raise RuntimeError("cryptography is required for identity bindings") from None


def identity_key_path(company: str | None = None, environ=None) -> str | None:
    """Where the company identity key lives (contract: HELIX_IDENTITY_KEY).

    Never the bundle key: a bundle rotation must not invalidate live
    bindings, and a binding leak must not hand over the publishing key.
    """
    env = environ if environ is not None else os.environ
    explicit = (env.get(IDENTITY_KEY_ENV) or "").strip()
    if explicit:
        return explicit
    name = (company or env.get(COMPANY_ENV) or "").strip()
    if not name:
        return None
    safe = re.sub(r"[^a-z0-9._-]", "", name.lower())
    if not safe:
        return None
    return os.path.join(IDENTITY_KEY_DIR, f"{safe}.ed25519.key")


def load_identity_key(path: str | None = None, company: str | None = None,
                      environ=None):
    """Load the company identity key, or None when it is not provisioned.

    Fail closed on a key file that other users can read: a signing key with
    mode 0644 is a leaked signing key, so it is refused rather than used.
    32 raw bytes or 64 hex characters are both accepted.
    """
    path = path or identity_key_path(company, environ)
    if not path:
        return None
    try:
        st = os.stat(path)
    except FileNotFoundError:
        log.info("no identity key at %s (canonical binding record will not be "
                 "published)", path)
        return None
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise BindingError("identity_key_permissions",
                           f"{path} is accessible beyond its owner (mode "
                           f"{stat.S_IMODE(st.st_mode):04o}); refusing to use it")
    with open(path, "rb") as fh:
        raw = fh.read()
    # Accept 64 hex (text, optional trailing newline) or exactly 32 raw bytes.
    # Do NOT blanket-strip the bytes: a random seed can legitimately begin or
    # end with a whitespace byte (0x20, 0x0a...), and stripping it would load a
    # different key and refuse the real one.
    hex_text = raw.strip()
    if re.fullmatch(rb"[0-9a-fA-F]{64}", hex_text):
        raw = bytes.fromhex(hex_text.decode())
    elif len(raw) == 33 and raw[-1:] in (b"\n", b"\r"):
        raw = raw[:-1]
    if len(raw) != 32:
        raise BindingError("identity_key_format",
                           f"{path} is not a 32-byte Ed25519 seed")
    Ed25519PrivateKey, _ = _ed25519()
    return Ed25519PrivateKey.from_private_bytes(raw)


def public_hex(private_key) -> str:
    from cryptography.hazmat.primitives import serialization
    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw).hex()


def signer_key_object(private_key) -> dict:
    """`signer_pubkey` as a key object, the same shape as `pubkey`."""
    return {"alg": "ed25519", "encoding": "hex", "value": public_hex(private_key)}


def signer_pubkey_hex(record: dict) -> str:
    """The hex inside a record's `signer_pubkey` object ("" when malformed)."""
    signer = record.get("signer_pubkey")
    if isinstance(signer, dict) and isinstance(signer.get("value"), str):
        return signer["value"]
    return ""


# ------------------------------------------------------------------ signing

def sign_binding_record(record: dict, private_key) -> dict:
    """Return the record with `signature` over its canonical body."""
    _ed25519()  # ensures the library is present
    out = {k: v for k, v in record.items() if k != "signature"}
    out["signer_pubkey"] = signer_key_object(private_key)
    out["signature"] = private_key.sign(canonical_body(out)).hex()
    return out


def build_binding_record(*, sid_id: str, card_id: str, acting_hash: str,
                         pubkey_value: str, private_key,
                         door: str = "browser",
                         pubkey_alg: str | None = None,
                         pubkey_encoding: str | None = None,
                         issued_at: int | None = None,
                         expires_at: int | None = None,
                         card_hash: str | None = None,
                         carrier: dict | None = None) -> dict:
    """Build and sign a canonical binding record.

    Defaults describe the browser door: the runtime key is the Nostr npub
    (`secp256k1-xonly` + bech32), while the signer is the Ed25519 company
    identity key. `issued_at`/`expires_at` are integer unix seconds.
    """
    if door not in DOORS:
        raise BindingError("door", f"unknown door {door!r}")
    if pubkey_alg is None:
        pubkey_alg = "secp256k1-xonly" if door == "browser" else "ed25519"
    if pubkey_encoding is None:
        pubkey_encoding = "bech32" if pubkey_alg == "secp256k1-xonly" else "hex"
    record = {
        "schema": BINDING_SCHEMA,
        "sid_id": normalize_sid_id(sid_id),
        "card_id": card_id,
        "acting_hash": normalize_acting_hash(acting_hash),
        "pubkey": {"alg": pubkey_alg, "encoding": pubkey_encoding,
                   "value": pubkey_value},
        "door": door,
        "issued_at": unix_seconds() if issued_at is None else int(issued_at),
        "signer_pubkey": signer_key_object(private_key),
    }
    if card_hash is not None:
        record["card_hash"] = normalize_card_hash(card_hash)
    if expires_at is not None:
        record["expires_at"] = int(expires_at)
    signed = sign_binding_record(record, private_key)
    if carrier is not None:
        signed["carrier"] = carrier
    validate_record(signed)
    return signed


# --------------------------------------------------------------- validation

def _validate_key_object(value: Any, field: str, algs, encodings) -> None:
    if not isinstance(value, dict) or set(value) != KEY_FIELDS:
        raise BindingError(field, "expected exactly {alg, encoding, value}")
    if value["alg"] not in algs:
        raise BindingError(field, f"unknown alg {value['alg']!r}")
    if value["encoding"] not in encodings:
        raise BindingError(field, f"unknown encoding {value['encoding']!r}")
    if not isinstance(value["value"], str) or not 16 <= len(value["value"]) <= 128:
        raise BindingError(field, "value must be 16..128 characters")


def validate_record(record: Any) -> dict:
    """Schema validation only (no signature, no card). Raises BindingError."""
    if not isinstance(record, dict):
        raise BindingError("schema", "record is not an object")
    if record.get("schema") != BINDING_SCHEMA:
        raise BindingError("schema",
                           f"unknown record schema {record.get('schema')!r}; "
                           f"expected {BINDING_SCHEMA}")
    extra = set(record) - BINDING_FIELDS
    if extra:
        raise BindingError("schema", f"unexpected fields: {sorted(extra)}")
    missing = BINDING_REQUIRED - set(record)
    if missing:
        raise BindingError("schema", f"missing fields: {sorted(missing)}")
    if not isinstance(record["sid_id"], str) or not SID_ID_RE.match(record["sid_id"]):
        raise BindingError("sid_id", f"not sid_<slug>: {record['sid_id']!r}")
    if len(record["sid_id"]) > 96:
        raise BindingError("sid_id", "longer than 96 characters")
    if not isinstance(record["card_id"], str) or not CARD_ID_RE.match(record["card_id"]):
        raise BindingError("card_id", f"not a card id: {record['card_id']!r}")
    if "card_hash" in record and (
            not isinstance(record["card_hash"], str)
            or not BARE_HASH_RE.match(record["card_hash"])):
        raise BindingError("card_hash", "must be bare lowercase 64-hex")
    if not isinstance(record["acting_hash"], str) or not BARE_HASH_RE.match(record["acting_hash"]):
        raise BindingError("acting_hash",
                           "must be bare lowercase 64-hex (no sha256: prefix)")
    _validate_key_object(record["pubkey"], "pubkey", PUBKEY_ALGS, PUBKEY_ENCODINGS)
    pubkey = record["pubkey"]
    if pubkey["alg"] == "secp256k1-xonly" and not pubkey["value"].startswith("npub1"):
        raise BindingError("pubkey", "secp256k1-xonly expects an npub1... value")
    if pubkey["alg"] == "ed25519" and not ED_HEX_RE.match(pubkey["value"]):
        raise BindingError("pubkey", "ed25519 expects lowercase 64-hex")
    if record["door"] not in DOORS:
        raise BindingError("door", f"unknown door {record['door']!r}")
    issued = _parse_unix(record["issued_at"], "issued_at")
    if "expires_at" in record:
        if _parse_unix(record["expires_at"], "expires_at") <= issued:
            raise BindingError("expires_at", "not after issued_at")
    _validate_key_object(record["signer_pubkey"], "signer_pubkey",
                         ("ed25519",), ("hex",))
    if not ED_HEX_RE.match(record["signer_pubkey"]["value"]):
        raise BindingError("signer_pubkey", "expected lowercase 64-hex Ed25519 public key")
    if not isinstance(record["signature"], str) or not SIG_RE.match(record["signature"]):
        raise BindingError("signature", "expected 128 lowercase hex")
    carrier = record.get("carrier")
    if carrier is not None:
        if not isinstance(carrier, dict) or set(carrier) - {"kind", "ref"}:
            raise BindingError("carrier", "expected {kind, ref}")
        if carrier.get("kind") not in ("nostr-kind0", "card-genesis", "registry-file"):
            raise BindingError("carrier", f"unknown carrier kind {carrier.get('kind')!r}")
    return record


def verify_record(record: Any, *, signer_pubkey_hex: str, card_id: str,
                  acting_hash: str, door: str = "browser",
                  now: float | _dt.datetime | None = None,
                  newest_issued_at: int | None = None,
                  max_skew: int = MAX_CLOCK_SKEW_SECONDS,
                  card_hash: str | None = None) -> dict:
    """Verify a binding record in the contract's order; fail at the first failure.

    `signer_pubkey_hex` is PINNED by the reader (provisioning), never taken
    from the record being validated; it is compared against the record's
    `signer_pubkey.value`. `card_id`/`acting_hash` come from the card the
    reader loaded, because a record can be old but a card cannot lie about
    its own bytes. When the record carries `card_hash` and the reader knows
    the card digest, they must agree. Returns the record on success.
    """
    validate_record(record)
    pinned = (signer_pubkey_hex or "").strip().lower()
    if not ED_HEX_RE.match(pinned):
        raise BindingError("signer_pinned", "verifier has no pinned signer key")
    signed_by = record["signer_pubkey"]["value"]
    if signed_by != pinned:
        raise BindingError("signer_pinned",
                           f"record signed by {signed_by[:16]}..., "
                           f"pinned {pinned[:16]}...")
    _, Ed25519PublicKey = _ed25519()
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pinned))
        key.verify(bytes.fromhex(record["signature"]), canonical_body(record))
    except Exception:
        raise BindingError("signature", "signature does not verify over the "
                                        "canonical body") from None
    if record["card_id"] != card_id:
        raise BindingError("card_id",
                           f"record names {record['card_id']!r}, card is {card_id!r}")
    if card_hash is not None and "card_hash" in record:
        if record["card_hash"] != normalize_card_hash(card_hash):
            raise BindingError("card_hash", "record pins a different card digest")
    if record["acting_hash"] != normalize_acting_hash(acting_hash):
        raise BindingError("acting_hash",
                           "record acting_hash does not match the card's")
    if record["door"] != door:
        raise BindingError("door",
                           f"record is for the {record['door']} door, reader is {door}")
    now_s = _now_unix(now)
    issued = _parse_unix(record["issued_at"], "issued_at")
    if issued - now_s > max_skew:
        raise BindingError("future_issued_at",
                           f"issued_at {issued} is ahead of the reader")
    if "expires_at" in record:
        if now_s >= _parse_unix(record["expires_at"], "expires_at"):
            raise BindingError("expired", f"expired at {record['expires_at']}")
    if newest_issued_at is not None:
        newest = _parse_unix(int(newest_issued_at), "newest_issued_at")
        if issued < newest:
            raise BindingError("stale", "a newer binding exists for this "
                                        "(sid_id, card_id, door)")
    return record


def newest_record(records: list[dict]) -> dict | None:
    """The newest binding wins (contract verification step 7)."""
    best, best_at = None, None
    for rec in records:
        try:
            at = _parse_unix(rec.get("issued_at"), "issued_at")
        except BindingError:
            continue
        if best_at is None or at > best_at:
            best, best_at = rec, at
    return best


# ----------------------------------------------------------- invite tokens

@dataclasses.dataclass
class InviteClaims:
    """What a verified invite token asserts (the invite gate acts on this)."""
    token_id: str
    purpose: str
    sid_id: str
    card_id: str
    acting_hash: str
    issued_at: int
    expires_at: int
    signer_pubkey: str


def build_invite_token(*, token_id: str, purpose: str, sid_id: str,
                       card_id: str, acting_hash: str, private_key,
                       issued_at: int | None = None,
                       expires_at: int | None = None,
                       ttl_seconds: int = 300,
                       card_hash: str | None = None,
                       carrier: dict | None = None) -> dict:
    """Build and sign `helix.invite-token/1`.

    `purpose` is part of the signed body on purpose: a binding signature can
    never be replayed as an invite, or an invite as a binding (contract D7).
    The token expires; there is no "valid forever" invite. Timestamps are
    integer unix seconds, like a binding record.
    """
    if purpose != INVITE_PURPOSE_CALL:
        raise BindingError("purpose", f"unknown invite purpose {purpose!r}")
    if not isinstance(token_id, str) or not TOKEN_ID_RE.match(token_id):
        raise BindingError("token_id",
                           "expected 1..128 chars of [A-Za-z0-9_.:-]")
    if not isinstance(card_id, str) or not CARD_ID_RE.match(card_id):
        raise BindingError("card_id", f"not a card id: {card_id!r}")
    issued = unix_seconds() if issued_at is None else int(issued_at)
    if expires_at is None:
        expires_at = issued + max(1, int(ttl_seconds))
    token = {
        "schema": INVITE_SCHEMA,
        "token_id": token_id,
        "purpose": purpose,
        "sid_id": normalize_sid_id(sid_id),
        "card_id": card_id,
        "acting_hash": normalize_acting_hash(acting_hash),
        "issued_at": issued,
        "expires_at": int(expires_at),
        "signer_pubkey": signer_key_object(private_key),
    }
    if card_hash is not None:
        token["card_hash"] = normalize_card_hash(card_hash)
    signed = dict(token)
    signed["signature"] = private_key.sign(canonical_body(signed)).hex()
    if carrier is not None:
        signed["carrier"] = carrier
    return signed


def verify_invite_token(token: Any, *, signer_pubkey_hex: str,
                        purpose: str = INVITE_PURPOSE_CALL,
                        now: float | _dt.datetime | None = None) -> InviteClaims:
    """Verify an invite token; refuse a binding record dressed as one."""
    if not isinstance(token, dict):
        raise BindingError("schema", "token is not an object")
    schema = token.get("schema")
    if schema != INVITE_SCHEMA:
        raise BindingError("schema",
                           f"not an invite token (schema {schema!r})")
    allowed = {"schema", "token_id", "purpose", "sid_id", "card_id",
               "card_hash", "acting_hash", "issued_at", "expires_at",
               "signer_pubkey", "signature", "carrier"}
    extra = set(token) - allowed
    if extra:
        raise BindingError("schema", f"unexpected fields: {sorted(extra)}")
    missing = allowed - {"carrier", "card_hash"} - set(token)
    if missing:
        raise BindingError("schema", f"missing fields: {sorted(missing)}")
    if token.get("purpose") != purpose:
        raise BindingError("purpose",
                           f"purpose {token.get('purpose')!r} is not {purpose!r}")
    if not isinstance(token["token_id"], str) or not TOKEN_ID_RE.match(token["token_id"]):
        raise BindingError("token_id",
                           "expected 1..128 chars of [A-Za-z0-9_.:-]")
    if not isinstance(token["card_id"], str) or not CARD_ID_RE.match(token["card_id"]):
        raise BindingError("card_id", f"not a card id: {token['card_id']!r}")
    if "card_hash" in token and (
            not isinstance(token["card_hash"], str)
            or not BARE_HASH_RE.match(token["card_hash"])):
        raise BindingError("card_hash", "must be bare lowercase 64-hex")
    if not isinstance(token["sid_id"], str) or not SID_ID_RE.match(token["sid_id"]):
        raise BindingError("sid_id", f"not sid_<slug>: {token['sid_id']!r}")
    if not isinstance(token["acting_hash"], str) or not BARE_HASH_RE.match(token["acting_hash"]):
        raise BindingError("acting_hash", "must be bare lowercase 64-hex")
    _validate_key_object(token["signer_pubkey"], "signer_pubkey",
                         ("ed25519",), ("hex",))
    if not SIG_RE.match(str(token.get("signature", ""))):
        raise BindingError("signature", "expected 128 lowercase hex")
    pinned = (signer_pubkey_hex or "").strip().lower()
    if not ED_HEX_RE.match(pinned):
        raise BindingError("signer_pinned", "verifier has no pinned signer key")
    if token["signer_pubkey"]["value"] != pinned:
        raise BindingError("signer_pinned", "signed by an unpinned key")
    _, Ed25519PublicKey = _ed25519()
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pinned)).verify(
            bytes.fromhex(token["signature"]), canonical_body(token))
    except Exception:
        raise BindingError("signature", "signature does not verify") from None
    issued = _parse_unix(token["issued_at"], "issued_at")
    expires = _parse_unix(token["expires_at"], "expires_at")
    if expires <= issued:
        raise BindingError("expires_at", "not after issued_at")
    now_s = _now_unix(now)
    # A token minted in the future is not valid yet. The same 300s skew as a
    # binding record: an honest clock can be a little ahead, never five
    # minutes of it.
    if issued - now_s > MAX_CLOCK_SKEW_SECONDS:
        raise BindingError("not_yet_valid",
                           f"issued_at {issued} is ahead of the reader "
                           f"({rfc3339(issued)})")
    if now_s >= expires:
        raise BindingError("expired", f"expired at {expires} ({rfc3339(expires)})")
    return InviteClaims(token_id=token["token_id"], purpose=token["purpose"],
                        sid_id=token["sid_id"], card_id=token["card_id"],
                        acting_hash=token["acting_hash"],
                        issued_at=issued, expires_at=expires,
                        signer_pubkey=token["signer_pubkey"]["value"])
