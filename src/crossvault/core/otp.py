import hashlib
import hmac
import secrets

from crossvault.core.config import get_settings


def _otp_key() -> bytes:
    return hashlib.sha256((get_settings().secret_key + ":otp:v1").encode("utf-8")).digest()


def _derive_code(nonce: str) -> str:
    digest = hmac.new(_otp_key(), b"crossvault-demo-otp:v1:" + nonce.encode("ascii"), hashlib.sha256).digest()
    return f"{int.from_bytes(digest[:8], 'big') % 1_000_000:06d}"


def _code_digest(nonce: str, code: str) -> str:
    message = b"crossvault-demo-otp-hash:v1:" + nonce.encode("ascii") + b":" + code.encode("ascii")
    return hmac.new(_otp_key(), message, hashlib.sha256).hexdigest()


def create_otp() -> tuple[str, str]:
    """Return a nonce and an OTP digest; the plaintext code is never stored."""
    nonce = secrets.token_hex(16)
    code = _derive_code(nonce)
    return nonce, _code_digest(nonce, code)


def new_bank_code() -> tuple[str, str, str]:
    """Return a delivery-only code and the nonce/digest pair safe to persist."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    nonce = secrets.token_hex(16)
    return code, nonce, _code_digest(nonce, code)


def display_otp(nonce: str) -> str:
    """Recreate the demo code for the isolated customer notification screen."""
    return _derive_code(nonce)


def verify_otp(nonce: str, supplied_code: str, expected_digest: str) -> bool:
    return hmac.compare_digest(_code_digest(nonce, supplied_code), expected_digest)
