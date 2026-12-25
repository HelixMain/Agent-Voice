"""CARD-grounded caller navigation actions for the QR voice lane.

The live voice agent may route the caller to a confirmed public CARD
destination (website, services/menu section, booking page, or owner contact)
or end the call. Destinations come only from the loaded public CARD; nothing
is invented or guessed. URLs are restricted to http(s), mailto, tel, or the
caller page's own section anchors.
"""
from __future__ import annotations

from urllib.parse import urlparse

ALLOWED_TARGETS = ("website", "menu", "booking", "contact")
ALLOWED_ANCHORS = {"#plans", "#doors", "#liveCall", "#chatPanel"}


def _text(value) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    return s


def _safe_http(url: str) -> str:
    s = _text(url)
    if not s:
        return ""
    try:
        parsed = urlparse(s)
    except Exception:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return s


def _safe_email(email: str) -> str:
    s = _text(email)
    if not s or "@" not in s or any(c.isspace() for c in s) or "\x00" in s:
        return ""
    return s


def _identity(card: dict) -> dict:
    ident = card.get("identity")
    return ident if isinstance(ident, dict) else {}


def _links(card: dict) -> dict:
    links = card.get("links")
    return links if isinstance(links, dict) else {}


def _offerings(card: dict) -> list:
    offers = card.get("offerings")
    return offers if isinstance(offers, list) else []


def resolve_available_targets(card) -> dict[str, dict]:
    """Return only the navigation targets actually confirmed on this CARD.

    Missing fields are omitted so the model cannot offer or fabricate them.
    """
    if not isinstance(card, dict) or not card:
        return {}
    ident = _identity(card)
    links = _links(card)
    name = _text(ident.get("name")) or _text(card.get("name")) or "the business"
    out: dict[str, dict] = {}

    website = _safe_http(
        ident.get("website") or card.get("website") or links.get("website")
    )
    if website:
        out["website"] = {
            "target": "website",
            "url": website,
            "label": "Open website",
            "title": f"Visit {name} online",
        }

    menu_url = _safe_http(
        ident.get("menu_url") or card.get("menu_url") or links.get("menu")
    )
    if _offerings(card):
        out["menu"] = {
            "target": "menu",
            "url": "#plans",
            "label": "View services & offers",
            "title": f"{name} services & offers",
        }
    elif menu_url:
        out["menu"] = {
            "target": "menu",
            "url": menu_url,
            "label": "View menu",
            "title": f"{name} menu",
        }

    booking = card.get("booking") if isinstance(card.get("booking"), dict) else {}
    booking_url = _safe_http(
        ident.get("booking_url")
        or card.get("booking_url")
        or links.get("booking")
        or booking.get("url")
    )
    if booking_url:
        out["booking"] = {
            "target": "booking",
            "url": booking_url,
            "label": "Book now",
            "title": f"Book with {name}",
        }

    email = _safe_email(ident.get("email") or card.get("email"))
    if email:
        out["contact"] = {
            "target": "contact",
            "url": f"mailto:{email}",
            "label": "Contact the owner",
            "title": f"Contact {name}",
        }

    return out


def tool_declarations(available: dict[str, dict]) -> list[dict]:
    """Gemini Live function declarations, bounded to confirmed CARD targets."""
    targets = [t for t in ALLOWED_TARGETS if t in available]
    navigation_props: dict = {
        "reason": {
            "type": "STRING",
            "description": "Short reason to tell the caller, grounded in the CARD.",
        },
    }
    end_props: dict = {
        "reason": {
            "type": "STRING",
            "description": "Short goodbye or reason for ending the call.",
        },
    }
    if targets:
        navigation_props["target"] = {
            "type": "STRING",
            "description": "Confirmed destination from the public CARD.",
            "enum": targets,
        }
        end_props["route_to"] = {
            "type": "STRING",
            "description": "Optional confirmed destination to show the caller after ending.",
            "enum": targets,
        }
    declarations: list[dict] = []
    if targets:
        declarations.append({
            "name": "navigate_caller",
            "description": (
                "Show the caller a confirmed CARD destination (website, services/menu, "
                "booking, or owner contact) without ending the call. Use only after the "
                "caller asks to go there or you offer it."
            ),
            "parameters": {
                "type": "OBJECT",
                "properties": navigation_props,
                "required": ["target"],
            },
        })
    declarations.append({
        "name": "end_call",
        "description": (
            "End the voice call after a short spoken goodbye. Optionally route the "
            "caller to a confirmed CARD destination they asked for or accepted. "
            "Never invent a destination that is not listed."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": end_props,
            "required": [],
        },
    })
    return declarations


def action_system_hint(available: dict[str, dict]) -> str:
    """Concise tool-use instructions appended to the live system prompt."""
    lines = [
        "- You may call navigate_caller to show a confirmed CARD destination, "
        "and end_call to hang up after a brief goodbye. Only use destinations "
        "listed here; never invent a URL, booking link, or menu.",
    ]
    if available:
        summary = "; ".join(
            f"{target} -> {route['title']} ({route['url']})"
            for target, route in available.items()
        )
        lines.append(f"- Confirmed CARD destinations for tools: {summary}.")
    else:
        lines.append(
            "- No navigation destinations are confirmed on this CARD; do not "
            "call navigate_caller and do not invent links."
        )
    lines.append(
        "- If the caller asks to book and no booking destination is confirmed, "
        "say booking is not confirmed and offer the confirmed contact or website."
    )
    return "\n".join(lines)
