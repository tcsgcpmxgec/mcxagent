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
    """Loads configuration from standard environment variables first, falling back to GCP Secret Manager."""

    def __init__(
        self,
        project_id: str | None = None,
        client: object | None = None,
        secret_version: str = "latest",
        allow_env_fallback: bool = True,
    ) -> None:
        resolved_project = (
            project_id
            or os.environ.get("GCP_PROJECT_ID")
            or os.environ.get("GOOGLE_CLOUD_PROJECT")
            or os.environ.get("GCLOUD_PROJECT")
            or ""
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
        required: bool = False,
        version: str | None = None,
        env_var_name: str | None = None,
    ) -> str | None:
        """Resolve secret from os.environ.get(...) first; only query Secret Manager if missing or empty."""
        primary_env_key = env_var_name or secret_id
        env_val = (os.environ.get(primary_env_key) or os.environ.get(secret_id) or "").strip()
        if env_val:
            logger.debug("Loaded '%s' from environment variable '%s'.", secret_id, primary_env_key)
            return env_val

        if not self.project_id:
            logger.debug("Skipping Secret Manager lookup for '%s': set GCP_PROJECT_ID or use an environment secret.", secret_id)
            return None if not required else ""

        resource_name = self.build_secret_path(secret_id, version=version)
        try:
            response = self.client.access_secret_version(request={"name": resource_name})
            payload = response.payload.data.decode("utf-8").strip()
            if payload:
                return payload
            logger.debug("Secret '%s' in Secret Manager resolved to an empty payload.", secret_id)
            return None if not required else ""
        except Exception as exc:
            logger.debug(
                "Secret Manager lookup for '%s' (project='%s') skipped/unavailable (%s: %s).",
                secret_id,
                self.project_id,
                type(exc).__name__,
                exc,
            )
            return None if not required else ""

    def load(
        self,
        secret_id_overrides: Mapping[str, str] | None = None,
    ) -> AppConfig:
        """Load production secrets (broker, Telegram, Gemini) checking os.environ first, then Secret Manager."""
        secret_ids = {**DEFAULT_SECRET_IDS, **(secret_id_overrides or {})}

        # 1. Broker credentials: check os.environ.get(...) first, fall back to Secret Manager only if empty/missing
        broker_api_key = (os.environ.get("BROKER_API_KEY") or "").strip()
        if not broker_api_key:
            broker_api_key = (
                self.fetch_secret(
                    os.environ.get("SECRET_ID_BROKER_API_KEY", secret_ids["broker_api_key"]),
                    required=False,
                    env_var_name="BROKER_API_KEY",
                )
                or ""
            )

        broker_api_secret = (os.environ.get("BROKER_API_SECRET") or "").strip()
        if not broker_api_secret:
            broker_api_secret = (
                self.fetch_secret(
                    os.environ.get("SECRET_ID_BROKER_API_SECRET", secret_ids["broker_api_secret"]),
                    required=False,
                    env_var_name="BROKER_API_SECRET",
                )
                or ""
            )

        broker_access_token = (os.environ.get("BROKER_ACCESS_TOKEN") or "").strip() or None
        if not broker_access_token:
            broker_access_token = self.fetch_secret(
                os.environ.get("SECRET_ID_BROKER_ACCESS_TOKEN", secret_ids["broker_access_token"]),
                required=False,
                env_var_name="BROKER_ACCESS_TOKEN",
            )

        # 2. Telegram & Gemini credentials: check os.environ.get(...) first, then Secret Manager
        telegram_bot_token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
        if not telegram_bot_token:
            telegram_bot_token = (
                self.fetch_secret(
                    os.environ.get("SECRET_ID_TELEGRAM_BOT_TOKEN", secret_ids["telegram_bot_token"]),
                    required=False,
                    env_var_name="TELEGRAM_BOT_TOKEN",
                )
                or ""
            )

        telegram_chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
        if not telegram_chat_id:
            telegram_chat_id = (
                self.fetch_secret(
                    os.environ.get("SECRET_ID_TELEGRAM_CHAT_ID", secret_ids["telegram_chat_id"]),
                    required=False,
                    env_var_name="TELEGRAM_CHAT_ID",
                )
                or ""
            )

        gemini_api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
        if not gemini_api_key:
            gemini_api_key = (
                self.fetch_secret(
                    os.environ.get("SECRET_ID_GEMINI_API_KEY", secret_ids["gemini_api_key"]),
                    required=False,
                    env_var_name="GEMINI_API_KEY",
                )
                or ""
            )

        return AppConfig(
            project_id=self.project_id,
            broker_api_key=broker_api_key,
            broker_api_secret=broker_api_secret,
            broker_access_token=broker_access_token,
            telegram_bot_token=telegram_bot_token,
            telegram_chat_id=telegram_chat_id,
            gemini_api_key=gemini_api_key,
            environment=os.environ.get("APP_ENV", "production"),
        )


@lru_cache(maxsize=1)
def get_config(
    project_id: str | None = None,
    allow_env_fallback: bool = True,
) -> AppConfig:
    """Cold-start singleton accessor that fetches and caches production configuration."""
    loader = SecretManagerConfigLoader(
        project_id=project_id,
        allow_env_fallback=allow_env_fallback,
    )
    return loader.load()
