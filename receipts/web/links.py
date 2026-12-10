"""Personal capture links (SPEC §3): no account, no install, valid until a date.

A link is  /c/<payload>.<signature>  where payload = base64url("name|YYYY-MM-DD") and the
signature is an HMAC with the app's secret (LINK_SECRET in the NAS .env). Nothing to store:
the app (or CPN Travels through /api/links) can make one for any crew member.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from dataclasses import dataclass
from datetime import date
from typing import Optional


@dataclass
class LinkHolder:
    name: str
    until: str  # YYYY-MM-DD, last day the link works


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_token(secret: str, name: str, until: str) -> str:
    if "|" in name:
        raise ValueError("name must not contain '|'")
    date.fromisoformat(until)
    payload = _b64(f"{name}|{until}".encode())
    sig = _b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest()[:18])
    return f"{payload}.{sig}"


def check_token(secret: str, token: str, today: Optional[date] = None) -> Optional[LinkHolder]:
    """The holder of a valid, unexpired link, else None."""
    try:
        payload, sig = token.split(".", 1)
        good = _b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest()[:18])
        if not hmac.compare_digest(sig, good):
            return None
        name, until = _unb64(payload).decode().split("|", 1)
        if (today or date.today()) > date.fromisoformat(until):
            return None
        return LinkHolder(name, until)
    except (ValueError, UnicodeDecodeError):
        return None
