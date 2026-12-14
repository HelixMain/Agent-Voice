"""Authorisation at the browser signalling door: may this caller open a call?

`caller_auth.py` answers **who** the caller is (BIP-340 over the gift-wrap ->
seal chain). This module answers the next question: **may this verified caller
start a call at all**? A verified npub that holds no valid
``helix.invite-token/1`` is refused with a named, counted code when the gate is
on. Authentication without authorisation is why an npub leak used to be enough
to place a call.

The gate is checked before any answer, media object, peer connection, session
record, greeting or caller-binding row exists, so a refusal leaves nothing
behind. It reuses ``identity_binding.verify_invite_token`` with the **same
pinned per-company Ed25519 signer** used for the kind:0 binding record.

Environment
-----------

``AGENT_VOICE_REQUIRE_INVITE``
    ``1/true/yes/on`` enforces the gate. **Default is off**, and the reasons are
    honest: OMO owns token issuance and there is no issuance path for real
    customers yet, so defaulting to on would refuse every legitimate caller
    without giving anyone a way to get a token. An unrecognised value fails
    closed (the gate stays on) so a typo never silently downgrades admission.

``AGENT_VOICE_ALLOW_UNINVITED_CALLS``
    The documented off switch while the gate is on: ``1`` lets calls without a
    token through **only when every relay is loopback**, for local
    experiments. On a public relay it is refused at startup unless the explicit
    ``AGENT_VOICE_ALLOW_UNINVITED_ANYWHERE=1`` override is also set.

Replay ledger
-------------

A single-use token id ledger lives in this process only, bounded to
``MAX_LEDGER_ENTRIES`` and pruned once the token's own expiry has passed. A
replayed token is refused as ``invite_replayed``. The honest limit: the ledger
is **not durable**. A process restart forgets which token ids were used, so an
unexpired token can be replayed once after a restart. Making that durable needs
new storage (a decision above this repo); until then the in-process refusal is
what exists and is named as such in docs/invite-gate.md.
"""
from __future__ import annotations

import dataclasses
import logging
import os

from . import caller_auth as auth
from . import identity_binding as idb

log = logging.getLogger(__name__)

REQUIRE_ENV = "AGENT_VOICE_REQUIRE_INVITE"
ALLOW_UNINVITED_ENV = "AGENT_VOICE_ALLOW_UNINVITED_CALLS"
ALLOW_UNINVITED_ANYWHERE_ENV = "AGENT_VOICE_ALLOW_UNINVITED_ANYWHERE"

# Stable refusal codes: logged, counted in VoiceEndpoint.refusal_counts and
# shown to the caller as `refused:<code>` (same shape as caller auth codes).
INVITE_ABSENT = "invite_absent"
INVITE_MALFORMED = "invite_malformed"
INVITE_INVALID_SIGNATURE = "invite_invalid_signature"
INVITE_EXPIRED = "invite_expired"
INVITE_NOT_YET_VALID = "invite_not_yet_valid"
INVITE_WRONG_PURPOSE = "invite_wrong_purpose"
INVITE_UNPINNED_SIGNER = "invite_unpinned_signer"
INVITE_REPLAYED = "invite_replayed"
INVITE_WRONG_SID = "invite_wrong_sid"
INVITE_WRONG_CARD = "invite_wrong_card"
INVITE_WRONG_ACTING_HASH = "invite_wrong_acting_hash"
INVITE_LEDGER_FULL = "invite_ledger_full"

ALL_CODES = (
    INVITE_ABSENT, INVITE_MALFORMED, INVITE_INVALID_SIGNATURE,
    INVITE_EXPIRED, INVITE_NOT_YET_VALID, INVITE_WRONG_PURPOSE,
    INVITE_UNPINNED_SIGNER, INVITE_REPLAYED, INVITE_WRONG_SID,
    INVITE_WRONG_CARD, INVITE_WRONG_ACTING_HASH, INVITE_LEDGER_FULL,
)

