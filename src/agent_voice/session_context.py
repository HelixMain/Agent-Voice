"""Shared session context loaded at call start (round-3 blueprint).

One verified identity across messaging, phone, video, then transactions:
at startup the endpoint resolves, from the loaded CARD,

  * ``card_id``       — the card's own id (memory namespace suffix),
  * ``acting_hash``   — compiler-computed frontmatter hash, carried through
                        ``_load_card`` unchanged (never recomputed here;
                        re-derivation is the compiler's contract),
  * ``memory_namespace`` — ``mem/card/<card_id>/`` via the existing
                        NipaeClient list/set surface in card_memory.
                        (Minipae's newer ScopedClient / mem/oneagent/*
                        surface was not present in business/.venv at
                        adoption time, so oneagent slugs are NOT
                        hand-built here; revisit when the venv syncs.)

VoiceEndpoint logs this context at every call start and merges a fresh
per-call memory read-back (``CardMemory.load()`` on that namespace) into
the card copy that grounds the prompt. Memory remains best-effort: no
namespace / no substrate degrades to "no memory", never a failed call.

Assumed interface for the parallel OMO session-context contract: field
names above, resolved from agent-voice's side only. Optional hardening
via env: AGENT_VOICE_REQUIRE_ACTING_HASH=1 refuses to start without an
acting_hash; AGENT_VOICE_VERIFY_BINDING=1 additionally checks the kind:0
binding (card_binding.verify_binding) against the relays at startup.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from .card_memory import NAMESPACE_ROOT, card_id_for

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SessionContext:
    card_id: str = ""
    acting_hash: str | None = None
    memory_namespace: str | None = None
    npub: str | None = None
    pubkey_hex: str | None = None

    @property
    def acting_hash_present(self) -> bool:
        return bool(self.acting_hash)

    def policy_ok(self, require_acting_hash: bool = False) -> bool:
        """Startup policy: with require=True a card without acting_hash
        must not ground calls; otherwise absence only warns (the caller
        is responsible for logging/refusing)."""
        return not require_acting_hash or self.acting_hash_present

    def as_log_line(self, memory_keys: int | None = None) -> str:
        line = (f"card={self.card_id or '(none)'} "
                f"acting_hash={self.acting_hash[:16] + '…' if self.acting_hash else '(absent)'} "
                f"ns={self.memory_namespace or '(disabled)'}")
        if memory_keys is not None:
            line += f" memory_keys={memory_keys}"
        return line


def resolve_session_context(card: dict | None, *, npub: str | None = None,
                            pubkey_hex: str | None = None) -> SessionContext:
    """Resolve the shared session context from a loaded card dict."""
    card = card if isinstance(card, dict) else {}
    cid = card_id_for(card)
    raw_hash = card.get("acting_hash")
    acting_hash = str(raw_hash).strip() if isinstance(raw_hash, str) and raw_hash.strip() else None
    return SessionContext(
        card_id=cid,
        acting_hash=acting_hash,
        memory_namespace=f"{NAMESPACE_ROOT}/{cid}/" if cid else None,
        npub=npub,
        pubkey_hex=pubkey_hex,
    )
