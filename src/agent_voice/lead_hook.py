"""Optional lead-capture hook for completed voice turns.

A caller asking for a callback / sharing contact details is a lead. The hook is
deliberately small and side-effect free unless an operator explicitly configures
a webhook URL:

  * callbacks registered in-process receive the structured payload;
  * ``AGENT_VOICE_LEAD_HOOK_URL`` may point at a loopback HTTP endpoint by
    default (remote URLs require ``AGENT_VOICE_LEAD_HOOK_ALLOW_REMOTE=1``).

Caller text in the payload is never logged. The pipeline logs only that the
hook fired, its category, and an optional HTTP status code.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

LEAD_HOOK_URL_ENV = "AGENT_VOICE_LEAD_HOOK_URL"
LEAD_ALLOW_REMOTE_ENV = "AGENT_VOICE_LEAD_HOOK_ALLOW_REMOTE"

# Contact details: email address or a phone-like run of 7+ digits.
_EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?(?:\(?\d{3}\)?[\s.-]?)\d{3}[\s.-]?\d{4}(?!\d)")
_PHONE_LOOSE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d\s().-]{5,}\d)(?!\d)")

# Explicit callback / appointment intent in the caller's own words.
_CALLBACK_RE = re.compile(
    r"\b(?:call|phone|text|email|contact)\s+me\s+(?:back|at|on)\b"
    r"|\b(?:leave|take|have)\s+(?:my|a)\s+(?:number|email|details)\b"
    r"|\b(?:book|schedule|arrange)\s+(?:a|an|me)?\s*"
    r"(?:appointment|callback|call|consultation|demo|meeting|estimate)\b"
    r"|\bi\s+(?:want|need|would\s+like)\s+(?:a\s+)?callback\b",
    re.I,
)

PHONE_RE = _PHONE_RE


def _looks_like_phone(text: str) -> bool:
    if _PHONE_RE.search(text):
        return True
    for match in _PHONE_LOOSE_RE.finditer(text or ""):
        digits = re.sub(r"\D", "", match.group(0))
        # Ignore prices ("299 dollars") and years; real phone-like runs have
        # at least 7 digits.
        if 7 <= len(digits) <= 15:
            return True
    return False


def detect_lead(user_text: str, assistant_text: str = "") -> str | None:
    """Return a lead category when the caller supplied contact intent/details.

    The result is intentionally conservative: generic product questions such
    as "what plans do you offer?" are not leads. A caller providing a phone
    number/email, or explicitly asking for a callback/appointment, is a lead.
    """
    text = (user_text or "").strip()
    if not text:
        return None
    has_contact = bool(_EMAIL_RE.search(text)) or _looks_like_phone(text)
    wants_callback = bool(_CALLBACK_RE.search(text))
    if has_contact and wants_callback:
        return "contact_and_callback"
    if has_contact:
        return "contact_details"
    if wants_callback:
        return "callback_request"
    return None


def build_lead_payload(
    reason: str,
    user_text: str,
    assistant_text: str = "",
    *,
    card_id: str | None = None,
    session_id: str | None = None,
) -> dict:
    """Build a JSON-serialisable lead event without credentials or metadata."""
    payload = {
        "type": "lead",
        "reason": reason,
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "card_id": card_id,
        "turns": [
            {"role": "user", "text": user_text or ""},
            {"role": "assistant", "text": assistant_text or ""},
        ],
    }
    if session_id:
        payload["session_id"] = session_id
    return payload


def hook_url_from_env() -> str | None:
    """Return the configured hook URL if it is safe to deliver to.

    Loopback is permitted by default; any remote destination requires the
    explicit ``AGENT_VOICE_LEAD_HOOK_ALLOW_REMOTE=1`` switch.
    """
    url = os.environ.get(LEAD_HOOK_URL_ENV, "").strip()
    if not url:
        return None
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        log.warning("lead hook disabled: invalid URL")
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        log.warning("lead hook disabled: only http(s) URLs are supported")
        return None
    host = (parsed.hostname or "").lower()
    loopback = host in ("localhost", "127.0.0.1", "::1")
    allow_remote = os.environ.get(LEAD_ALLOW_REMOTE_ENV, "").strip().lower() in (
        "1", "true", "yes", "on")
    if not loopback and not allow_remote:
        log.warning("lead hook disabled: remote URL requires %s=1",
                    LEAD_ALLOW_REMOTE_ENV)
        return None
    return url


def deliver_lead_hook(url: str, payload: dict, timeout: float = 2.0) -> int | None:
    """POST a lead payload; return HTTP status or None on failure.

    Never log the payload or response body (they can contain caller contact
    details); only the status code is logged by the caller.
    """
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            headers={"Content-Type": "application/json", "User-Agent": "agent-voice/1"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            try:
                resp.read(1024)
            except Exception:
                pass
            return int(getattr(resp, "status", 200))
    except Exception as exc:  # network failure must never break a call
        log.warning("lead hook delivery failed: %s", type(exc).__name__)
        return None
