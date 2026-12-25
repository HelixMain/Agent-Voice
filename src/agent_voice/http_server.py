"""HTTP chat bridge for agent-voice.

Exposes a simple REST interface so helixmain (Fastify) can reach the
card-grounded agent without WebRTC.  Activated by AGENT_VOICE_HTTP_PORT.

Routes:
    GET  /health
    POST /chat   — {message, session_id?, history?} → {reply, session_id, history}
    GET  /prompt — returns the compiled system prompt + opening line for this card
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

log = logging.getLogger(__name__)

# In-memory session store: session_id → list of {role, content} messages
_sessions: dict[str, list[dict[str, str]]] = {}

# Set by start_http_server before the app boots
_card: dict[str, Any] = {}
_agent_backend: str = "deepseek"
_agent_instance: Any = None  # CardGroundedAgent, lazily built


def _get_agent():
    global _agent_instance
    if _agent_instance is None:
        from .pipeline import CardGroundedAgent
        _agent_instance = CardGroundedAgent(
            bot_name="Helix",
            backend=_agent_backend,
            card=_card or None,
        )
    return _agent_instance


# Public CARD projection: only owner-confirmed public fields ever leave this
# endpoint. Private/internal layers, provenance internals, secrets, and any
# unknown extra keys are dropped by allowlist rather than by denylist.
_PUBLIC_IDENTITY_KEYS = (
    "name", "tagline", "elevator_pitch", "elevatorPitch", "email",
    "website", "phone", "sms", "address", "hours", "description",
    "logo", "brand", "domain", "social",
)
_PUBLIC_OFFERING_KEYS = (
    "name", "price", "price_hint", "priceHint", "description",
    "currency", "billing", "features", "details",
)
_PUBLIC_TOP_LEVEL = (
    "format", "id", "version", "status", "identity", "offerings",
    "policies", "knowledge", "handoff", "visual",
)


def public_card(card: dict | None) -> dict:
    """Return the public projection of a CARD; unknown/private keys dropped."""
    if not isinstance(card, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _PUBLIC_TOP_LEVEL:
        if key not in card:
            continue
        value = card[key]
        if key == "identity" and isinstance(value, dict):
            out[key] = {k: value[k] for k in _PUBLIC_IDENTITY_KEYS
                        if k in value}
        elif key == "offerings" and isinstance(value, list):
            out[key] = [
                {k: o[k] for k in _PUBLIC_OFFERING_KEYS if k in o}
                for o in value if isinstance(o, dict)
            ]
        elif key in ("policies", "knowledge") and isinstance(value, list):
            out[key] = [dict(x) if isinstance(x, dict) else x for x in value]
        elif key in ("handoff", "visual") and isinstance(value, dict):
            out[key] = dict(value)
        elif key not in ("identity", "offerings", "policies", "knowledge",
                         "handoff", "visual"):
            out[key] = value
    return out


# ---------------------------------------------------------------------------
# Pydantic models at module level so FastAPI resolves them correctly
# ---------------------------------------------------------------------------

try:
    from pydantic import BaseModel

    class ChatRequest(BaseModel):
        message: str
        session_id: str | None = None
        history: list[dict[str, str]] | None = None

    class ChatResponse(BaseModel):
        reply: str
        session_id: str
        history: list[dict[str, str]]

    _PYDANTIC_OK = True
except ImportError:
    _PYDANTIC_OK = False


# ---------------------------------------------------------------------------
# FastAPI app — built once at module load so routes are stable
# ---------------------------------------------------------------------------

try:
    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware

    _app = FastAPI(title="agent-voice HTTP bridge", docs_url=None, redoc_url=None)
    _app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    @_app.get("/health")
    def health():
        card_id = (_card or {}).get("id") or (_card or {}).get("organizationId")
        try:
            from .gemini_live import live_status
            qr = live_status()
        except Exception:
            qr = {"qr_backend": "legacy", "configured": False, "model": None}
        return {"status": "ok", "card_id": card_id, "backend": _agent_backend,
                "qr_backend": qr.get("qr_backend"),
                "qr_backend_configured": bool(qr.get("configured")),
                "qr_model": qr.get("model")}

    @_app.get("/public-card")
    def public_card_route():
        return public_card(_card)

    @_app.get("/turn-creds")
    def turn_creds_route():
        from . import turn_creds
        creds = turn_creds.generate()
        if not creds:
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="TURN not configured")
        return creds

    @_app.get("/prompt")
    def prompt():
        from .pipeline import build_voice_system_prompt, opening_line
        system = build_voice_system_prompt(_card) if _card else ""
        greeting = opening_line(_card) if _card else None
        return {"system_prompt": system, "opening_line": greeting}

    if _PYDANTIC_OK:
        @_app.post("/chat", response_model=ChatResponse)
        async def chat(req: ChatRequest):
            sid = req.session_id or str(uuid.uuid4())
            history: list[dict[str, str]] = req.history or _sessions.get(sid, [])

            user_msg = req.message
            if history:
                prior = "\n".join(
                    f"{m['role'].upper()}: {m['content']}" for m in history[-6:]
                )
                user_msg = f"[Prior conversation]\n{prior}\n\nCALLER: {req.message}"

            agent = _get_agent()
            loop = asyncio.get_running_loop()
            reply_text = await loop.run_in_executor(None, agent.reply, user_msg)

            history = list(history) + [
                {"role": "user", "content": req.message},
                {"role": "assistant", "content": reply_text},
            ]
            _sessions[sid] = history[-20:]

            return ChatResponse(reply=reply_text, session_id=sid, history=history)

    _FASTAPI_OK = True
except ImportError:
    _app = None
    _FASTAPI_OK = False


async def start_http_server(port: int, card: dict, backend: str = "deepseek") -> None:
    """Start the FastAPI server on *port*.  Returns when the server stops."""
    global _card, _agent_backend, _agent_instance
    _card = card
    _agent_backend = backend
    _agent_instance = None  # force rebuild with new card/backend

    if not _FASTAPI_OK:
        raise RuntimeError("fastapi not installed — pip install fastapi uvicorn")

    try:
        import uvicorn
    except ImportError as e:
        raise RuntimeError("uvicorn required — pip install uvicorn") from e

    config = uvicorn.Config(
        _app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    log.info("HTTP bridge listening on http://127.0.0.1:%d", port)
    await server.serve()
