"""Caller authentication policy for the signalling path (§7A, caller auth).

Three questions, answered in one place so every door (offer, answer, ICE,
resume, hangup) uses the same rule:

1. **Is the sender who they say they are?** Already answered upstream
   cryptographically: `parse_signal_verified` (agent-phone) walks the gift
   wrap -> seal -> rumor chain and returns the seal signer (BIP-340), never
   the throwaway outer wrap key. An envelope that fails that check is
   dropped before this module is consulted, and no media factory has run.
2. **Is this the same identity that opened the call/session?** Answered by
   the binding the endpoint keeps per call (`callers`) and per session
   (`SessionRecord.caller_hex`). A signal from another pubkey is refused
   with a structured reason.
3. **Does this identity act for this CARD?** Answered once at startup by
   the published kind:0 binding (`card_binding.binding_state`) and reused
   per call. A published binding that contradicts the CARD is fatal for
   calls; a missing one is only fatal when the operator requires it.

Environment:

- `AGENT_VOICE_VERIFY_BINDING` — default **on**. `0/false/no/off` turns the
  kind:0 check off, and that is accepted only for loopback experiments
  (all relays on 127.0.0.1/localhost) or with an explicit
  `AGENT_VOICE_ALLOW_UNVERIFIED_BINDING=1`. Anything else is an error, not
  a silent downgrade.
- `AGENT_VOICE_REQUIRE_ACTING_HASH=1` — a CARD without `acting_hash`, or a
  binding that cannot be checked, refuses calls instead of warning.

Refusal codes travel to the peer as a HANGUP with
`reason="refused:<code>"` — no new signal type, readable by the
one-layer browser caller, and carrying no SDP, session id or card data.
"""
from __future__ import annotations

import dataclasses
import logging
import os
from urllib.parse import urlparse

log = logging.getLogger(__name__)

REFUSAL_PREFIX = "refused:"

# Codes are stable strings: they end up in logs, tests and the caller page.
UNVERIFIED_SENDER = "unverified_sender"      # crypto check failed: no reply possible
WRONG_SENDER = "wrong_sender"                # call is bound to another pubkey
NO_BINDING = "no_binding"                    # signal for a call with no verified offer
LEGACY_WRAP = "legacy_wrap"                  # one-layer wrap rejected by policy
BINDING_MISMATCH = "binding_mismatch"        # npub claims a different CARD hash
BINDING_INVALID = "binding_invalid"          # record present, fails verification
BINDING_UNPINNED = "binding_unpinned"        # record present, no pinned signer
CARD_UNBOUND = "card_unbound"                # acting_hash required, CARD has none
CARD_MISSING = "card_missing"                # endpoint has no loaded CARD
BINDING_UNKNOWN = "binding_unknown"          # acting_hash required, unreachable
SESSION_OTHER_CALLER = "session_other_caller"  # resume from another identity

ALL_CODES = (
    UNVERIFIED_SENDER, WRONG_SENDER, NO_BINDING, LEGACY_WRAP,
    BINDING_MISMATCH, BINDING_INVALID, BINDING_UNPINNED, CARD_UNBOUND,
    CARD_MISSING, BINDING_UNKNOWN, SESSION_OTHER_CALLER,
)

VERIFY_ENV = "AGENT_VOICE_VERIFY_BINDING"
ALLOW_UNVERIFIED_ENV = "AGENT_VOICE_ALLOW_UNVERIFIED_BINDING"
REQUIRE_HASH_ENV = "AGENT_VOICE_REQUIRE_ACTING_HASH"

_OFF = {"0", "false", "no", "off"}
_ON = {"1", "true", "yes", "on"}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


def _flag(name: str, environ=None) -> bool:
    raw = (environ if environ is not None else os.environ).get(name, "")
    return str(raw).strip().lower() in _ON


def verify_binding_enabled(environ=None) -> bool:
    """Kind:0 binding verification. Default on; only explicit off is off.

    An unrecognised value stays ON: a typo must not silently downgrade
    identity checks.
    """
    raw = str((environ if environ is not None else os.environ)
              .get(VERIFY_ENV, "")).strip().lower()
    if raw in _OFF:
        return False
    if raw and raw not in _ON:
        log.warning("%s=%r not understood; keeping binding verification ON",
                    VERIFY_ENV, raw)
    return True


