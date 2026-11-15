"""Admin API key protection for state-changing and diagnostic routes.

The key comes from env `ADMIN_API_KEY` or the Secret Manager secret of the same name. If it is not
configured, protected routes answer 403 (fail closed). Comparison is constant-time.
"""

from __future__ import annotations

import hmac
import logging
import os
from functools import lru_cache

from fastapi import Header, HTTPException, status

logger = logging.getLogger("mcxagent.admin_auth")


@lru_cache(maxsize=1)
def _secret_manager_key() -> str:
    try:
        from core.config import SecretManagerConfigLoader

        return (SecretManagerConfigLoader().fetch_secret("ADMIN_API_KEY") or "").strip()
    except Exception as exc:  # pragma: no cover - depends on GCP
        logger.warning("Could not read ADMIN_API_KEY from Secret Manager: %s", type(exc).__name__)
        return ""


def configured_admin_key() -> str:
    return (os.environ.get("ADMIN_API_KEY") or "").strip() or _secret_manager_key()


def require_admin_key(x_admin_key: str | None = Header(default=None)) -> None:
    """FastAPI dependency: 403 unless the `X-Admin-Key` header matches the configured key."""
    expected = configured_admin_key()
    if not expected:
        logger.error("Admin route called but ADMIN_API_KEY is not configured; refusing.")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin API key is not configured.")
    # A non-str value (e.g. an unresolved Header default when called directly) counts as missing.
    if not isinstance(x_admin_key, str) or not x_admin_key or not hmac.compare_digest(x_admin_key.encode(), expected.encode()):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid admin key.")
