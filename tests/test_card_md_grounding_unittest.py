"""Standard-library checks for CARD.md grounding (runnable without pytest)."""
import json
import tempfile
import unittest
from pathlib import Path

from agent_voice.__main__ import _load_card
from agent_voice.pipeline import build_voice_system_prompt


class CardMdGroundingTests(unittest.TestCase):
    def test_loads_card_anchors_and_voice_prompt_uses_donts(self):
        md = '''---
format: business-card/0.1
id: demo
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
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "CARD.md"
            path.write_text(md)
            card = _load_card(str(path))
        self.assertEqual(card["identity"]["name"], "Demo Cafe")
        self.assertEqual(card["voice"]["tone"], ["warm", "neighbourly"])
        self.assertEqual(card["voice"]["donts"], ["sound cold"])
        self.assertEqual(card["offerings"][0]["name"], "Coffee")
        self.assertEqual(card["policies"][0]["rule"], "Ask the manager.")
        prompt = build_voice_system_prompt({
            "identity": card["identity"],
            "voice": {**card["voice"], "lexicon_never": ["awesome"]},
            "offerings": card["offerings"],
            "policies": card["policies"],
        })
        self.assertIn("Avoid: sound cold.", prompt)
        self.assertIn("Words to avoid: awesome.", prompt)
        self.assertIn("Coffee", prompt)

    def test_nested_anchor_payload_and_knowledge_and_operations(self):
        md = '''---
format: business-card/0.1
id: demo
version: 1
---
# Demo Cafe

## Knowledge
<!-- machine:knowledge@1 {"topic":"parking","text":"Free parking {behind} the shop"} -->

## Operations
- **Hours:** Mon-Fri 9-5
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "CARD.md"
            path.write_text(md)
            card = _load_card(str(path))
        self.assertEqual(card["knowledge"][0]["topic"], "parking")
        self.assertEqual(card["operations"]["hours"], "Mon-Fri 9-5")
        prompt = build_voice_system_prompt(card)
        self.assertIn("parking: Free parking {behind} the shop", prompt)
        self.assertIn("hours: Mon-Fri 9-5", prompt)

    def test_malformed_acting_anchor_fails_closed(self):
        md = '''---
format: business-card/0.1
id: demo
---
<!-- machine:offering@1 {"name":} -->
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "CARD.md"
            path.write_text(md)
            with self.assertRaises(ValueError):
                _load_card(str(path))

    def test_loads_0_2_card_from_bullets_and_at2_anchors(self):
        md = '''---
format: business-card/0.2
id: demo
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
<!-- machine:offering@2 {"name":"Coffee","kind":"drink","price":null} -->
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "CARD.md"
            path.write_text(md)
            card = _load_card(str(path))
        self.assertEqual(card["format"], "business-card/0.2")
        self.assertEqual(card["identity"]["name"], "Demo Cafe")
        self.assertEqual(card["identity"]["tagline"], "Coffee by the station")
        self.assertEqual(card["offerings"][0]["name"], "Coffee")
        prompt = build_voice_system_prompt(card)
        self.assertIn("Demo Cafe", prompt)
        self.assertIn("Avoid: sound cold.", prompt)

    def test_loads_real_0_2_shape_blockquote_tagline_and_plain_anchors(self):
        md = '''---
format: business-card/0.2
id: demo
version: 1
---
# Demo Cafe
> Coffee by the station

## Identity
- **Name:** Demo Cafe
- **Pitch:** Slow coffee by the station
- **Address:** 12 High Street
- **Source:** https://demo.example

## Offer
<!-- machine:offering {"name":"Coffee","kind":"drink","price":null} -->
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "CARD.md"
            path.write_text(md)
            card = _load_card(str(path))
        self.assertEqual(card["identity"]["tagline"], "Coffee by the station")
        self.assertEqual(card["identity"]["elevator_pitch"], "Slow coffee by the station")
        self.assertEqual(card["identity"]["location"], "12 High Street")
        self.assertEqual(card["identity"]["website"], "https://demo.example")
        self.assertEqual(card["offerings"][0]["name"], "Coffee")
        self.assertIn("Coffee by the station", build_voice_system_prompt(card))

    def test_json_card_tier_and_null_prices_are_not_changed(self):
        card = {"id": "demo", "offerings": [{"name": "Coffee", "price": None}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "card.json"
            path.write_text(json.dumps(card))
            self.assertEqual(_load_card(str(path))["offerings"][0]["price"], None)


if __name__ == "__main__":
    unittest.main()