# BindingError code -> door refusal code. Anything not here is malformed:
# a token the reader cannot even parse is not evidence of anything.
_CODE_MAP = {
    "schema": INVITE_MALFORMED,
    "token_id": INVITE_MALFORMED,
    "card_id": INVITE_MALFORMED,
    "sid_id": INVITE_MALFORMED,
    "acting_hash": INVITE_MALFORMED,
    "card_hash": INVITE_MALFORMED,
    "signer_pubkey": INVITE_MALFORMED,
    "expires_at": INVITE_MALFORMED,
    "signature": INVITE_INVALID_SIGNATURE,
    "signer_pinned": INVITE_UNPINNED_SIGNER,
    "purpose": INVITE_WRONG_PURPOSE,
    "expired": INVITE_EXPIRED,
    "not_yet_valid": INVITE_NOT_YET_VALID,
}

_ON = {"1", "true", "yes", "on"}
_OFF = {"0", "false", "no", "off"}


def _flag(name: str, environ=None) -> bool:
    raw = (environ if environ is not None else os.environ).get(name, "")
    return str(raw).strip().lower() in _ON


def invite_required(environ=None) -> bool:
    """Whether callers must present an invite. Default off; a typo stays on."""
    raw = str((environ if environ is not None else os.environ)
              .get(REQUIRE_ENV, "")).strip().lower()
    if not raw:
        return False
    if raw in _OFF:
        return False
    if raw in _ON:
        return True
    log.warning("%s=%r not understood; refusing callers without a valid "
                "invite (fail closed). Set 0/false/no/off to disable it "
                "explicitly.", REQUIRE_ENV, raw)
    return True


def uninvited_allowed(relays, environ=None) -> tuple[bool, str | None]:
    """The loopback-only off switch for an enabled gate.

    Returns ``(allowed, error)``. ``error`` means the operator asked for an
    off switch that is not allowed here, and startup must refuse.
    """
    env = environ if environ is not None else os.environ
    if not invite_required(env):
        return False, None
    if not _flag(ALLOW_UNINVITED_ENV, env):
        return False, None
    if _flag(ALLOW_UNINVITED_ANYWHERE_ENV, env):
        log.warning("%s=1: invite gate disabled on public relays by explicit "
                    "override; any verified caller may open a call.",
                    ALLOW_UNINVITED_ANYWHERE_ENV)
        return True, None
    relay_list = list(relays or [])
    if relay_list and all(auth.is_loopback_relay(r) for r in relay_list):
        log.warning("%s=1 with loopback relays only: invite gate off for local "
                    "experiments; any verified caller may open a call.",
                    ALLOW_UNINVITED_ENV)
        return True, None
    return False, (f"{ALLOW_UNINVITED_ENV}=1 is only allowed for loopback "
                   f"experiments (relays={relay_list or 'none'}) or with "
                   f"{ALLOW_UNINVITED_ANYWHERE_ENV}=1")


def gate_required(relays, environ=None) -> tuple[bool, str | None]:
    """Final startup decision: is the invite gate enforced? Plus policy error."""
    allowed, error = uninvited_allowed(relays, environ)
    if error:
        return False, error
    return invite_required(environ) and not allowed, None


@dataclasses.dataclass(frozen=True)
class InviteIdentity:
    """The identity this door resolves for a call: what a token must match."""
    sid_id: str
    card_id: str
    acting_hash: str


@dataclasses.dataclass(frozen=True)
class InviteDecision:
    allow: bool
    code: str = ""
    detail: str = ""

    @property
    def refusal_reason(self) -> str:
        return f"{auth.REFUSAL_PREFIX}{self.code}" if self.code else ""


