"""Production configuration loader backed by Google Cloud Secret Manager on cold start."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import logging
import os
from typing import Final, Mapping

try:
    from google.cloud import secretmanager
except ImportError:  # pragma: no cover - optional at import time until client is instantiated
    secretmanager = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# Default Secret Manager secret IDs (can be overridden via environment variables).
DEFAULT_SECRET_IDS: Final[dict[str, str]] = {
    "broker_api_key": "BROKER_API_KEY",
    "broker_api_secret": "BROKER_API_SECRET",
    "broker_access_token": "BROKER_ACCESS_TOKEN",
    "telegram_bot_token": "TELEGRAM_BOT_TOKEN",
    "telegram_chat_id": "TELEGRAM_CHAT_ID",
    "gemini_api_key": "GEMINI_API_KEY",
}


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Immutable production configuration resolved on cold start."""

    project_id: str
    broker_api_key: str = field(repr=False)
    broker_api_secret: str = field(repr=False)
    broker_access_token: str | None = field(default=None, repr=False)
    telegram_bot_token: str = field(default="", repr=False)
    telegram_chat_id: str = ""
    gemini_api_key: str = field(default="", repr=False)
    environment: str = "production"


class SecretManagerConfigLoader:
    """Fetches and caches secrets from Google Cloud Secret Manager during cold start."""

    def __init__(
        self,
        project_id: str | None = None,
        client: object | None = None,
        secret_version: str = "latest",
        allow_env_fallback: bool = False,
    ) -> None:
        resolved_project = (
            project_id
            or os.getenv("GCP_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or os.getenv("GCLOUD_PROJECT")
        )
        if not resolved_project:
            raise ValueError(
                "GCP project ID is required. Pass project_id or set GCP_PROJECT_ID / GOOGLE_CLOUD_PROJECT."
            )

        self.project_id: str = resolved_project
        self.secret_version: str = secret_version
        self.allow_env_fallback: bool = allow_env_fallback
        self._client = client

    @property
    def client(self):
        """Lazily initialize the SecretManagerServiceClient."""
        if self._client is None:
            if secretmanager is None:
                raise RuntimeError(
                    "google-cloud-secret-manager is not installed. "
                    "Install it via `pip install google-cloud-secret-manager`."
                )
            self._client = secretmanager.SecretManagerServiceClient()
        return self._client

    def build_secret_path(self, secret_id: str, version: str | None = None) -> str:
        """Build the fully qualified Secret Manager resource path."""
        resolved_version = version or self.secret_version
        return f"projects/{self.project_id}/secrets/{secret_id}/versions/{resolved_version}"

    def fetch_secret(
        self,
        secret_id: str,
        *,
        required: bool = True,
        version: str | None = None,
    ) -> str | None:
        """Fetch a single secret payload from Google Cloud Secret Manager."""
        resource_name = self.build_secret_path(secret_id, version=version)
        try:
            response = self.client.access_secret_version(request={"name": resource_name})
            payload = response.payload.data.decode("utf-8").strip()
            if not payload and required:
                raise ValueError(f"Secret '{secret_id}' resolved to an empty payload.")
            return payload
        except Exception as exc:
            if self.allow_env_fallback:
                env_val = os.getenv(secret_id)
                if env_val:
                    logger.warning(
                        "Falling back to environment variable for secret '%s' after Secret Manager error: %s",
                        secret_id,
                        type(exc).__name__,
                    )
                    return env_val.strip()
            if not required:
                logger.debug("Optional secret '%s' could not be loaded: %s", secret_id, exc)
                return None
            raise RuntimeError(
                f"Failed to fetch required secret '{secret_id}' from Secret Manager "
                f"(project='{self.project_id}'): {exc}"
            ) from exc

    def load(
        self,
        secret_id_overrides: Mapping[str, str] | None = None,
    ) -> AppConfig:
        """Fetch all required production secrets (broker, Telegram, Gemini) on cold start."""
        secret_ids = {**DEFAULT_SECRET_IDS, **(secret_id_overrides or {})}

        broker_api_key = self.fetch_secret(
            os.getenv("SECRET_ID_BROKER_API_KEY", secret_ids["broker_api_key"]),
            required=True,
        )
        broker_api_secret = self.fetch_secret(
            os.getenv("SECRET_ID_BROKER_API_SECRET", secret_ids["broker_api_secret"]),
            required=True,
        )
        broker_access_token = self.fetch_secret(
            os.getenv("SECRET_ID_BROKER_ACCESS_TOKEN", secret_ids["broker_access_token"]),
            required=False,
        )
        telegram_bot_token = self.fetch_secret(
            os.getenv("SECRET_ID_TELEGRAM_BOT_TOKEN", secret_ids["telegram_bot_token"]),
            required=True,
        )
        telegram_chat_id = self.fetch_secret(
            os.getenv("SECRET_ID_TELEGRAM_CHAT_ID", secret_ids["telegram_chat_id"]),
            required=False,
        )
        gemini_api_key = self.fetch_secret(
            os.getenv("SECRET_ID_GEMINI_API_KEY", secret_ids["gemini_api_key"]),
            required=True,
        )

        return AppConfig(
            project_id=self.project_id,
            broker_api_key=broker_api_key or "",
            broker_api_secret=broker_api_secret or "",
            broker_access_token=broker_access_token,
            telegram_bot_token=telegram_bot_token or "",
            telegram_chat_id=telegram_chat_id or os.getenv("TELEGRAM_CHAT_ID", ""),
            gemini_api_key=gemini_api_key or "",
            environment=os.getenv("APP_ENV", "production"),
        )


@lru_cache(maxsize=1)
def get_config(
    project_id: str | None = None,
    allow_env_fallback: bool = False,
) -> AppConfig:
    """Cold-start singleton accessor that fetches and caches production configuration."""
    loader = SecretManagerConfigLoader(
        project_id=project_id,
        allow_env_fallback=allow_env_fallback,
    )
    return loader.load()
