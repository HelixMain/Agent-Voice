"""Canonical agent identity binding (`helix.agent-identity-binding/1`).

One record for the triple `(sid_id, card_id, acting_hash)` plus the runtime
key that acts under it, per OMO `agent-os/contracts/agent-identity-binding`
(contract commit 9cf5108). The browser door publishes it inside the human
kind:0 metadata as `content.agent_voice_binding.record`.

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

Invite tokens (`helix.invite-token/1`) are defined here too, with `purpose`
inside the signed body so a binding signature can never be replayed as an
invite or the reverse. **No authorisation behaviour is wired to them yet**:
building and verifying a token is all this module does; call admission is a
separate, still-open decision.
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
    "schema", "sid_id", "card_id", "acting_hash", "pubkey", "door",
    "issued_at", "expires_at", "signer_pubkey", "signature", "carrier",
})
BINDING_REQUIRED = frozenset({
    "schema", "sid_id", "card_id", "acting_hash", "pubkey", "door",
    "issued_at", "signer_pubkey", "signature",
})

SID_ID_RE = re.compile(r"^sid_[a-z0-9][a-z0-9-]*$")
CARD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$")
BARE_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
ED_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SIG_RE = re.compile(r"^[0-9a-f]{128}$")
PUBKEY_ALGS = ("ed25519", "secp256k1-xonly")
PUBKEY_ENCODINGS = ("hex", "bech32")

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

def normalize_acting_hash(raw: Any) -> str:
    """Bare lowercase 64-hex from the two spellings in the wild.

    CARD.md frontmatter carries `sha256:<hex>`; records and JSON carry bare
    hex (contract diff D4). Stripping on read is what makes the two compare
    equal. Anything else is refused rather than coerced.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise BindingError("acting_hash", "missing or not a string")
    value = raw.strip()
    if value.lower().startswith("sha256:"):
        value = value.split(":", 1)[1].strip()
    value = value.lower()
    if not BARE_HASH_RE.match(value):
        raise BindingError("acting_hash", f"not bare 64-hex: {raw[:20]!r}")
    return value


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


def rfc3339(when: float | _dt.datetime | None = None) -> str:
    """RFC 3339 UTC with a Z suffix, second precision."""
    if when is None:
        dt = _dt.datetime.now(_dt.timezone.utc)
    elif isinstance(when, (int, float)):
        dt = _dt.datetime.fromtimestamp(when, _dt.timezone.utc)
    else:
        dt = when if when.tzinfo else when.replace(tzinfo=_dt.timezone.utc)
    return dt.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_time(raw: Any, field: str) -> _dt.datetime:
    if not isinstance(raw, str):
        raise BindingError("schema", f"{field} is not a string")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(text)
    except ValueError:
        raise BindingError("schema", f"{field} is not RFC 3339: {raw!r}") from None
    return dt if dt.tzinfo else dt.replace(tzinfo=_dt.timezone.utc)


# ---------------------------------------------------------------- canonical

def canonical_body(record: dict) -> bytes:
    """The exact bytes the signature covers (contract: sorted, compact, UTF-8).

    `signature` is the output and `carrier` is transport detail; both are
    excluded so moving a record between carriers does not require re-signing
    an identity.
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
        raw = fh.read().strip()
    if re.fullmatch(rb"[0-9a-fA-F]{64}", raw):
        raw = bytes.fromhex(raw.decode())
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


# ------------------------------------------------------------------ signing

def sign_binding_record(record: dict, private_key) -> dict:
    """Return the record with `signature` over its canonical body."""
    Ed25519PrivateKey, _ = _ed25519()  # ensures the library is present
    out = {k: v for k, v in record.items() if k != "signature"}
    out["signer_pubkey"] = out.get("signer_pubkey") or public_hex(private_key)
    out["signature"] = private_key.sign(canonical_body(out)).hex()
    return out


def build_binding_record(*, sid_id: str, card_id: str, acting_hash: str,
                         pubkey_value: str, private_key,
                         door: str = "browser",
                         pubkey_alg: str | None = None,
                         pubkey_encoding: str | None = None,
                         issued_at: str | None = None,
                         expires_at: str | None = None,
                         carrier: dict | None = None) -> dict:
    """Build and sign a canonical binding record.

    Defaults describe the browser door: the runtime key is the Nostr npub
    (`secp256k1-xonly` + bech32), while the signer is the Ed25519 company
    identity key.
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
        "issued_at": issued_at or rfc3339(),
        "signer_pubkey": public_hex(private_key),
    }
    if expires_at is not None:
        record["expires_at"] = expires_at
    signed = sign_binding_record(record, private_key)
    if carrier is not None:
        signed["carrier"] = carrier
    validate_record(signed)
    return signed


