"""Authentication for the controller API (blueprint section 14).

Three credential roles, two secrets plus per-worker keys:

* **Admin token** (``PDCI_AUTH_TOKEN``) - the root credential. Grants the
  client/admin endpoints (submit/cancel tasks, list, pause/resume, revoke,
  permissions, audit) and is also accepted as a master key on worker endpoints.
  Keep it on the operator's machine only.
* **Enrollment token** (``PDCI_ENROLLMENT_TOKEN``; defaults to the admin token)
  - the cluster "join secret". It only lets a machine enroll and receive its own
  node key. Distribute THIS to worker machines, not the admin token, so a
  compromised worker cannot submit work or read other nodes' results.
* **Node key** - minted per worker at enrollment, stored only as a SHA-256 hash,
  revocable. A worker sends it on every call after registering.

Security notes:
* All secret comparisons use ``hmac.compare_digest`` (constant time).
* Secrets are never logged.
* The default dev token is refused on non-loopback binds (see ``main``).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from ..config import ControllerSettings
from .db import get_session
from .models import NodeCredential

DEFAULT_DEV_TOKEN = "pdci-dev-token"

NODE_ID_HEADER = "X-PDCI-Node-Id"
NODE_KEY_HEADER = "X-PDCI-Node-Key"

ADMIN = "admin"

_settings: ControllerSettings | None = None


def configure(settings: ControllerSettings) -> None:
    global _settings
    _settings = settings


def _require_configured() -> ControllerSettings:
    if _settings is None:  # pragma: no cover - configured at startup
        raise HTTPException(status_code=500, detail="Auth not configured")
    return _settings


def _bearer_matches(authorization: str | None, token: str) -> bool:
    provided = (authorization or "").encode("utf-8")
    expected = f"Bearer {token}".encode("utf-8")
    return hmac.compare_digest(provided, expected)


def _is_admin(authorization: str | None, settings: ControllerSettings) -> bool:
    if _bearer_matches(authorization, settings.auth_token):
        return True
    # A valid login session token also grants admin.
    token = (authorization or "")
    if token.startswith("Bearer "):
        token = token[len("Bearer "):]
    return bool(token.startswith(_SESSION_PREFIX) and verify_session(token, settings))


# --------------------------------------------------------------------------- #
# Admin login: password check + short-lived signed session tokens
# --------------------------------------------------------------------------- #
_SESSION_PREFIX = "pdci.s."


def hash_password(password: str, *, iterations: int = 240_000) -> str:
    """Produce a ``pbkdf2_sha256$iterations$salt$hash`` string for admin_password_hash."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${dk.hex()}"


def _verify_pbkdf2(password: str, encoded: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = encoded.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters)
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except (ValueError, TypeError):
        return False


def verify_login(username: str, password: str, settings: ControllerSettings) -> bool:
    """Constant-time-ish check of admin username + password."""
    if not settings.login_enabled():
        return False
    user_ok = hmac.compare_digest(
        (username or "").encode("utf-8"), settings.admin_username.encode("utf-8")
    )
    if settings.admin_password_hash:
        pass_ok = _verify_pbkdf2(password or "", settings.admin_password_hash)
    else:
        pass_ok = hmac.compare_digest(
            (password or "").encode("utf-8"), settings.admin_password.encode("utf-8")
        )
    # Evaluate both regardless so a mismatch does not short-circuit on username.
    return user_ok and pass_ok


def issue_session(settings: ControllerSettings) -> tuple[str, int]:
    """Return (token, expires_at_epoch) for a signed, stateless admin session."""
    exp = int(time.time()) + settings.session_ttl_s
    sig = hmac.new(
        settings.effective_session_key().encode("utf-8"),
        str(exp).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{_SESSION_PREFIX}{exp}.{sig}", exp


def verify_session(token: str, settings: ControllerSettings) -> bool:
    if not token.startswith(_SESSION_PREFIX):
        return False
    body = token[len(_SESSION_PREFIX):]
    try:
        exp_str, sig = body.split(".", 1)
        exp = int(exp_str)
    except (ValueError, TypeError):
        return False
    if exp < int(time.time()):
        return False
    expected = hmac.new(
        settings.effective_session_key().encode("utf-8"),
        str(exp).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, sig)


# --------------------------------------------------------------------------- #
# Node key helpers
# --------------------------------------------------------------------------- #
def mint_key() -> str:
    """A fresh, URL-safe node key (the plaintext is returned to the worker once)."""
    return secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# FastAPI dependencies
# --------------------------------------------------------------------------- #
_UNAUTHORIZED = {
    "status_code": status.HTTP_401_UNAUTHORIZED,
    "headers": {"WWW-Authenticate": "Bearer"},
}


def require_admin(authorization: str | None = Header(default=None)) -> str:
    """Client/admin endpoints: the admin token only."""
    settings = _require_configured()
    if _is_admin(authorization, settings):
        return ADMIN
    raise HTTPException(detail="Missing or invalid admin token", **_UNAUTHORIZED)


def require_enrollment(authorization: str | None = Header(default=None)) -> str:
    """Enrollment: the enrollment token, or the admin token as root."""
    settings = _require_configured()
    if _is_admin(authorization, settings):
        return ADMIN
    if _bearer_matches(authorization, settings.effective_enrollment_token()):
        return "enroll"
    raise HTTPException(detail="Missing or invalid enrollment token", **_UNAUTHORIZED)


def require_node(
    authorization: str | None = Header(default=None),
    x_pdci_node_id: str | None = Header(default=None),
    x_pdci_node_key: str | None = Header(default=None),
    session: Session = Depends(get_session),
) -> str:
    """Worker endpoints: a valid, non-revoked node key (or the admin token as
    root). Returns the authenticated identity: the node_id, or ``"admin"``."""
    settings = _require_configured()
    if _is_admin(authorization, settings):
        return ADMIN
    if x_pdci_node_id and x_pdci_node_key:
        cred = session.get(NodeCredential, x_pdci_node_id)
        if cred is not None and not cred.revoked:
            if hmac.compare_digest(hash_key(x_pdci_node_key), cred.key_hash):
                return x_pdci_node_id
    raise HTTPException(detail="Missing, invalid or revoked node credential", **_UNAUTHORIZED)


def assert_identity(identity: str, node_id: str) -> None:
    """One node must not act as another: the authenticated identity must be the
    admin or the same node named in the request."""
    if identity != ADMIN and identity != node_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="node credential does not match the target node",
        )
