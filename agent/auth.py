"""
auth.py — API key authentication dependency for FastAPI.

Set the NEUROOPS_API_KEY environment variable to enable auth.
If unset (empty string), authentication is disabled — safe for local dev.

Usage:
    from auth import verify_api_key
    from fastapi import Depends

    @app.post("/investigate", dependencies=[Depends(verify_api_key)])
    async def investigate(...):
        ...
"""
import hmac
import os

import structlog
from fastapi import Header, HTTPException, status

logger = structlog.get_logger()


def get_configured_api_key() -> str:
    """Read the configured API key at request time so tests and reloads see env changes."""
    return os.getenv("NEUROOPS_API_KEY", "")


def api_key_headers() -> dict[str, str]:
    """Return the outbound API key header when authentication is configured."""
    key = get_configured_api_key()
    return {"X-API-Key": key} if key else {}


def validate_api_key(provided_key: str | None) -> None:
    """Raise HTTP 401 when a key is configured and the provided key does not match."""
    expected_key = get_configured_api_key()
    if not expected_key:
        return  # Auth disabled — dev mode
    if not provided_key or not hmac.compare_digest(
        provided_key.encode("utf-8"), expected_key.encode("utf-8")
    ):
        logger.warning("Rejected request: invalid or missing X-API-Key header")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"error": "unauthorized", "message": "Invalid or missing X-API-Key header"},
            headers={"WWW-Authenticate": "ApiKey"},
        )


def verify_api_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
    """FastAPI dependency — validates X-API-Key header when NEUROOPS_API_KEY is configured."""
    validate_api_key(x_api_key)
