"""Card format version validation (HELIXMAIN hardening #2).

The voice agent must not ground a call on a card whose `format` it cannot
interpret. Policy:
  * format PRESENT and unsupported -> ValueError (fail closed)
  * format ABSENT (the compiled card.json case) -> loud warning, still loads
"""
import json
import logging

import pytest

from agent_voice.__main__ import (
    CARD_FORMAT_CURRENT,
    CARD_FORMAT_KNOWN_UNSUPPORTED,
    CARD_FORMAT_SUPPORTED,
    _load_card,
    validate_card_format,
)
from agent_voice.pipeline import build_voice_system_prompt, opening_line


# ---------------------------------------------------------------------------
# the compatibility table itself

def test_current_format_is_supported():
    assert CARD_FORMAT_CURRENT in CARD_FORMAT_SUPPORTED
    assert CARD_FORMAT_CURRENT == "business-card/0.2"


def test_0_2_is_current_and_0_1_is_supported_legacy():
    # card-protocol settled its version truth as 0.2 (primary here);
    # 0.1 stays supported as a legacy read-only path.
    assert "business-card/0.2" in CARD_FORMAT_SUPPORTED
    assert "business-card/0.1" in CARD_FORMAT_SUPPORTED
    assert "business-card/0.2" not in CARD_FORMAT_KNOWN_UNSUPPORTED


# ---------------------------------------------------------------------------
# validate_card_format

def test_supported_format_returns_it():
    assert validate_card_format({"format": "business-card/0.2"}) == "business-card/0.2"
    assert validate_card_format({"format": "business-card/0.1"}) == "business-card/0.1"


def test_unknown_format_fails_closed():
    """The acceptance case: format: business-card/9.9 is refused."""
    with pytest.raises(ValueError) as ei:
        validate_card_format({"format": "business-card/9.9"}, "bad.md")
    msg = str(ei.value)
    assert "9.9" in msg
    assert "bad.md" in msg
    assert "business-card/0.2" in msg  # tells the operator what IS supported


def test_future_format_fails_closed():
    with pytest.raises(ValueError) as ei:
        validate_card_format({"format": "business-card/0.3"}, "future.md")
    msg = str(ei.value)
    assert "0.3" in msg
    assert "business-card/0.2" in msg


