"""Entry point for the agent-voice endpoint — `python3 -m agent_voice`.

Config (env):
    AGENT_VOICE_SECKEY   hex 32-byte nostr seckey. If unset it is read from the
                         state file, or generated once and persisted there.
    AGENT_VOICE_STATE    state dir (default: ~/.agent-voice)
    AGENT_VOICE_RELAYS   comma-separated relay URLs
                         (default: wss://nos.lol,wss://relay.primal.net,
                         wss://relay.damus.io)
    AGENT_VOICE_CARD     path to card.json or CARD.md. CARD.md machine anchors
                         are read into the same acting-layer card used to ground
                         the voice prompt.
    AGENT_VOICE_BACKEND  "deepseek" (provider resolved from LLM_* env) or "echo"
    AGENT_VOICE_HTTP_PORT  optional HTTP bridge port (loopback bind only)
    AGENT_VOICE_HTTP_BRIDGE  `loopback` | `off`; unset = legacy (port governs);
                         invalid value fails closed (refuses to start)

Minipae memory env is read by minipae's NipaeClient via card_memory, not by
agent-voice directly: NIPAE_NSEC (hex or nsec1), NIPAE_OWNER (pubkey hex,
npub1 also accepted), NIPAE_RELAYS (comma-separated). NIPAE_NAMESPACE is
NOT read: the memory namespace derives from the card id
(mem/card/<card_id>/, see session_context.py).

LLM provider: LLM_BASE_URL / LLM_API_KEY / LLM_MODEL — see pipeline.py.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

log = logging.getLogger("agent_voice")

# Primary + fallback relays: nos.lol first (lowest measured signaling
# latency), then primal and damus. Comma-joined because the default drops
# into the same AGENT_VOICE_RELAYS .split(",") path.
DEFAULT_RELAY = "wss://nos.lol,wss://relay.primal.net,wss://relay.damus.io"


def _http_bridge_decision(port_env: str) -> tuple[bool, str]:
    """Decide the HTTP bridge from AGENT_VOICE_HTTP_PORT + AGENT_VOICE_HTTP_BRIDGE.

    Provisioned contract (Helixmain/OMO): AGENT_VOICE_HTTP_BRIDGE is
    `loopback` or `off`; an invalid value fails closed (returns
    (False, 'invalid')) and _main refuses to start. `off` disables the
    bridge even when a port is set. Unset keeps legacy behaviour: the
    bridge runs iff AGENT_VOICE_HTTP_PORT is set (it only ever binds
    127.0.0.1, see http_server.start_http_server). Returns (enabled, why).
    """
    mode = os.environ.get("AGENT_VOICE_HTTP_BRIDGE", "").strip().lower()
    if mode == "":
        if port_env:
            return (True, "legacy: AGENT_VOICE_HTTP_PORT governs")
        return (False, "no AGENT_VOICE_HTTP_PORT")
    if mode == "off":
        return (False, "AGENT_VOICE_HTTP_BRIDGE=off")
    if mode == "loopback":
        if port_env:
            return (True, "loopback bridge via AGENT_VOICE_HTTP_PORT")
        return (False, "loopback requested but no AGENT_VOICE_HTTP_PORT")
    return (False, "invalid")


def _load_or_create_seckey(state_dir: Path) -> bytes:
    env = os.environ.get("AGENT_VOICE_SECKEY", "").strip()
    if env:
        return bytes.fromhex(env)
    keyfile = state_dir / "seckey"
    if keyfile.exists():
        return bytes.fromhex(keyfile.read_text().strip())
    import secrets
    sk = secrets.token_bytes(32)
    state_dir.mkdir(parents=True, exist_ok=True)
    keyfile.write_text(sk.hex())
    os.chmod(keyfile, 0o600)
    log.info("generated a new identity; saved to %s (0600)", keyfile)
    return sk


# ---------------------------------------------------------------------------
# Card format compatibility table
#
# A card is labelled by its `format` key. In CARD.md it lives in the YAML
# frontmatter; the compiled machine view (card.json) does NOT carry it, so the
# production voice path — which loads card.json — cannot be validated by the
# format string alone. We therefore:
#   * reject, fail closed, when the format is PRESENT and unsupported, and
#   * warn loudly when it is ABSENT (the card.json case), so the gap shows up
#     in the log rather than silently grounding calls on an unlabelled card.
#
# card-protocol's settled current format is `business-card/0.2`; this agent
# grounds on it as the primary path. `business-card/0.1` remains supported as
# a legacy read-only path. The two formats differ in where identity lives:
# 0.2 carries Identity as human-readable bullets (no identity_value anchor),
# while 0.1 identity_value anchors are authoritative — _load_card branches
# on the frontmatter format accordingly. Any other present format fails
# closed. See agent-os/contracts/card-format-compatibility.md.
# ---------------------------------------------------------------------------
CARD_FORMAT_CURRENT = "business-card/0.2"
CARD_FORMAT_LEGACY = "business-card/0.1"
CARD_FORMAT_SUPPORTED = frozenset({CARD_FORMAT_CURRENT, CARD_FORMAT_LEGACY})
CARD_FORMAT_KNOWN_UNSUPPORTED = frozenset()


def validate_card_format(card: dict, card_path: str = "<card>") -> str | None:
    """Validate a loaded card's `format` field.

    Returns the format string when present. Raises ValueError on a
    present-but-unsupported format (fail closed). Returns None and logs a loud
    warning when the format is absent.
    """
    fmt = card.get("format")
    if fmt is None:
        log.warning(
            "card %s carries no `format` field — cannot confirm it is a "
            "supported version (%s). Grounding on it anyway; compile the card "
            "with the helixmain compiler so its CARD.md is labelled.",
            card_path, ", ".join(sorted(CARD_FORMAT_SUPPORTED)))
        return None
    if fmt in CARD_FORMAT_SUPPORTED:
        return fmt
    if fmt in CARD_FORMAT_KNOWN_UNSUPPORTED:
        raise ValueError(
            f"card at {card_path} declares format '{fmt}', a known upstream "
            f"format this voice agent does not support yet (supports: "
            f"{', '.join(sorted(CARD_FORMAT_SUPPORTED))}). Refusing to load — a "
            "mismatch would ground calls on fields the agent cannot interpret. "
            "See agent-os/contracts/card-format-compatibility.md.")
    raise ValueError(
        f"card at {card_path} declares unknown format '{fmt}'. Supported: "
        f"{', '.join(sorted(CARD_FORMAT_SUPPORTED))}. Refusing to load.")


def _load_card(card_path: str) -> dict:
    """Load a card from either a .json file or a CARD.md file.

    .json  — parsed directly; must have offerings/identity/voice at top level.
    .md    — YAML frontmatter plus protocol machine anchors. Anchors preserve
             the compiler's structured acting-layer data for prompt grounding.
             Identity branches on format: 0.2 reads Identity bullets, 0.1
             reads identity_value anchors (bullets as fallback).

    Either way the card's `format` is validated (fail closed on a present but
    unsupported format; warn when absent) — see validate_card_format.
    """
    if card_path.endswith(".json"):
        with open(card_path) as f:
            card = json.load(f)
    else:
        # CARD.md path
        try:
            import yaml
        except ImportError:
            raise RuntimeError("pyyaml required to load CARD.md — use a .json card instead")
        with open(card_path) as f:
            text = f.read()
        if not text.startswith("---"):
            raise ValueError(f"CARD.md at {card_path} has no YAML frontmatter")
        _, fm, body = text.split("---", 2)
        card = yaml.safe_load(fm)
        card = card or {}
        # CARD.md machine anchors are the lossless structured representation
        # emitted beside human-readable bullets. Only acting-layer fields are
        # loaded; appendix/provenance text is intentionally not quotable.
        anchors = {"identity_value": [], "offering": [], "policy": [], "knowledge": []}
        # raw_decode (not a non-greedy regex) so nested objects and strings
        # containing '}' inside an anchor payload parse correctly. A malformed
        # acting-layer anchor fails closed, like an unsupported format.
        # Tags are matched by base name, so the settled plain form
        # (`<!-- machine:offering {...} -->`, no @version suffix) and any
        # `@n` suffixed variant both load through this one path.
        decoder = json.JSONDecoder()
        for m in re.finditer(r"<!-- machine:([\w@.-]+) (\{)", body):
            tag = m.group(1)
            base = tag.split("@", 1)[0]
            if base not in anchors:
                continue
            try:
                obj, _end = decoder.raw_decode(body, m.start(2))
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid CARD.md machine anchor {tag}: {exc}") from exc
            anchors[base].append(obj)
        # Identity source branches on the frontmatter format:
        #   0.2 (current): no identity_value anchor is emitted; Identity is
        #                  human-readable `**Label:** value` bullets.
        #   0.1 (legacy):  identity_value anchors are authoritative;
        #                  bullets are only a fallback when no anchor exists.
        anchor_ident = {item["key"]: item["text"] for item in anchors["identity_value"]
                        if isinstance(item, dict) and "key" in item and "text" in item}
        bullet_ident = {}
        identity_section = re.search(r"^## Identity\s*\n(.*?)(?=^## |\Z)", body, re.M | re.S)
        if identity_section:
            for label, value in re.findall(r"^- \*\*([^*]+):\*\*\s*(.+)$", identity_section.group(1), re.M):
                key = re.sub(r"[^a-z0-9]+", "_", label.strip().lower()).strip("_")
                if key:
                    bullet_ident[key] = value.strip()
        if card.get("format") == CARD_FORMAT_CURRENT:
            ident = bullet_ident or anchor_ident
            # 0.2 emitter semantics (settled with card-protocol):
            #   * Tagline is NOT a bullet — it is a `> tagline` blockquote
            #     under the # Title. Only fill tagline if no bullet gave one.
            #   * Pitch bullet slug is `pitch`; the JSON/prompt key this
            #     agent consumes is `elevator_pitch`.
            #   * Address slug maps to JSON `location`; Source slug maps to
            #     JSON `website`. (Parsed data only — the voice prompt does
            #     not consume location/website/mission/founded/values/
            #     phone/email/timezone yet; see pipeline.py.)
            if not ident.get("tagline"):
                head = re.split(r"(?m)^## ", body, maxsplit=1)[0]
                quote = [ln.lstrip("> ").strip() for ln in head.splitlines()
                         if ln.strip().startswith(">")]
                if quote:
                    ident = {**ident, "tagline": " ".join(quote)}
            for slug, canonical in (("pitch", "elevator_pitch"),
                                    ("address", "location"),
                                    ("source", "website")):
                if ident.get(slug) and not ident.get(canonical):
                    ident = {**ident, canonical: ident[slug]}
        else:
            ident = anchor_ident or bullet_ident
        if ident:
            card["identity"] = ident
        voice = {}
        voice_section = re.search(r"^## Voice\s*\n(.*?)(?=^## |\Z)", body, re.M | re.S)
        if voice_section:
            for label, values in re.findall(r"^- \*\*(Tone|Personality|Description|Don't|Use|Never):\*\*\s*(.+)$", voice_section.group(1), re.M):
                key = {"Tone": "tone", "Personality": "personality", "Description": "description",
                       "Don't": "donts", "Use": "lexicon_use", "Never": "lexicon_never"}[label]
                voice[key] = ([x.strip() for x in values.split(",") if x.strip()]
                            if label in ("Tone", "Don't", "Use", "Never") else values)
        if voice:
            card["voice"] = voice
        for tag in ("offering", "policy", "knowledge"):
            if anchors[tag]:
                card[{"offering": "offerings", "policy": "policies", "knowledge": "knowledge"}[tag]] = anchors[tag]
        operations = {}
        op_section = re.search(r"^## Operations\s*\n(.*?)(?=^## |\Z)", body, re.M | re.S)
        if op_section:
            for label, value in re.findall(r"^- \*\*(Hours|Channel|Channels|Delivery|Catering):\*\*\s*(.+)$", op_section.group(1), re.M):
                operations[{"Hours": "hours", "Channel": "channel", "Channels": "channels",
                            "Delivery": "delivery_fence", "Catering": "catering"}[label]] = value
        if operations:
            card["operations"] = operations
    validate_card_format(card or {}, card_path)
    return card


class CardConfigError(ValueError):
    """A deployment must name a usable CARD before the endpoint may answer."""


def load_required_card(card_path: str | None) -> dict:
    """Load the configured CARD or refuse by name (fail closed).

    There is no generic fallback identity: a missing, unreadable, empty or
    unsupported card must stop startup instead of letting a call hear an
    invented greeting or an ungrounded answer.  The caller page only sends
    callers to an npub whose endpoint was configured with a real CARD.
    """
    path = (card_path or "").strip()
    if not path:
        raise CardConfigError(
            "AGENT_VOICE_CARD is not set: a known CARD is required "
            "(no fabricated greeting)")
    try:
        card = _load_card(path)
    except FileNotFoundError:
        raise CardConfigError(f"CARD file not found: {path}") from None
    except IsADirectoryError:
        raise CardConfigError(f"CARD path is a directory: {path}") from None
    except Exception as exc:
        raise CardConfigError(f"cannot load CARD at {path}: {exc}") from exc
    if not isinstance(card, dict) or not card:
        raise CardConfigError(f"CARD at {path} is empty or not an object")
    ident = card.get("identity")
    name = ident.get("name") if isinstance(ident, dict) else None
    if not str(name or "").strip():
        raise CardConfigError(
            f"CARD at {path} has no identity.name: cannot build a "
            "CARD-grounded greeting")
    return card


async def _main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    from agent_phone import Identity
    from .endpoint import HAS_AIORTC, HAS_SIGNALING, VoiceEndpoint
    from . import identity_binding as idb

    if not HAS_SIGNALING:
        print("agent-phone + minipae required — see requirements.txt", file=sys.stderr)
        return 2
    if not HAS_AIORTC:
        print("aiortc required for media — run on Linux, not a phone", file=sys.stderr)
        return 2

    state_dir = Path(os.environ.get("AGENT_VOICE_STATE",
                                    str(Path.home() / ".agent-voice")))
    try:
        seckey = _load_or_create_seckey(state_dir)
    except ValueError as exc:
        # Broken identity config (bad env hex or corrupt state file): refuse
        # by name with exit 2, never a traceback and never a fresh identity.
        print(f"agent-voice: invalid identity key: {exc} "
              f"(check AGENT_VOICE_SECKEY or the state file in {state_dir})",
              file=sys.stderr)
        return 2
    identity = Identity(seckey)

    relays = [r.strip() for r in
              os.environ.get("AGENT_VOICE_RELAYS", DEFAULT_RELAY).split(",")
              if r.strip()]

    card_path = (os.environ.get("AGENT_VOICE_CARD") or "").strip()
    try:
        card = load_required_card(card_path)
    except CardConfigError as exc:
        print(f"agent-voice: {exc} — refusing to start (fail closed)",
              file=sys.stderr)
        return 2
    card_type = "json" if card_path.endswith(".json") else "md"
    has_offerings = bool(card.get("offerings"))
    log.info("card loaded from %s (%s) — offerings: %s",
             card_path, card_type,
             len(card.get("offerings", [])) if has_offerings else "none")

    backend = os.environ.get("AGENT_VOICE_BACKEND", "deepseek")

    # Shared session context (round-3 blueprint): verified CARD
    # acting_hash + resolved minipae memory namespace, loaded once at
    # startup and logged again at every call start by the endpoint.
    # Memory read-back itself stays per-call (fresh load in endpoint).
    session_context = None
    card_memory = None
    binding_state = None
    _pin = None
    _sid_id = None
    if card:
        from . import caller_auth as auth
        from .session_context import resolve_session_context
        session_context = resolve_session_context(
            card, npub=identity.npub, pubkey_hex=identity.pubkey_hex)
        log.info("session context: %s", session_context.as_log_line())
        # Which identity key is pinned for this company, and which SID the
        # canonical record / invite token names. Loaded once here because the
        # kind:0 binding record and the invite gate must pin the SAME key.
        _company = (os.environ.get(idb.COMPANY_ENV, "").strip()
                    or str(card.get("organization_id") or card.get("organizationId") or "")
                    or None)
        try:
            _identity_key = idb.load_identity_key(company=_company)
            _pin = idb.public_hex(_identity_key) if _identity_key is not None else None
        except idb.BindingError as e:
            print(f"company identity key unusable: {e} — refusing to start "
                  "(fail closed)", file=sys.stderr)
            return 2
        _sid_id = idb.sid_id_from_card(card) or \
            (os.environ.get("AGENT_VOICE_SID_ID", "").strip() or None)
        if _sid_id:
            try:
                _sid_id = idb.normalize_sid_id(_sid_id)
            except idb.BindingError as e:
                print(f"AGENT_VOICE_SID_ID unusable: {e}", file=sys.stderr)
                return 2
        _require_hash = auth._flag(auth.REQUIRE_HASH_ENV)
        if not session_context.policy_ok(_require_hash):
            print("AGENT_VOICE_REQUIRE_ACTING_HASH=1 but the loaded card "
                  "carries no acting_hash — refusing to ground calls", file=sys.stderr)
            return 2
        # Binding verification is ON by default; the off switch is for
        # loopback experiments only (see caller_auth.off_switch_error).
        _off_error = auth.off_switch_error(relays)
        if _off_error:
            print(f"{_off_error} — refusing to start (fail closed)",
                  file=sys.stderr)
            return 2
        _verify = auth.verify_binding_enabled()
        if not session_context.acting_hash_present:
            log.warning("card carries no acting_hash — nothing published to bind; "
                        "callers are still verified per signal (identity rule: "
                        "nostr_only)%s",
                        "" if _verify else " [binding checks off]" +
                        (" by operator override" if _verify is False else ""))
        elif not _verify:
            log.warning("AGENT_VOICE_VERIFY_BINDING=0: published CARD binding not "
                        "checked (identity rule: binding_off). Per-signal caller "
                        "identity is still verified.")
        else:
            log.info("identity binding: sid=%s pinned_signer=%s",
                     _sid_id or "(none)",
                     (_pin[:16] + "...") if _pin else "(no identity key, "
                     "canonical record cannot be published or verified)")
            try:
                from .card_binding import binding_state as _binding_state
                binding_state = await asyncio.wait_for(
                    _binding_state(identity.pubkey_hex,
                                   session_context.acting_hash, relays,
                                   expected_card_id=session_context.card_id,
                                   signer_pubkey_hex=_pin),
                    timeout=20)
                log.info("acting_hash binding: %s (card %s)", binding_state,
                         session_context.card_id)
            except Exception as e:
                binding_state = "unreachable"
                log.warning("acting_hash binding check failed: %s", e)
            if binding_state in ("mismatch", "invalid", "unpinned"):
                why = {
                    "mismatch": "names a different acting_hash than CARD "
                                f"{session_context.card_id}",
                    "invalid": "is present but fails verification",
                    "unpinned": "is present but no signer key is pinned here",
                }[binding_state]
                print(f"published kind:0 binding {why} — refusing to answer "
                      "calls (fail closed)", file=sys.stderr)
                return 2
            if binding_state != "verified":
                if _require_hash:
                    print(f"acting_hash binding {binding_state} (could not be "
                          "verified on any relay) and "
                          "AGENT_VOICE_REQUIRE_ACTING_HASH=1 — refusing",
                          file=sys.stderr)
                    return 2
                log.warning("acting_hash binding %s — callers still verified per "
                            "signal (identity rule: nostr_only); set "
                            "AGENT_VOICE_REQUIRE_ACTING_HASH=1 to refuse instead",
                            binding_state)
        # Per-card memory on the context namespace. Optional — an
        # unset/unreachable substrate just means no memory, never a
        # failure to answer.
        from .card_memory import CardMemory
        if session_context.card_id:
            card_memory = CardMemory(session_context.card_id)
            log.info("card memory namespace: %s (ready=%s)",
                     session_context.memory_namespace, card_memory.available())
        else:
            log.warning("card has no id/organization_id — per-card memory disabled")

    # Invite gate: authorisation on top of authentication. Default off (see
    # invite_gate.py for why: OMO owns issuance and no customer token path
    # exists yet); when on, every fresh offer needs a valid single-use token
    # before any media, session or greeting exists.
    from . import invite_gate as invite_mod
    _gate_required, _gate_error = invite_mod.gate_required(relays)
    if _gate_error:
        print(f"{_gate_error} — refusing to start (fail closed)",
              file=sys.stderr)
        return 2
    if _gate_required:
        _missing = []
        if session_context is None or not session_context.card_id:
            _missing.append("a loaded card with an id")
        if not _sid_id:
            _missing.append("a SID id (card sid_id or AGENT_VOICE_SID_ID)")
        if session_context is None or not session_context.acting_hash:
            _missing.append("a card acting_hash")
        if not _pin:
            _missing.append("HELIX_IDENTITY_KEY (the pinned company signer)")
        if _missing:
            print(f"{invite_mod.REQUIRE_ENV}=1 needs {', '.join(_missing)} — "
                  "refusing to start (fail closed)", file=sys.stderr)
            return 2
        try:
            invite_gate = invite_mod.InviteGate(
                pinned_signer_hex=_pin,
                identity=invite_mod.InviteIdentity(
                    sid_id=_sid_id,
                    card_id=session_context.card_id,
                    acting_hash=session_context.acting_hash),
                required=True)
        except idb.BindingError as e:
            print(f"invite gate unusable: {e} — refusing to start (fail "
                  "closed)", file=sys.stderr)
            return 2
        log.info("invite gate ON: sid=%s card=%s pinned_signer=%s... "
                 "(single-use, in-process replay ledger)",
                 _sid_id, session_context.card_id, _pin[:16])
    else:
        invite_gate = invite_mod.InviteGate(pinned_signer_hex=_pin or "",
                                            required=False)
        if invite_mod.invite_required():
            log.warning("%s is set but the gate is off by the loopback-only "
                        "off switch; any verified caller may open a call.",
                        invite_mod.REQUIRE_ENV)
        else:
            log.warning("%s unset: any verified caller may open a call "
                        "(authentication only, no authorisation). Set it to 1 "
                        "once invites are issued.", invite_mod.REQUIRE_ENV)

    # Pre-warm STT + TTS so the FIRST call is not the one paying the model load.
    # Both are process-global caches, so this is a one-time startup cost. Keep
    # them independent: a missing optional STT module must never skip TTS or the
    # cached greeting (that used to leave the first call paying neural TTS).
    try:
        from .pipeline import Transcriber
        Transcriber(os.environ.get("AGENT_VOICE_STT_MODEL") or None)._load()
        log.info("STT prewarmed")
    except Exception as e:
        log.warning("STT prewarm skipped: %s", e)
    try:
        from .pipeline import _GREETING_PCM, _ENV_GREETING, GREETING, opening_line
        from .tts import make_synthesizer
        _synth = make_synthesizer()
        _line = _ENV_GREETING or opening_line(card or {}) or GREETING
        if _line and _line not in _GREETING_PCM:
            _t0 = time.perf_counter()
            _GREETING_PCM[_line] = await _synth.synth(_line)
            _used = getattr(_synth, "last_used", None) or getattr(_synth, "name", type(_synth).__name__)
            log.info("greeting prewarmed with %s (%.0fms, %dB PCM)",
                     _used,
                     (time.perf_counter() - _t0) * 1000,
                     len(_GREETING_PCM[_line]))
    except Exception as e:
        log.warning("TTS/greeting prewarm skipped: %s", e)
    # Warm the LLM route too: DNS/TLS + provider model cold start otherwise
    # lands on the caller's first turn. Best-effort, never blocks startup for
    # long (the provider client has its own timeout).
    try:
        if backend != "echo":
            from .pipeline import CardGroundedAgent
            _warm_agent = CardGroundedAgent("warmup", backend, card=card or {})
            _wt = time.perf_counter()
            await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(
                    None, _warm_agent.reply, "Hello"),
                timeout=8.0)
            log.info("LLM prewarmed in %.0fms", (time.perf_counter() - _wt) * 1000)
    except Exception as e:
        log.warning("LLM prewarm skipped: %s", e)

    ep = VoiceEndpoint(identity, relays, seckey=identity.seckey,
                       card=card, agent_backend=backend,
                       card_memory=card_memory, session_context=session_context,
                       binding_state=binding_state, invite_gate=invite_gate)

    http_port_env = os.environ.get("AGENT_VOICE_HTTP_PORT", "").strip()
    _bridge_on, _bridge_why = _http_bridge_decision(http_port_env)
    if _bridge_why == "invalid":
        print(f"invalid AGENT_VOICE_HTTP_BRIDGE={os.environ.get('AGENT_VOICE_HTTP_BRIDGE')!r} "
              "(expected 'loopback' or 'off') - refusing to start (fail closed)", file=sys.stderr)
        return 2
    if os.environ.get("AGENT_VOICE_HTTP_BRIDGE", "").strip() and not _bridge_on:
        log.info("HTTP bridge off: %s", _bridge_why)
    tasks = []
    if _bridge_on:
        try:
            http_port = int(http_port_env)
            from .http_server import start_http_server
            tasks.append(asyncio.create_task(
                start_http_server(http_port, card or {}, backend)))
            log.info("HTTP bridge scheduled on port %d", http_port)
        except (ValueError, RuntimeError) as e:
            log.warning("HTTP bridge disabled: %s", e)

    log.info("relays: %s | backend: %s | card: %s", relays, backend, card_path or "(none)")
    try:
        await ep.run()
    except KeyboardInterrupt:
        log.info("interrupted")
    finally:
        ep.stop()
        for t in tasks:
            t.cancel()
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_main()))


if __name__ == "__main__":
    main()