def is_loopback_relay(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def off_switch_error(relays, environ=None) -> str | None:
    """Why turning binding verification off is not allowed here (or None).

    The off switch is for loopback experiments only. A public relay plus
    `VERIFY_BINDING=0` is refused unless the operator also sets
    AGENT_VOICE_ALLOW_UNVERIFIED_BINDING=1, which is then logged loudly.
    """
    env = environ if environ is not None else os.environ
    if verify_binding_enabled(env):
        return None
    if _flag(ALLOW_UNVERIFIED_ENV, env):
        log.warning("%s=1: CARD binding verification disabled by explicit "
                    "override; caller identity is still verified per signal",
                    ALLOW_UNVERIFIED_ENV)
        return None
    relay_list = list(relays or [])
    if relay_list and all(is_loopback_relay(r) for r in relay_list):
        log.info("CARD binding verification off for loopback relays only")
        return None
    return (f"{VERIFY_ENV}=0 is only allowed for loopback experiments "
            f"(relays={relay_list or 'none'}) or with "
            f"{ALLOW_UNVERIFIED_ENV}=1")


@dataclasses.dataclass
class IdentityVerdict:
    """One decision about whether calls may proceed, and why."""
    allow: bool
    rule: str
    code: str = ""
    detail: str = ""

    @property
    def refusal_reason(self) -> str:
        return f"{REFUSAL_PREFIX}{self.code}" if self.code else ""


def verdict(binding: str | None, has_acting_hash: bool,
            verify_enabled: bool = True, require_hash: bool = False) -> IdentityVerdict:
    """Decide whether this endpoint may answer calls at all.

    `binding` is the startup result from `card_binding.binding_state`:
    "verified" | "mismatch" | "absent" | "unreachable" | None (not checked).

    Fail closed exactly where a claim exists to contradict:
    - a published binding that names another CARD hash -> refuse calls
    - nothing published: callers are still cryptographically verified per
      signal, so calls proceed and the rule is recorded as `nostr_only`,
      unless the operator required the hash.
    """
    if not verify_enabled:
        return IdentityVerdict(True, "binding_off")
    if not has_acting_hash:
        if require_hash:
            return IdentityVerdict(
                False, "card_unbound", CARD_UNBOUND,
                "card carries no acting_hash")
        return IdentityVerdict(True, "nostr_only",
                               detail="card carries no acting_hash")
    if binding == "verified":
        return IdentityVerdict(True, "binding_verified")
    if binding == "mismatch":
        return IdentityVerdict(
            False, "binding_mismatch", BINDING_MISMATCH,
            "published kind:0 names a different CARD acting_hash")
    if binding == "invalid":
        # A record exists and does not verify: corrupt or hostile, never a
        # reason to fall back to the weaker pre-contract carrier.
        return IdentityVerdict(
            False, "binding_invalid", BINDING_INVALID,
            "published canonical record failed verification")
    if binding == "unpinned":
        return IdentityVerdict(
            False, "binding_unpinned", BINDING_UNPINNED,
            "a published record is present but no signer key is pinned")
    if binding == "legacy":
        # Pre-contract carrier only (no canonical record yet). Readable and
        # still signed by the npub, but weaker than a record: allowed so
        # existing deployments keep answering, refused when the operator
        # requires the acting hash, and named in the logs.
        if require_hash:
            return IdentityVerdict(False, "legacy_binding", BINDING_UNKNOWN,
                                   "only the pre-contract carrier is published")
        return IdentityVerdict(True, "legacy_binding",
                               detail="pre-contract carrier, no canonical record")
    detail = f"binding state: {binding or 'not checked'}"
    if require_hash:
        return IdentityVerdict(False, "binding_unknown", BINDING_UNKNOWN, detail)
    return IdentityVerdict(True, "nostr_only", detail=detail)