def test_absent_format_warns_but_does_not_raise(caplog):
    with caplog.at_level(logging.WARNING, logger="agent_voice"):
        out = validate_card_format({"id": "dna_x"}, "card.json")
    assert out is None
    assert any("no `format` field" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# _load_card end to end

def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def test_load_card_md_rejects_9_9(tmp_path):
    """Acceptance: agent-voice rejects a CARD.md with format business-card/9.9."""
    path = _write(tmp_path, "CARD.md",
                  "---\nformat: business-card/9.9\nid: dna_bad\nversion: 1\n---\n\n# Bad\n")
    with pytest.raises(ValueError) as ei:
        _load_card(path)
    assert "9.9" in str(ei.value)


def test_load_card_md_accepts_0_1(tmp_path):
    path = _write(tmp_path, "CARD.md",
                  "---\nformat: business-card/0.1\nid: dna_ok\nversion: 1\n---\n\n# OK\n")
    card = _load_card(path)
    assert card["id"] == "dna_ok"
    assert card["format"] == "business-card/0.1"


def test_load_card_json_without_format_warns_and_loads(tmp_path, caplog):
    """card.json has no `format` key (compiler never writes one) — must not break."""
    path = _write(tmp_path, "card.json",
                  json.dumps({"id": "dna_json", "version": 2, "offerings": []}))
    with caplog.at_level(logging.WARNING, logger="agent_voice"):
        card = _load_card(path)
    assert card["id"] == "dna_json"
    assert any("no `format` field" in r.message for r in caplog.records)


def test_load_card_json_with_unknown_format_rejected(tmp_path):
    path = _write(tmp_path, "card.json",
                  json.dumps({"id": "dna_json", "format": "business-card/9.9"}))
    with pytest.raises(ValueError):
        _load_card(path)


def test_load_card_md_restores_machine_anchors_and_voice_fields(tmp_path):
    path = _write(tmp_path, "CARD.md", '''---
format: business-card/0.1
id: dna_ok
version: 1
---
# Demo Cafe

## Identity
- **Name:** Demo Cafe
<!-- machine:identity_value@1 {"key":"name","text":"Demo Cafe"} -->

## Voice
- **Tone:** warm, neighbourly
- **Don't:** sound cold

## Offer
- **Coffee** · kind: drink · price: null
<!-- machine:offering@1 {"name":"Coffee","kind":"drink","price":null} -->

## Policy
- **refunds:** Ask the manager.
<!-- machine:policy@1 {"topic":"refunds","rule":"Ask the manager."} -->
''')
    card = _load_card(path)
    assert card["identity"]["name"] == "Demo Cafe"
    assert card["voice"]["tone"] == ["warm", "neighbourly"]
    assert card["voice"]["donts"] == ["sound cold"]
    assert card["offerings"][0]["name"] == "Coffee"
    assert card["policies"][0]["rule"] == "Ask the manager."


def test_voice_prompt_includes_card_voice_donts():
    prompt = build_voice_system_prompt({
        "identity": {"name": "Demo Cafe"},
        "voice": {"donts": ["sound cold"], "lexicon_never": ["awesome"]},
    })
    assert "Avoid: sound cold." in prompt
    assert "Words to avoid: awesome." in prompt


def test_load_card_md_0_2_bullets_and_anchors_ground_prompt(tmp_path):
    """0.2: identity comes from bullets (no identity_value anchor);
    offering/policy/knowledge come from @2 machine anchors."""
    path = _write(tmp_path, "CARD.md", '''---
format: business-card/0.2
id: dna_02
version: 2
---
# Demo Cafe

## Identity
- **Name:** Demo Cafe
- **Tagline:** Coffee by the station

## Voice
- **Tone:** warm, neighbourly
- **Don't:** sound cold

## Offer
- **Coffee** · kind: drink · price: null
<!-- machine:offering@2 {"name":"Coffee","kind":"drink","price":null} -->

## Policy
- **refunds:** Ask the manager.
<!-- machine:policy@2 {"topic":"refunds","rule":"Ask the manager."} -->

## Knowledge
<!-- machine:knowledge@2 {"topic":"parking","text":"Free parking behind the shop"} -->

## Operations
- **Hours:** Mon-Fri 9-5
''')
    card = _load_card(path)
    assert card["format"] == "business-card/0.2"
    assert card["identity"]["name"] == "Demo Cafe"
    assert card["identity"]["tagline"] == "Coffee by the station"
    assert card["voice"]["tone"] == ["warm", "neighbourly"]
    assert card["voice"]["donts"] == ["sound cold"]
    assert card["offerings"][0]["name"] == "Coffee"
    assert card["policies"][0]["rule"] == "Ask the manager."
    assert card["knowledge"][0]["topic"] == "parking"
    assert card["operations"]["hours"] == "Mon-Fri 9-5"
    prompt = build_voice_system_prompt(card)
    assert "Demo Cafe" in prompt
    assert "Coffee" in prompt
    assert "Avoid: sound cold." in prompt
    assert "parking: Free parking behind the shop" in prompt
    assert "hours: Mon-Fri 9-5" in prompt
    assert opening_line(card).startswith("Thanks for calling Demo Cafe!")


def test_load_card_md_0_1_identity_anchor_wins_over_bullet(tmp_path):
    """Branch proof: on a 0.1 card the identity_value anchor stays
    authoritative even when a same-labelled bullet disagrees."""
    path = _write(tmp_path, "CARD.md", '''---
format: business-card/0.1
id: dna_legacy
version: 1
---
## Identity
- **Name:** Bullet Name
<!-- machine:identity_value@1 {"key":"name","text":"Anchor Name"} -->
''')
    card = _load_card(path)
    assert card["identity"]["name"] == "Anchor Name"


def test_load_card_md_0_2_real_emitter_shape_grounds_prompt(tmp_path):
    """Real settled 0.2 shape: 10 Identity bullets, tagline as a blockquote
    under the title (NOT a bullet), and PLAIN machine anchors (no @2)."""
    path = _write(tmp_path, "CARD.md", '''---
format: business-card/0.2
id: demo-cafe
version: 1
---
# Demo Cafe
> Coffee by the station

## Identity
- **Name:** Demo Cafe
- **Pitch:** A neighbourhood cafe serving slow coffee and day-old pastries, baked fresh each morning
- **Mission:** Everyone deserves a warm welcome
- **Founded:** 2019
- **Values:** warm, honest
- **Address:** 12 High Street
- **Phone:** 555-0100
- **Email:** hello@demo.example
- **Timezone:** Europe/London
- **Source:** https://demo.example

## Voice
- **Tone:** warm, neighbourly
- **Don't:** sound cold

## Offer
- **Coffee** · kind: drink · price: null
<!-- machine:offering {"name":"Coffee","kind":"drink","price":null} -->

## Policy
- **refunds:** Ask the manager.
<!-- machine:policy {"topic":"refunds","rule":"Ask the manager."} -->

## Knowledge
- **Parking:** Free parking behind the shop
<!-- machine:knowledge {"topic":"parking","text":"Free parking behind the shop"} -->
''')
    card = _load_card(path)
    ident = card["identity"]
    # Tagline came from the blockquote, not a bullet.
    assert ident["tagline"] == "Coffee by the station"
    assert ident["name"] == "Demo Cafe"
    # Settled semantic mappings (pitch/address/source canonical JSON keys).
    assert ident["pitch"].startswith("A neighbourhood cafe")
    assert ident["elevator_pitch"] == ident["pitch"]
    assert ident["location"] == "12 High Street"
    assert ident["website"] == "https://demo.example"
    # Remaining bullets are preserved as slugs (not yet prompt-consumed).
    for slug in ("mission", "founded", "values", "phone", "email", "timezone"):
        assert ident[slug], slug
    # Plain anchors (no @suffix) load through the voice path unchanged.
    assert card["offerings"][0]["name"] == "Coffee"
    assert card["policies"][0]["rule"] == "Ask the manager."
    assert card["knowledge"][0]["text"] == "Free parking behind the shop"
    # Grounding: prompt + opening use tagline; without a tagline the same
    # prompt falls back to the mapped elevator_pitch.
    prompt = build_voice_system_prompt(card)
    assert "About the business: Coffee by the station" in prompt
    assert "Coffee" in prompt and "Ask the manager." in prompt
    assert "Avoid: sound cold." in prompt
    no_tagline = {**card, "identity": {k: v for k, v in ident.items() if k != "tagline"}}
    assert "A neighbourhood cafe" in build_voice_system_prompt(no_tagline)
    assert opening_line(card).startswith("Thanks for calling Demo Cafe!")