class InviteGate:
    """Single-use invite-token gate for the browser door.

    One instance per endpoint process: the replay ledger is shared by every
    call, which is what makes a token single-use across calls rather than per
    connection.
    """

    MAX_LEDGER_ENTRIES = 4096

    def __init__(self, *, pinned_signer_hex: str,
                 identity: InviteIdentity | None = None,
                 required: bool = True):
        self.required = bool(required)
        self.pinned_signer_hex = (pinned_signer_hex or "").strip().lower()
        self.identity = identity
        self._used: dict[str, int] = {}
        if not self.required:
            self.identity = identity
            return
        if not idb.ED_HEX_RE.match(self.pinned_signer_hex):
            raise idb.BindingError(
                "signer_pinned",
                f"{REQUIRE_ENV} needs the pinned per-company Ed25519 signer "
                f"(HELIX_IDENTITY_KEY); none is provisioned")
        if identity is None:
            raise idb.BindingError(
                "identity",
                f"{REQUIRE_ENV} needs this door's sid_id, card_id and "
                "acting_hash to compare a token against")
        self.identity = InviteIdentity(
            sid_id=idb.normalize_sid_id(identity.sid_id),
            card_id=self._card_id(identity.card_id),
            acting_hash=idb.normalize_acting_hash(identity.acting_hash),
        )

    @staticmethod
    def _card_id(raw: str) -> str:
        if not isinstance(raw, str) or not idb.CARD_ID_RE.match(raw):
            raise idb.BindingError("card_id", f"not a card id: {raw!r}")
        return raw

    @property
    def used_count(self) -> int:
        """Token ids currently held in the replay ledger (tests and logs)."""
        return len(self._used)

    def _prune(self, now_s: int) -> None:
        if not self._used:
            return
        stale = [token_id for token_id, expires in self._used.items()
                 if expires <= now_s]
        for token_id in stale:
            del self._used[token_id]

    def admit(self, token, *, now=None) -> InviteDecision:
        """Decide whether a token admits this call. Never raises for a bad token."""
        if not self.required:
            return InviteDecision(True, detail="invite gate off")
        if token is None:
            return InviteDecision(False, INVITE_ABSENT,
                                  "the offer carries no invite token")
        if not isinstance(token, dict):
            return InviteDecision(False, INVITE_MALFORMED,
                                  f"invite is {type(token).__name__}, not an object")
        now_s = idb.unix_seconds(now)
        self._prune(now_s)
        try:
            claims = idb.verify_invite_token(
                token, signer_pubkey_hex=self.pinned_signer_hex, now=now)
        except idb.BindingError as e:
            code = _CODE_MAP.get(e.code, INVITE_MALFORMED)
            return InviteDecision(False, code, str(e))
        except Exception as e:  # a crash in parsing is a refusal, never a call
            return InviteDecision(False, INVITE_MALFORMED,
                                  f"token could not be read: {e}")
        assert self.identity is not None  # required=True guarantees it
        if claims.sid_id != self.identity.sid_id:
            return InviteDecision(
                False, INVITE_WRONG_SID,
                f"token names {claims.sid_id}, door is {self.identity.sid_id}")
        if claims.card_id != self.identity.card_id:
            return InviteDecision(
                False, INVITE_WRONG_CARD,
                f"token names {claims.card_id}, door is {self.identity.card_id}")
        if claims.acting_hash != self.identity.acting_hash:
            return InviteDecision(
                False, INVITE_WRONG_ACTING_HASH,
                "token was minted for a different CARD acting_hash")
        if claims.token_id in self._used:
            return InviteDecision(
                False, INVITE_REPLAYED,
                f"token {claims.token_id!r} was already used")
        if len(self._used) >= self.MAX_LEDGER_ENTRIES:
            # Fail closed rather than evict an unexpired id: eviction would
            # quietly make an already-used token replayable.
            return InviteDecision(
                False, INVITE_LEDGER_FULL,
                f"replay ledger full ({self.MAX_LEDGER_ENTRIES} live token ids)")
        self._used[claims.token_id] = claims.expires_at
        return InviteDecision(True, detail=f"invite {claims.token_id!r} accepted")
