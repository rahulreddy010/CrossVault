import hashlib
import hmac
import secrets

from fastapi import HTTPException, Request, status

from crossvault.core.config import get_settings


def card_fingerprint(card_number: str) -> str:
    """Return a stable keyed digest without persisting the supplied card number."""
    key = hashlib.sha256(get_settings().secret_key.encode("utf-8")).digest()
    return hmac.new(key, card_number.encode("ascii"), hashlib.sha256).hexdigest()


def get_csrf_token(request: Request) -> str:
    token = request.session.get("csrf_token")
    if not isinstance(token, str):
        token = secrets.token_urlsafe(32)
        request.session["csrf_token"] = token
    return token


def validate_csrf_token(request: Request, submitted_token: str) -> None:
    expected_token = request.session.get("csrf_token")
    if (not isinstance(expected_token, str) or not submitted_token.isascii()
            or not hmac.compare_digest(expected_token, submitted_token)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Your form session expired. Reload and try again.")