# --------------------------------------------------------------- validation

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
    if not isinstance(record["acting_hash"], str) or not BARE_HASH_RE.match(record["acting_hash"]):
        raise BindingError("acting_hash",
                           "must be bare lowercase 64-hex (no sha256: prefix)")
    pubkey = record["pubkey"]
    if not isinstance(pubkey, dict) or set(pubkey) != {"alg", "encoding", "value"}:
        raise BindingError("pubkey", "expected exactly {alg, encoding, value}")
    if pubkey["alg"] not in PUBKEY_ALGS:
        raise BindingError("pubkey", f"unknown alg {pubkey['alg']!r}")
    if pubkey["encoding"] not in PUBKEY_ENCODINGS:
        raise BindingError("pubkey", f"unknown encoding {pubkey['encoding']!r}")
    if not isinstance(pubkey["value"], str) or not 16 <= len(pubkey["value"]) <= 128:
        raise BindingError("pubkey", "value must be 16..128 characters")
    if pubkey["alg"] == "secp256k1-xonly" and not pubkey["value"].startswith("npub1"):
        raise BindingError("pubkey", "secp256k1-xonly expects an npub1... value")
    if pubkey["alg"] == "ed25519" and not re.fullmatch(r"[0-9a-f]{64}", pubkey["value"]):
        raise BindingError("pubkey", "ed25519 expects lowercase 64-hex")
    if record["door"] not in DOORS:
        raise BindingError("door", f"unknown door {record['door']!r}")
    _parse_time(record["issued_at"], "issued_at")
    if "expires_at" in record:
        if _parse_time(record["expires_at"], "expires_at") <= _parse_time(record["issued_at"], "issued_at"):
            raise BindingError("expires_at", "not after issued_at")
    if not isinstance(record["signer_pubkey"], str) or not ED_HEX_RE.match(record["signer_pubkey"]):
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
                  newest_issued_at: str | None = None,
                  max_skew: int = MAX_CLOCK_SKEW_SECONDS) -> dict:
    """Verify a binding record in the contract's order; fail at the first failure.

    `signer_pubkey_hex` is PINNED by the reader (provisioning), never taken
    from the record being validated. `card_id`/`acting_hash` come from the
    card the reader loaded, because a record can be old but a card cannot lie
    about its own bytes. Returns the record on success.
    """
    validate_record(record)
    pinned = (signer_pubkey_hex or "").strip().lower()
    if not ED_HEX_RE.match(pinned):
        raise BindingError("signer_pinned", "verifier has no pinned signer key")
    if record["signer_pubkey"] != pinned:
        raise BindingError("signer_pinned",
                           f"record signed by {record['signer_pubkey'][:16]}..., "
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
    if record["acting_hash"] != normalize_acting_hash(acting_hash):
        raise BindingError("acting_hash",
                           "record acting_hash does not match the card's")
    if record["door"] != door:
        raise BindingError("door",
                           f"record is for the {record['door']} door, reader is {door}")
    now_dt = (_dt.datetime.fromtimestamp(now, _dt.timezone.utc)
              if isinstance(now, (int, float)) else
              (now if isinstance(now, _dt.datetime) else _dt.datetime.now(_dt.timezone.utc)))
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=_dt.timezone.utc)
    issued = _parse_time(record["issued_at"], "issued_at")
    if (issued - now_dt).total_seconds() > max_skew:
        raise BindingError("future_issued_at",
                           f"issued_at {record['issued_at']} is ahead of the reader")
    if "expires_at" in record:
        if now_dt >= _parse_time(record["expires_at"], "expires_at"):
            raise BindingError("expired", f"expired at {record['expires_at']}")
    if newest_issued_at is not None:
        newest = _parse_time(newest_issued_at, "newest_issued_at")
        if issued < newest:
            raise BindingError("stale", "a newer binding exists for this "
                                        "(sid_id, card_id, door)")
    return record


def newest_record(records: list[dict]) -> dict | None:
    """The newest binding wins (contract verification step 7)."""
    best, best_at = None, None
    for rec in records:
        try:
            at = _parse_time(rec.get("issued_at"), "issued_at")
        except BindingError:
            continue
        if best_at is None or at > best_at:
            best, best_at = rec, at
    return best


