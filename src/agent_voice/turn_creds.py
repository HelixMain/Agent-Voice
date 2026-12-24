"""Short-lived TURN credentials for the WebRTC caller + endpoint.

Coturn is configured with `use-auth-secret` / `static-auth-secret`. The REST
credential format is the standard coturn one: username = `<expiry>:<label>`,
credential = base64(HMAC-SHA1(secret, username)). The shared secret lives in
a root-only env/file and is never returned to the browser or logged.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time

DEFAULT_TURN_TTL = 3600


def _secret() -> str:
    env = os.environ.get("TURN_SHARED_SECRET", "").strip()
    if env:
        return env
    path = os.environ.get("TURN_SECRET_FILE", "/etc/helix/turn-secret").strip()
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _urls(agent: bool = False) -> list[str]:
    env_name = "TURN_AGENT_URLS" if agent else "TURN_URLS"
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        host = os.environ.get("TURN_PUBLIC_HOST", "173.249.19.47").strip()
        raw = (f"turn:{host}:3478?transport=udp,"
               f"turn:{host}:3478?transport=tcp")
    return [u.strip() for u in raw.split(",") if u.strip()]


def generate(ttl: int = DEFAULT_TURN_TTL, label: str = "agentvoice",
             agent: bool = False) -> dict | None:
    secret = _secret()
    if not secret:
        return None
    expiry = int(time.time()) + max(60, int(ttl))
    username = f"{expiry}:{label}"
    digest = hmac.new(secret.encode("utf-8"), username.encode("utf-8"),
                      hashlib.sha1).digest()
    credential = base64.b64encode(digest).decode("ascii")
    return {
        "urls": _urls(agent=agent),
        "username": username,
        "credential": credential,
        "ttl": max(60, int(ttl)),
    }
