"""Small cryptographic helpers for cookie sessions and CSRF tokens."""

from datetime import datetime, timezone
import hashlib
import secrets

from starlette.responses import Response

from app.core.config import get_settings


SESSION_COOKIE_NAME = "cms_blogdev_session"
CSRF_HEADER_NAME = "X-CSRF-Token"


def generate_token() -> str:
    """Return a cryptographically secure, URL-safe opaque token."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Hash a bearer token before persisting it."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def set_session_cookie(response: Response, session_token: str, vence_en: datetime) -> None:
    """Set a sliding session cookie without exceeding the server expiration."""
    settings = get_settings()
    seconds_remaining = max(0, int((vence_en - datetime.now(timezone.utc)).total_seconds()))
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_token,
        max_age=seconds_remaining,
        httponly=True,
        secure=settings.cookie_secure,
        samesite=settings.cookie_samesite,
        path="/",
    )
