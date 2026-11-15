"""Kite Connect session lifecycle: state machine, token persistence and expiry alerts.

Kite access tokens expire daily (~06:00 IST). This module makes that explicit:

- `SessionState.ACTIVE`  : a token is loaded and not known to be expired.
- `SessionState.EXPIRED` : Kite rejected the token (or its stored expiry passed).
- `SessionState.MISSING` : no token available at all.

Rules:
- A rejected token flips the state to EXPIRED and sends exactly ONE alert until a new login.
- The token is persisted as a new Secret Manager version with an `expires_at_epoch` label, so a
  restarted instance can reuse today's token and ignore yesterday's.
- Token values are never logged.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from enum import Enum
import logging
import threading
from typing import Any, Callable, Final

logger = logging.getLogger("mcxagent.kite_session")

IST_TZ: Final[timezone] = timezone(timedelta(hours=5, minutes=30))
# Kite invalidates access tokens every day at about 06:00 IST (documented by Zerodha).
TOKEN_EXPIRY_TIME_IST: Final[time] = time(6, 0)
TOKEN_SECRET_ID: Final[str] = "BROKER_ACCESS_TOKEN"
EXPIRY_LABEL: Final[str] = "expires_at_epoch"

_TOKEN_ERROR_MARKERS: Final[tuple[str, ...]] = (
    "invalid api_key or access_token",
    "invalid `api_key` or `access_token`",
    "tokenexception",
    "token is invalid or has expired",
    "incorrect `api_key` or `access_token`",
)


class SessionState(str, Enum):
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    MISSING = "MISSING"


def next_token_expiry(now: datetime | None = None) -> datetime:
    """Next 06:00 IST strictly after `now` (timezone-aware)."""
    current = (now or datetime.now(IST_TZ)).astimezone(IST_TZ)
    candidate = datetime.combine(current.date(), TOKEN_EXPIRY_TIME_IST, tzinfo=IST_TZ)
    if candidate <= current:
        candidate += timedelta(days=1)
    return candidate


def is_token_error(exc: BaseException) -> bool:
    """True when `exc` means Kite rejected our credentials (expired/invalid token)."""
    if type(exc).__name__ == "TokenException":
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    return any(marker in text for marker in _TOKEN_ERROR_MARKERS)


class SecretManagerTokenStore:
    """Persists the access token as a new Secret Manager version plus an expiry label."""

    def __init__(self, project_id: str, client: Any | None = None, secret_id: str = TOKEN_SECRET_ID) -> None:
        self.project_id = project_id
        self.secret_id = secret_id
        self._client = client

    @property
    def client(self) -> Any:
        if self._client is None:
            from google.cloud import secretmanager

            self._client = secretmanager.SecretManagerServiceClient()
        return self._client

    @property
    def _parent(self) -> str:
        return f"projects/{self.project_id}"

    @property
    def _secret_name(self) -> str:
        return f"{self._parent}/secrets/{self.secret_id}"

    def save(self, token: str, expires_at: datetime) -> None:
        """Create the secret if missing, add a version, and set the expiry label."""
        epoch = str(int(expires_at.timestamp()))
        try:
            self.client.get_secret(request={"name": self._secret_name})
        except Exception as exc:
            if type(exc).__name__ != "NotFound":
                raise
            self.client.create_secret(
                request={
                    "parent": self._parent,
                    "secret_id": self.secret_id,
                    "secret": {"replication": {"automatic": {}}, "labels": {EXPIRY_LABEL: epoch}},
                }
            )
        self.client.add_secret_version(
            request={"parent": self._secret_name, "payload": {"data": token.encode("utf-8")}}
        )
        self.client.update_secret(
            request={
                "secret": {"name": self._secret_name, "labels": {EXPIRY_LABEL: epoch}},
                "update_mask": {"paths": ["labels"]},
            }
        )

    def load(self, now: datetime | None = None) -> str | None:
        """Return the stored token only if its expiry label is still in the future."""
        secret = self.client.get_secret(request={"name": self._secret_name})
        labels = dict(getattr(secret, "labels", {}) or {})
        try:
            expires = datetime.fromtimestamp(int(labels[EXPIRY_LABEL]), tz=IST_TZ)
        except (KeyError, ValueError):
            logger.warning("Stored Kite token has no valid expiry label; ignoring it.")
            return None
        if expires <= (now or datetime.now(IST_TZ)):
            return None
        response = self.client.access_secret_version(request={"name": f"{self._secret_name}/versions/latest"})
        token = response.payload.data.decode("utf-8").strip()
        return token or None


class KiteSession:
    """Tracks session state, persists tokens, and raises a single alert on expiry."""

    def __init__(
        self,
        *,
        store: SecretManagerTokenStore | None = None,
        alert_fn: Callable[[str], None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.alert_fn = alert_fn
        self._clock = clock or (lambda: datetime.now(IST_TZ))
        self._lock = threading.Lock()
        self.state: SessionState = SessionState.MISSING
        self.expires_at: datetime | None = None
        self.last_error: str | None = None
        self._alerted: bool = False

    def mark_active(self, token: str, *, persist: bool = True) -> None:
        """Called after a successful login. Resets the alert latch and saves the token."""
        with self._lock:
            self.expires_at = next_token_expiry(self._clock())
            self.state = SessionState.ACTIVE if token else SessionState.MISSING
            self.last_error = None
            self._alerted = False
        if persist and token and self.store is not None:
            try:
                self.store.save(token, self.expires_at)
            except Exception as exc:
                # Never silent: without persistence a restart loses today's session.
                logger.error("Failed to persist Kite access token to Secret Manager: %s", type(exc).__name__)

    def restore(self) -> bool:
        """Load an unexpired stored token on startup. Returns True if one was restored."""
        if self.store is None:
            return False
        try:
            token = self.store.load(self._clock())
        except Exception as exc:
            logger.warning("Could not read stored Kite token (%s); session stays MISSING.", type(exc).__name__)
            return False
        if not token:
            return False
        self.mark_active(token, persist=False)
        self._restored_token = token
        return True

    @property
    def restored_token(self) -> str | None:
        return getattr(self, "_restored_token", None)

    def mark_missing(self) -> None:
        with self._lock:
            if self.state != SessionState.EXPIRED:
                self.state = SessionState.MISSING

    def check_expiry(self) -> SessionState:
        """Flip ACTIVE to EXPIRED when the stored expiry time has passed."""
        with self._lock:
            expired = (
                self.state == SessionState.ACTIVE
                and self.expires_at is not None
                and self._clock() >= self.expires_at
            )
        if expired:
            self.mark_expired("token passed its 06:00 IST expiry")
        return self.state

    def record_error(self, exc: BaseException) -> bool:
        """Inspect a Kite call failure. Returns True if it was a token error (state -> EXPIRED)."""
        if is_token_error(exc):
            self.mark_expired(f"{type(exc).__name__}: {exc}")
            return True
        return False

    def mark_expired(self, reason: str) -> None:
        with self._lock:
            self.state = SessionState.EXPIRED
            self.last_error = reason
            should_alert = not self._alerted
            self._alerted = True
        if should_alert:
            logger.error("Kite session EXPIRED: %s. Signals are halted until re-login.", reason)
            if self.alert_fn is not None:
                try:
                    self.alert_fn(
                        "Kite session expired or invalid. Signals are halted until you log in again "
                        "via the Kite login URL."
                    )
                except Exception as exc:
                    logger.error("Failed to send Kite-expired alert: %s", type(exc).__name__)

    @property
    def is_active(self) -> bool:
        return self.check_expiry() == SessionState.ACTIVE

    def snapshot(self) -> dict[str, Any]:
        """Safe-to-expose status (no secrets)."""
        state = self.check_expiry()
        return {
            "session_state": state.value,
            "token_expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "last_error": self.last_error,
        }
