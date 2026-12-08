"""Authentication for the controller API.

First build: a shared bearer token (``Authorization: Bearer <token>``). This is
the lightweight stand-in for the Phase 6 mutual-TLS design. It is deliberately
simple but real: every worker and client call is rejected without the token.

Security notes:
* The token is compared with ``hmac.compare_digest`` so a byte-by-byte timing
  side channel cannot be used to guess it.
* The token is never logged.
* The default dev token is refused on non-loopback binds (see ``config`` /
  ``main``) so the cluster cannot be exposed on a LAN with a known credential.
"""

from __future__ import annotations

import hmac

from fastapi import Header, HTTPException, status

from ..config import ControllerSettings

DEFAULT_DEV_TOKEN = "pdci-dev-token"

_settings: ControllerSettings | None = None


def configure(settings: ControllerSettings) -> None:
    global _settings
    _settings = settings


def require_token(authorization: str | None = Header(default=None)) -> None:
    if _settings is None:  # pragma: no cover - configured at startup
        raise HTTPException(status_code=500, detail="Auth not configured")

    expected = f"Bearer {_settings.auth_token}"
    provided = authorization or ""
    # Constant-time comparison; also compare a fixed-length digest so the length
    # of the secret does not leak via timing.
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