# ----------------------------------------------------------- invite tokens

@dataclasses.dataclass
class InviteClaims:
    """What a verified invite token asserts. Nothing acts on it yet."""
    token_id: str
    purpose: str
    sid_id: str
    card_id: str
    acting_hash: str
    issued_at: str
    expires_at: str
    signer_pubkey: str


def build_invite_token(*, token_id: str, purpose: str, sid_id: str,
                       card_id: str, acting_hash: str, private_key,
                       issued_at: str | None = None,
                       expires_at: str | None = None,
                       ttl_seconds: int = 300,
                       carrier: dict | None = None) -> dict:
    """Build and sign `helix.invite-token/1`.

    `purpose` is part of the signed body on purpose: a binding signature can
    never be replayed as an invite, or an invite as a binding (contract D7).
    The token expires; there is no "valid forever" invite.
    """
    if purpose != INVITE_PURPOSE_CALL:
        raise BindingError("purpose", f"unknown invite purpose {purpose!r}")
    issued = issued_at or rfc3339()
    if expires_at is None:
        base = _parse_time(issued, "issued_at")
        expires_at = rfc3339(base + _dt.timedelta(seconds=max(1, int(ttl_seconds))))
    record = {
        "schema": INVITE_SCHEMA,
        "token_id": token_id,
        "purpose": purpose,
        "sid_id": normalize_sid_id(sid_id),
        "card_id": card_id,
        "acting_hash": normalize_acting_hash(acting_hash),
        "issued_at": issued,
        "expires_at": expires_at,
        "signer_pubkey": public_hex(private_key),
    }
    signed = dict(record)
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
               "acting_hash", "issued_at", "expires_at", "signer_pubkey",
               "signature", "carrier"}
    extra = set(token) - allowed
    if extra:
        raise BindingError("schema", f"unexpected fields: {sorted(extra)}")
    missing = allowed - {"carrier"} - set(token)
    if missing:
        raise BindingError("schema", f"missing fields: {sorted(missing)}")
    if token.get("purpose") != purpose:
        raise BindingError("purpose",
                           f"purpose {token.get('purpose')!r} is not {purpose!r}")
    if not isinstance(token["card_id"], str) or not CARD_ID_RE.match(token["card_id"]):
        raise BindingError("card_id", f"not a card id: {token['card_id']!r}")
    if not isinstance(token["sid_id"], str) or not SID_ID_RE.match(token["sid_id"]):
        raise BindingError("sid_id", f"not sid_<slug>: {token['sid_id']!r}")
    if not isinstance(token["acting_hash"], str) or not BARE_HASH_RE.match(token["acting_hash"]):
        raise BindingError("acting_hash", "must be bare lowercase 64-hex")
    if not SIG_RE.match(str(token.get("signature", ""))):
        raise BindingError("signature", "expected 128 lowercase hex")
    pinned = (signer_pubkey_hex or "").strip().lower()
    if not ED_HEX_RE.match(pinned):
        raise BindingError("signer_pinned", "verifier has no pinned signer key")
    if token["signer_pubkey"] != pinned:
        raise BindingError("signer_pinned", "signed by an unpinned key")
    _, Ed25519PublicKey = _ed25519()
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pinned)).verify(
            bytes.fromhex(token["signature"]), canonical_body(token))
    except Exception:
        raise BindingError("signature", "signature does not verify") from None
    issued = _parse_time(token["issued_at"], "issued_at")
    expires = _parse_time(token["expires_at"], "expires_at")
    if expires <= issued:
        raise BindingError("expires_at", "not after issued_at")
    now_dt = (_dt.datetime.fromtimestamp(now, _dt.timezone.utc)
              if isinstance(now, (int, float))
              else (now if isinstance(now, _dt.datetime)
                    else _dt.datetime.now(_dt.timezone.utc)))
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=_dt.timezone.utc)
    if now_dt >= expires:
        raise BindingError("expired", f"expired at {token['expires_at']}")
    return InviteClaims(token_id=token["token_id"], purpose=token["purpose"],
                        sid_id=token["sid_id"], card_id=token["card_id"],
                        acting_hash=token["acting_hash"],
                        issued_at=token["issued_at"],
                        expires_at=token["expires_at"],
                        signer_pubkey=token["signer_pubkey"])
