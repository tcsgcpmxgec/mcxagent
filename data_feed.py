"""Zerodha Kite Connect intraday historical candle and live tick data feed.

Features:
1. Fetches broker credentials (`BROKER_API_KEY`, `BROKER_API_SECRET`, `BROKER_ACCESS_TOKEN`)
   securely from Google Cloud Secret Manager via `core.config`.
2. Queries live Zerodha Kite Connect REST APIs (`historical_data`, `quote`, `ltp`) for
   intraday 5-minute OHLCV+OI candles and real-time ticks on CRUDEOIL and CRUDEOILM.
3. Live-only: outside APP_ENV=test there are no cached, seeded or CSV fallbacks. When Kite is
   unavailable the feed raises `NoLiveDataError` and callers must produce no signal.
"""

from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import io
import logging
from core import kite_retry
import math
import os
from pathlib import Path
import time
from typing import Any, Final, Sequence

from core.config import SecretManagerConfigLoader, get_config
from core.contracts import CRUDEOIL, CRUDEOILM, normalize_base_symbol
from core.kite_session import KiteSession, SecretManagerTokenStore, SessionState

try:
    import numpy as np
    import pandas as pd
except ImportError:  # pragma: no cover - lightweight DataFrame-compatible fallback when pandas is absent
    np = None  # type: ignore[assignment]
    pd = None  # type: ignore[assignment]

try:
    from kiteconnect import KiteConnect
except ImportError:  # pragma: no cover
    KiteConnect = None  # type: ignore[assignment]

try:
    from google.cloud import storage as gcs_storage
except ImportError:  # pragma: no cover
    gcs_storage = None  # type: ignore[assignment]

logger = logging.getLogger("mcxagent.data_feed")

IST_TZ: Final[timezone] = timezone(timedelta(hours=5, minutes=30))
ROOT_DIR: Final[Path] = Path(__file__).resolve().parent
DEFAULT_CACHE_DIR: Final[Path] = ROOT_DIR / "data" / "historical"



class NoLiveDataError(RuntimeError):
    """Raised when live Kite data is unavailable. Callers must not substitute cached or seeded data."""


def live_only_mode() -> bool:
    """True everywhere except APP_ENV=test. In live-only mode there are no seeded/CSV/GCS fallbacks."""
    return os.getenv("APP_ENV", "production").strip().lower() != "test"


CANONICAL_COLUMNS: Final[tuple[str, ...]] = (
    "timestamp",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "oi",
)

DEFAULT_INSTRUMENT_TOKENS: Final[dict[str, int]] = {
    CRUDEOIL.symbol: int(os.getenv("KITE_TOKEN_CRUDEOIL", "670001")),
    CRUDEOILM.symbol: int(os.getenv("KITE_TOKEN_CRUDEOILM", "670002")),
}


class VectorSeries(list):
    """Lightweight vectorized numeric column supporting NumPy/Pandas-style arithmetic when pandas is absent."""

    def __abs__(self) -> VectorSeries:
        return VectorSeries(abs(float(x)) for x in self)

    def __sub__(self, other: Any) -> VectorSeries:
        if isinstance(other, Sequence):
            return VectorSeries(float(a) - float(b) for a, b in zip(self, other))
        val = float(other)
        return VectorSeries(float(a) - val for a in self)

    def __add__(self, other: Any) -> VectorSeries:
        if isinstance(other, Sequence):
            return VectorSeries(float(a) + float(b) for a, b in zip(self, other))
        val = float(other)
        return VectorSeries(float(a) + val for a in self)

    def __mul__(self, other: Any) -> VectorSeries:
        if isinstance(other, Sequence):
            return VectorSeries(float(a) * float(b) for a, b in zip(self, other))
        val = float(other)
        return VectorSeries(float(a) * val for a in self)

    def __truediv__(self, other: Any) -> VectorSeries:
        if isinstance(other, Sequence):
            return VectorSeries(
                (float(a) / float(b)) if float(b) != 0.0 else 0.0
                for a, b in zip(self, other)
            )
        val = float(other)
        return VectorSeries((float(a) / val) if val != 0.0 else 0.0 for a in self)

    def shift(self, periods: int = 1) -> VectorSeries:
        if not self or periods <= 0:
            return VectorSeries(self)
        first = self[0]
        return VectorSeries([first] * min(periods, len(self)) + list(self[:-periods]))

    def max(self) -> float:
        return max(float(x) for x in self) if self else 0.0

    def min(self) -> float:
        return min(float(x) for x in self) if self else 0.0

    def sum(self) -> float:
        return sum(float(x) for x in self)

    def mean(self) -> float:
        return (self.sum() / len(self)) if self else 0.0

    def to_numpy(self) -> Any:
        if np is not None:
            return np.asarray(self, dtype=float)
        return list(self)


class CandleFrame:
    """DataFrame-compatible tabular container used when pandas is not installed in the local sandbox."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows: list[dict[str, Any]] = [dict(r) for r in rows]
        self.columns: list[str] = list(self._rows[0].keys()) if self._rows else list(CANONICAL_COLUMNS)

    @property
    def empty(self) -> bool:
        return len(self._rows) == 0

    def __len__(self) -> int:
        return len(self._rows)

    def copy(self) -> CandleFrame:
        return CandleFrame(self._rows)

    def tail(self, n: int) -> CandleFrame:
        return CandleFrame(self._rows[-n:] if n > 0 else [])

    def __getitem__(self, key: str) -> VectorSeries:
        if key in ("open", "high", "low", "close", "volume", "oi") or (
            self._rows and isinstance(self._rows[0].get(key), (int, float))
        ):
            return VectorSeries(float(r.get(key, 0.0)) for r in self._rows)
        return VectorSeries(r.get(key) for r in self._rows)

    def __setitem__(self, key: str, values: Sequence[Any] | float | int) -> None:
        if key not in self.columns:
            self.columns.append(key)
        if isinstance(values, Sequence) and not isinstance(values, (str, bytes)):
            for row, val in zip(self._rows, values):
                row[key] = val
        else:
            for row in self._rows:
                row[key] = values

    def to_dict(self, orient: str = "records") -> list[dict[str, Any]]:
        if orient == "records":
            return [dict(r) for r in self._rows]
        raise ValueError(f"Unsupported orient: {orient}")


def build_candle_dataframe(rows: Sequence[dict[str, Any]]) -> Any:
    """Construct a standardized pandas DataFrame (or CandleFrame fallback) with canonical columns."""
    normalized_rows: list[dict[str, Any]] = []
    for raw in rows:
        lowered = {str(k).strip().lower(): v for k, v in raw.items() if k is not None}
        ts = lowered.get("timestamp") or lowered.get("date") or ""
        if isinstance(ts, datetime):
            ts_str = ts.isoformat()
        else:
            ts_str = str(ts)

        normalized_rows.append(
            {
                "timestamp": ts_str,
                "open": float(lowered["open"]),
                "high": float(lowered["high"]),
                "low": float(lowered["low"]),
                "close": float(lowered["close"]),
                "volume": float(lowered.get("volume", 0.0)),
                "oi": float(lowered.get("oi", lowered.get("open_interest", 0.0))),
            }
        )

    if pd is not None:
        df = pd.DataFrame(normalized_rows, columns=list(CANONICAL_COLUMNS))
        return df
    return CandleFrame(normalized_rows)


@dataclass(frozen=True, slots=True)
class LiveTickQuote:
    """Normalized live tick quote fetched from Kite Connect or fallback cache."""

    symbol: str
    instrument_token: int
    ltp: float
    open: float
    high: float
    low: float
    close: float
    volume: float
    oi: float
    timestamp: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class KiteDataFeed:
    """Ingests intraday historical candles and live ticks from Zerodha Kite Connect with CSV/GCS fallback."""

    def __init__(
        self,
        *,
        project_id: str | None = None,
        api_key: str | None = None,
        api_secret: str | None = None,
        access_token: str | None = None,
        cache_dir: str | Path = DEFAULT_CACHE_DIR,
        gcs_bucket_name: str | None = None,
        kite_client: Any | None = None,
        secret_loader: SecretManagerConfigLoader | None = None,
        session: KiteSession | None = None,
    ) -> None:
        self.project_id = (
            project_id
            or os.getenv("GCP_PROJECT_ID")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
            or "mcx01-514711"
        )
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.gcs_bucket_name = gcs_bucket_name or os.getenv("GCS_HISTORICAL_BUCKET")
        self._kite_client = kite_client
        self._secret_loader = secret_loader

        # Resolve broker credentials via Secret Manager (with clean env fallback)
        resolved_key, resolved_secret, resolved_token = self._resolve_broker_credentials(
            api_key=api_key,
            api_secret=api_secret,
            access_token=access_token,
        )
        self.api_key = resolved_key
        self.api_secret = resolved_secret
        self.access_token = resolved_token
        self.session = session or KiteSession(store=SecretManagerTokenStore(self.project_id))
        if access_token is None and self.session.restore():
            # Prefer the expiry-checked stored token over whatever the config loader returned.
            self.access_token = self.session.restored_token or resolved_token
        elif resolved_token:
            # Token age is unknown here; the first Kite rejection flips the session to EXPIRED.
            self.session.mark_active(resolved_token, persist=False)
        self.last_data_source: str = "UNINITIALIZED"
        self._cached_mcx_contracts: dict[str, dict[str, Any]] = {}
        self._mcx_candidates: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        self._instruments_cached_date: str | None = None
        self._last_reload_attempt: float = 0.0

    def try_reload_session(self, *, min_interval_s: float = 30.0) -> bool:
        """If the current session is not active, check Secret Manager for a fresh unexpired token.

        Rate-limited to at most once every ``min_interval_s`` seconds so 5-second engine cycles
        never hammer Secret Manager. Returns True when a fresh session was restored.
        """
        if self.session.is_active:
            return True
        now_m = time.monotonic()
        if min_interval_s > 0 and (now_m - self._last_reload_attempt) < min_interval_s:
            return False
        self._last_reload_attempt = now_m
        if not self.session.restore():
            return False
        token = (self.session.restored_token or "").strip()
        if not token:
            return False
        self.access_token = token
        os.environ["BROKER_ACCESS_TOKEN"] = token
        try:
            get_config.cache_clear()
        except Exception:
            pass
        self._kite_client = None
        self._cached_mcx_contracts.clear()
        self._mcx_candidates.clear()
        self._instruments_cached_date = None
        logger.info("Restored fresh Kite access token from Secret Manager.")
        return True

    def _resolve_broker_credentials(
        self,
        *,
        api_key: str | None,
        api_secret: str | None,
        access_token: str | None,
    ) -> tuple[str, str, str]:
        env_key = (api_key or os.environ.get("BROKER_API_KEY") or "").strip()
        env_secret = (api_secret or os.environ.get("BROKER_API_SECRET") or "").strip()
        env_token = (access_token or os.environ.get("BROKER_ACCESS_TOKEN") or "").strip()
        if env_key and env_token:
            return env_key, env_secret, env_token

        try:
            if self._secret_loader is not None:
                cfg = self._secret_loader.load()
            else:
                cfg = get_config(project_id=self.project_id, allow_env_fallback=True)
            return (
                env_key or cfg.broker_api_key,
                env_secret or cfg.broker_api_secret,
                env_token or (cfg.broker_access_token or ""),
            )
        except Exception as exc:
            logger.debug(
                "Secret Manager credential lookup fell back to environment/cache mode: %s",
                exc,
            )
            return env_key, env_secret, env_token

    @property
    def kite(self) -> Any | None:
        """Return an authenticated KiteConnect client if credentials and package are available."""
        if self.session.check_expiry() == SessionState.EXPIRED:
            return None
        latest_key = (os.environ.get("BROKER_API_KEY") or self.api_key or "").strip()
        latest_token = (os.environ.get("BROKER_ACCESS_TOKEN") or self.access_token or "").strip()
        if latest_key and latest_token and (latest_key != self.api_key or latest_token != self.access_token):
            self.api_key = latest_key
            self.access_token = latest_token
            self._kite_client = None

        if self._kite_client is not None:
            return self._kite_client
        if KiteConnect is None or not self.api_key or not self.access_token:
            return None
        client = KiteConnect(api_key=self.api_key)
        client.set_access_token(self.access_token)
        self._kite_client = client
        return self._kite_client

    def get_login_url(self, api_key: str | None = None) -> str:
        """Return the Zerodha Kite Connect OAuth login URL for generating a daily `request_token`."""
        resolved_key = (api_key or os.environ.get("BROKER_API_KEY") or self.api_key or "").strip()
        if KiteConnect is not None and resolved_key:
            try:
                return str(KiteConnect(api_key=resolved_key).login_url())
            except Exception:
                pass
        return f"https://kite.zerodha.com/connect/login?v=3&api_key={resolved_key}"

    def activate_session(
        self,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        request_token: str | None = None,
        access_token: str | None = None,
    ) -> dict[str, Any]:
        """Exchange a Zerodha `request_token` (or bind a direct `access_token`) and activate live Kite data."""
        resolved_key = (api_key or os.environ.get("BROKER_API_KEY") or self.api_key or "").strip()
        resolved_secret = (api_secret or os.environ.get("BROKER_API_SECRET") or self.api_secret or "").strip()
        resolved_token = (access_token or "").strip()
        req_token = (request_token or "").strip()
        if "request_token=" in req_token:
            from urllib.parse import parse_qs, urlparse

            parsed_qs = parse_qs(urlparse(req_token).query or req_token.split("?", 1)[-1])
            if parsed_qs.get("request_token"):
                req_token = parsed_qs["request_token"][0].strip()

        if not resolved_key:
            raise ValueError("BROKER_API_KEY is required to activate a Zerodha Kite session.")

        os.environ["BROKER_API_KEY"] = resolved_key
        self.api_key = resolved_key
        if resolved_secret:
            os.environ["BROKER_API_SECRET"] = resolved_secret
            self.api_secret = resolved_secret

        user_profile: dict[str, Any] = {}
        if req_token and not resolved_token:
            if not resolved_secret:
                raise ValueError("BROKER_API_SECRET is required to exchange request_token for access_token.")
            if KiteConnect is None:
                raise RuntimeError("kiteconnect package is not installed.")
            kite_tmp = KiteConnect(api_key=resolved_key)
            session_data = kite_tmp.generate_session(req_token, api_secret=resolved_secret)
            resolved_token = str(session_data.get("access_token", "")).strip()
            user_profile = {
                "user_id": session_data.get("user_id"),
                "user_name": session_data.get("user_name"),
                "user_shortname": session_data.get("user_shortname"),
                "email": session_data.get("email"),
                "broker": session_data.get("broker", "ZERODHA"),
            }

        if not resolved_token:
            return {
                "status": "CREDENTIALS_SAVED_AWAITING_LOGIN",
                "connected": False,
                "api_key_masked": f"{resolved_key[:4]}***{resolved_key[-2:]}" if len(resolved_key) > 6 else "***",
                "login_url": self.get_login_url(resolved_key),
                "message": "API Key & Secret saved. Open login_url to complete Zerodha login and obtain request_token.",
            }

        os.environ["BROKER_ACCESS_TOKEN"] = resolved_token
        try:
            get_config.cache_clear()
        except Exception:
            pass

        self.api_key = resolved_key
        if resolved_secret:
            self.api_secret = resolved_secret
        self.access_token = resolved_token
        self._kite_client = None
        self._cached_mcx_contracts.clear()
        self._mcx_candidates.clear()
        self._instruments_cached_date = None
        self.session.mark_active(resolved_token)

        try:
            crude_contract = self.resolve_active_mcx_contract("CRUDEOIL")
            crude_mini_contract = self.resolve_active_mcx_contract("CRUDEOILM")
        except NoLiveDataError as exc:
            crude_contract = crude_mini_contract = {"error": str(exc)}
        masked_key = f"{resolved_key[:4]}***{resolved_key[-2:]}" if len(resolved_key) > 6 else "***"
        masked_token = f"{resolved_token[:4]}***{resolved_token[-4:]}" if len(resolved_token) > 8 else "***"

        return {
            "status": "LIVE_SESSION_ACTIVE",
            "connected": self.kite is not None,
            "api_key_masked": masked_key,
            "access_token_masked": masked_token,
            "user_profile": user_profile,
            "contracts": {
                "CRUDEOIL": crude_contract,
                "CRUDEOILM": crude_mini_contract,
            },
        }

    def resolve_active_mcx_contract(self, symbol: str) -> dict[str, Any]:
        """Resolve the nearest non-expired MCX Futures contract (`tradingsymbol` and `instrument_token`) via Kite."""
        base = normalize_base_symbol(symbol)
        today_str = datetime.now(IST_TZ).date().isoformat()

        env_token = os.environ.get(f"KITE_TOKEN_{base}", "").strip()
        env_tsym = os.environ.get(f"KITE_TRADINGSYMBOL_{base}", "").strip().upper()
        if env_token and env_tsym:
            return {
                "symbol": base,
                "tradingsymbol": env_tsym,
                "instrument_token": int(env_token),
                "expiry": today_str,
                "source": "ENV_OVERRIDE",
            }

        if self._instruments_cached_date == today_str and base in self._cached_mcx_contracts:
            return self._cached_mcx_contracts[base]

        if self.kite is not None and hasattr(self.kite, "instruments"):
            try:
                instruments = self.mcx_instruments()
                fut_candidates: list[tuple[str, dict[str, Any]]] = []
                for inst in instruments:
                    inst_name = str(inst.get("name", "")).strip().upper()
                    inst_type = str(inst.get("instrument_type", "")).strip().upper()
                    if inst_name == base and inst_type == "FUT":
                        exp = inst.get("expiry")
                        exp_str = exp.isoformat() if hasattr(exp, "isoformat") else str(exp or "")
                        if not exp_str or exp_str >= today_str:
                            fut_candidates.append((exp_str, inst))
                if fut_candidates:
                    fut_candidates.sort(key=lambda item: item[0])
                    # One roll rule for the whole system: cmv.contracts (N trading days before expiry).
                    from cmv.config import CmvConfig
                    from cmv.contracts import futures_from_dump, select

                    pair = select(futures_from_dump(instruments, base), datetime.now(IST_TZ).date(),
                                  CmvConfig.from_env().roll_trading_days)
                    chosen_exp, chosen_inst = next(
                        (c for c in fut_candidates if str(c[1].get("tradingsymbol", "")).upper() == pair.m1.tradingsymbol),
                        fut_candidates[0])
                    resolved = {
                        "symbol": base,
                        "tradingsymbol": str(chosen_inst.get("tradingsymbol", base)).strip().upper(),
                        "instrument_token": int(chosen_inst.get("instrument_token", DEFAULT_INSTRUMENT_TOKENS[base])),
                        "expiry": chosen_exp,
                        "days_to_expiry": self._days_to_expiry(chosen_exp),
                        "source": "KITE_INSTRUMENTS_MCX",
                    }
                    self._cached_mcx_contracts[base] = resolved
                    self._mcx_candidates[base] = fut_candidates
                    self._instruments_cached_date = today_str
                    return resolved
            except Exception as exc:
                logger.debug("Kite instruments('MCX') lookup skipped for %s: %s", base, exc)

        if live_only_mode():
            raise NoLiveDataError(
                f"Could not resolve the active MCX contract for {base} from Kite instruments."
            )
        fallback = {
            "symbol": base,
            "tradingsymbol": env_tsym or base,
            "instrument_token": int(env_token) if env_token else DEFAULT_INSTRUMENT_TOKENS[base],
            "expiry": today_str,
            "source": "DEFAULT_FALLBACK",
        }
        return fallback

    def mcx_instruments(self) -> list[dict[str, Any]]:
        """Kite's MCX instruments dump, fetched once per IST day (expiries come from here, never hard-coded)."""
        today_str = datetime.now(IST_TZ).date().isoformat()
        if getattr(self, "_dump_date", None) == today_str and getattr(self, "_dump", None):
            return self._dump
        if self.kite is None:
            raise NoLiveDataError(f"No active Kite session (state={self.session.state.value}); no instruments dump.")
        self._dump = list(kite_retry.call(self.kite.instruments, "MCX") or [])
        self._dump_date = today_str
        return self._dump

    def fetch_quotes(self, tradingsymbols: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Live LTP and exchange timestamp for several MCX contracts in ONE quote call. Fails closed (raises)."""
        if self.kite is None:
            raise NoLiveDataError(f"No active Kite session (state={self.session.state.value}); cannot fetch quotes.")
        keys = [f"MCX:{t}" for t in tradingsymbols]
        try:
            raw = kite_retry.call(self.kite.quote, keys) or {}
        except Exception as exc:
            self.session.record_error(exc)
            raise NoLiveDataError(f"Kite quote failed: {type(exc).__name__}") from exc
        out = {}
        for t, k in zip(tradingsymbols, keys):
            q = raw.get(k)
            if q and float(q.get("last_price") or 0) > 0:
                ts = q.get("timestamp") or q.get("last_trade_time")  # quote time (feed freshness)
                lt = q.get("last_trade_time")
                out[t] = {"ltp": float(q["last_price"]), "timestamp": ts.isoformat() if isinstance(ts, datetime) else ts,
                          "last_trade_time": lt.isoformat() if isinstance(lt, datetime) else lt,
                          "oi": float(q.get("oi") or 0), "volume": float(q.get("volume") or 0)}
        return out

    def next_mcx_contract(self, symbol: str) -> dict[str, Any] | None:
        """The contract after the active one (the one the engine rolls to), or None if Kite lists no later one.

        Used to keep the next month's history stored so levels exist on the first day after a roll.
        """
        base = normalize_base_symbol(symbol)
        active = self.resolve_active_mcx_contract(base)
        for exp, inst in self._mcx_candidates.get(base, []):
            if exp and exp > str(active.get("expiry", "")):
                return {
                    "symbol": base,
                    "tradingsymbol": str(inst.get("tradingsymbol", base)).strip().upper(),
                    "instrument_token": int(inst.get("instrument_token", 0)),
                    "expiry": exp,
                    "days_to_expiry": self._days_to_expiry(exp),
                    "source": "KITE_INSTRUMENTS_MCX",
                }
        return None

    @staticmethod
    def _days_to_expiry(expiry: str) -> int | None:
        try:
            return (datetime.fromisoformat(expiry).date() - datetime.now(IST_TZ).date()).days
        except (ValueError, TypeError):
            return None

    def resolve_instrument_token(self, symbol: str, custom_token: int | None = None) -> int:
        if custom_token is not None:
            return int(custom_token)
        contract = self.resolve_active_mcx_contract(symbol)
        return int(contract["instrument_token"])

    def _local_csv_candidates(self, symbol: str, interval: str) -> list[Path]:
        base = normalize_base_symbol(symbol)
        norm_interval = interval.replace("minute", "m").replace("5m", "5m")
        if interval == "5minute":
            norm_interval = "5m"
        return [
            self.cache_dir / f"{base}_{norm_interval}.csv",
            self.cache_dir / f"{base}_{norm_interval}_sample.csv",
            self.cache_dir / f"CRUDEOIL_{norm_interval}_sample.csv",
            self.cache_dir / "CRUDEOIL_5m_sample.csv",
        ]

    def _save_to_local_csv(self, symbol: str, interval: str, rows: Sequence[dict[str, Any]]) -> Path:
        base = normalize_base_symbol(symbol)
        norm_interval = "5m" if interval in ("5minute", "5m") else interval
        target_path = self.cache_dir / f"{base}_{norm_interval}.csv"
        with target_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(CANONICAL_COLUMNS))
            writer.writeheader()
            for r in rows:
                writer.writerow(
                    {
                        "timestamp": r.get("timestamp") or r.get("date", ""),
                        "open": r["open"],
                        "high": r["high"],
                        "low": r["low"],
                        "close": r["close"],
                        "volume": r.get("volume", 0.0),
                        "oi": r.get("oi", 0.0),
                    }
                )
        return target_path

    def _load_from_gcs_csv(self, symbol: str, interval: str) -> list[dict[str, Any]] | None:
        if not self.gcs_bucket_name or gcs_storage is None:
            return None
        base = normalize_base_symbol(symbol)
        norm_interval = "5m" if interval in ("5minute", "5m") else interval
        blob_name = f"historical/{base}_{norm_interval}.csv"
        try:
            client = gcs_storage.Client(project=self.project_id)
            bucket = client.bucket(self.gcs_bucket_name)
            blob = bucket.blob(blob_name)
            if not blob.exists():
                return None
            csv_text = blob.download_as_text(encoding="utf-8")
            reader = csv.DictReader(io.StringIO(csv_text))
            return list(reader)
        except Exception as exc:
            logger.debug("GCS CSV cache lookup skipped (%s): %s", blob_name, exc)
            return None

    def _load_from_local_csv(
        self,
        symbol: str,
        interval: str,
        explicit_path: str | Path | None = None,
    ) -> tuple[list[dict[str, Any]], Path]:
        if explicit_path is not None:
            p = Path(explicit_path)
            if not p.exists():
                raise FileNotFoundError(f"Explicit historical CSV file not found: {p}")
            candidates = [p]
        else:
            candidates = [c for c in self._local_csv_candidates(symbol, interval) if c.exists()]

        if not candidates:
            if live_only_mode():
                raise NoLiveDataError(f"No cached candles for {symbol}; seeded sample data is disabled outside APP_ENV=test.")
            # Test-only: generate a small synthetic 5-minute session dataset in cache_dir
            seeded_path = self._seed_intraday_csv(symbol)
            candidates = [seeded_path]

        chosen = candidates[0]
        with chosen.open("r", newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            rows = list(reader)
        return rows, chosen

    def _seed_intraday_csv(self, symbol: str) -> Path:
        base = normalize_base_symbol(symbol)
        sample_rows = [
            {"timestamp": "2026-03-30T09:00:00", "open": 6118.0, "high": 6124.0, "low": 6114.0, "close": 6120.0, "volume": 8400, "oi": 14200},
            {"timestamp": "2026-03-30T09:05:00", "open": 6120.0, "high": 6125.0, "low": 6116.0, "close": 6122.0, "volume": 9100, "oi": 14350},
            {"timestamp": "2026-03-30T09:10:00", "open": 6122.0, "high": 6126.0, "low": 6118.0, "close": 6123.0, "volume": 8800, "oi": 14400},
            {"timestamp": "2026-03-30T09:15:00", "open": 6123.0, "high": 6127.0, "low": 6119.0, "close": 6124.0, "volume": 9500, "oi": 14520},
            {"timestamp": "2026-03-30T09:20:00", "open": 6124.0, "high": 6128.0, "low": 6120.0, "close": 6125.0, "volume": 10200, "oi": 14680},
            {"timestamp": "2026-03-30T09:25:00", "open": 6125.0, "high": 6148.0, "low": 6123.0, "close": 6145.0, "volume": 26400, "oi": 15900},
            {"timestamp": "2026-03-30T09:30:00", "open": 6145.0, "high": 6162.0, "low": 6141.0, "close": 6158.0, "volume": 22100, "oi": 16400},
            {"timestamp": "2026-03-30T09:35:00", "open": 6158.0, "high": 6176.0, "low": 6154.0, "close": 6172.0, "volume": 24800, "oi": 17100},
            {"timestamp": "2026-03-30T09:40:00", "open": 6172.0, "high": 6185.0, "low": 6168.0, "close": 6180.0, "volume": 19500, "oi": 17450},
            {"timestamp": "2026-03-30T09:45:00", "open": 6180.0, "high": 6183.0, "low": 6174.0, "close": 6178.0, "volume": 11200, "oi": 17300},
            {"timestamp": "2026-03-30T09:50:00", "open": 6178.0, "high": 6182.0, "low": 6173.0, "close": 6177.0, "volume": 10500, "oi": 17250},
            {"timestamp": "2026-03-30T09:55:00", "open": 6177.0, "high": 6181.0, "low": 6172.0, "close": 6176.0, "volume": 9800, "oi": 17200},
            {"timestamp": "2026-03-30T10:00:00", "open": 6176.0, "high": 6180.0, "low": 6171.0, "close": 6175.0, "volume": 10100, "oi": 17280},
            {"timestamp": "2026-03-30T10:05:00", "open": 6175.0, "high": 6198.0, "low": 6173.0, "close": 6195.0, "volume": 29300, "oi": 18600},
            {"timestamp": "2026-03-30T10:10:00", "open": 6195.0, "high": 6212.0, "low": 6191.0, "close": 6208.0, "volume": 24100, "oi": 19200},
            {"timestamp": "2026-03-30T10:15:00", "open": 6208.0, "high": 6228.0, "low": 6204.0, "close": 6225.0, "volume": 27600, "oi": 19950},
            {"timestamp": "2026-03-30T10:20:00", "open": 6225.0, "high": 6236.0, "low": 6218.0, "close": 6232.0, "volume": 21400, "oi": 20300},
        ]
        # Return the path actually written (previously returned a different, non-existent filename).
        return self._save_to_local_csv(base, "5m", sample_rows)

    def fetch_intraday_candles(
        self,
        symbol: str = "CRUDEOIL",
        *,
        interval: str = "5minute",
        from_date: datetime | str | None = None,
        to_date: datetime | str | None = None,
        instrument_token: int | None = None,
        csv_path: str | Path | None = None,
        continuous: bool | None = None,
    ) -> Any:
        """Fetch intraday 5-minute OHLCV+OI candles from Kite Connect with GCS/local CSV fallback.

        For ``interval == "day"``, ``continuous`` defaults to ``True`` so MCX futures contract
        rollovers preserve continuous multi-day history (falling back to ``continuous=False``
        if Kite rejects continuous mode for the token).

        Returns a standardized DataFrame with columns:
            `["timestamp", "open", "high", "low", "close", "volume", "oi"]`
        """
        base_symbol = normalize_base_symbol(symbol)
        try:
            token = self.resolve_instrument_token(base_symbol, instrument_token)
        except NoLiveDataError:
            self.last_data_source = "NO_LIVE_DATA"
            raise

        now_ist = datetime.now(IST_TZ)
        resolved_to = to_date or now_ist
        resolved_from = from_date or (now_ist - timedelta(days=5))
        use_continuous = (str(interval).strip().lower() == "day") if continuous is None else bool(continuous)

        explicit_csv = csv_path is not None
        use_cache_fallback = explicit_csv or not live_only_mode()

        # Tier 1: Live Zerodha Kite Connect Historical API (skipped only for an explicit CSV research file)
        if not explicit_csv:
            kite_client = self.kite
            if kite_client is None:
                self.last_data_source = "NO_LIVE_DATA"
                if not use_cache_fallback:
                    raise NoLiveDataError(
                        f"No active Kite session (state={self.session.state.value}); refusing to use cached data."
                    )
            else:
                try:
                    try:
                        records = kite_retry.call(
                            kite_client.historical_data,
                            instrument_token=token,
                            from_date=resolved_from,
                            to_date=resolved_to,
                            interval=interval,
                            continuous=use_continuous,
                            oi=True,
                        )
                    except Exception as cont_exc:
                        if not use_continuous:
                            raise
                        logger.warning(
                            "Kite historical_data continuous=True failed for %s (%s: %s); retrying continuous=False.",
                            base_symbol,
                            type(cont_exc).__name__,
                            cont_exc,
                        )
                        records = kite_retry.call(
                            kite_client.historical_data,
                            instrument_token=token,
                            from_date=resolved_from,
                            to_date=resolved_to,
                            interval=interval,
                            continuous=False,
                            oi=True,
                        )
                    if records:
                        df = build_candle_dataframe(records)
                        if not live_only_mode():
                            self._save_to_local_csv(base_symbol, interval, df.to_dict(orient="records"))
                        self.last_data_source = "KITE_CONNECT_API"
                        return df
                    self.last_data_source = "NO_LIVE_DATA"
                    if not use_cache_fallback:
                        raise NoLiveDataError(f"Kite returned no candles for {base_symbol} {interval}.")
                except NoLiveDataError:
                    raise
                except Exception as exc:
                    self.session.record_error(exc)
                    logger.warning(
                        "Kite Connect historical_data call failed for %s (%s: %s).",
                        base_symbol,
                        type(exc).__name__,
                        exc,
                    )
                    self.last_data_source = "NO_LIVE_DATA"
                    if not use_cache_fallback:
                        raise NoLiveDataError(
                            f"Kite historical_data failed for {base_symbol}: {type(exc).__name__}"
                        ) from exc

        # Cache tiers: only for explicit research CSVs or APP_ENV=test. Never in live mode.
        if not explicit_csv:
            gcs_rows = self._load_from_gcs_csv(base_symbol, interval)
            if gcs_rows:
                self.last_data_source = f"GCS_CSV_CACHE:gs://{self.gcs_bucket_name}"
                return build_candle_dataframe(gcs_rows)

        local_rows, resolved_file = self._load_from_local_csv(
            base_symbol,
            interval,
            explicit_path=csv_path,
        )
        self.last_data_source = f"LOCAL_CSV_CACHE:{resolved_file.name}"
        return build_candle_dataframe(local_rows)

    def fetch_live_tick(
        self,
        symbol: str = "CRUDEOIL",
        *,
        instrument_token: int | None = None,
    ) -> LiveTickQuote:
        """Fetch a live tick quote from Kite Connect (`quote`), falling back to latest cached candle."""
        base_symbol = normalize_base_symbol(symbol)
        contract = self.resolve_active_mcx_contract(base_symbol)
        token = int(instrument_token) if instrument_token is not None else int(contract["instrument_token"])
        instrument_key = f"MCX:{contract['tradingsymbol']}"

        kite_client = self.kite
        if kite_client is None and live_only_mode():
            raise NoLiveDataError(
                f"No active Kite session (state={self.session.state.value}); cannot fetch a live tick."
            )
        if kite_client is not None:
            try:
                quote_map = kite_retry.call(kite_client.quote, [instrument_key])
                q = quote_map.get(instrument_key) or next(iter(quote_map.values()), None)
                if q:
                    ohlc = q.get("ohlc") or {}
                    ts = q.get("timestamp") or q.get("last_trade_time") or ""
                    if isinstance(ts, datetime):
                        ts = ts.isoformat()
                    return LiveTickQuote(
                        symbol=base_symbol,
                        instrument_token=int(q.get("instrument_token", token)),
                        ltp=float(q.get("last_price", 0.0)),
                        open=float(ohlc.get("open", q.get("last_price", 0.0))),
                        high=float(ohlc.get("high", q.get("last_price", 0.0))),
                        low=float(ohlc.get("low", q.get("last_price", 0.0))),
                        close=float(ohlc.get("close", q.get("last_price", 0.0))),
                        volume=float(q.get("volume", 0.0)),
                        oi=float(q.get("oi", 0.0)),
                        timestamp=str(ts),
                        source="KITE_CONNECT_QUOTE",
                    )
                if live_only_mode():
                    raise NoLiveDataError(f"Kite returned an empty quote for {instrument_key}.")
            except NoLiveDataError:
                raise
            except Exception as exc:
                self.session.record_error(exc)
                logger.warning(
                    "Kite Connect quote call failed for %s (%s: %s).",
                    base_symbol,
                    type(exc).__name__,
                    exc,
                )
                if live_only_mode():
                    raise NoLiveDataError(f"Kite quote failed for {base_symbol}: {type(exc).__name__}") from exc

        df = self.fetch_intraday_candles(base_symbol)
        last_row = df.to_dict(orient="records")[-1]
        return LiveTickQuote(
            symbol=base_symbol,
            instrument_token=token,
            ltp=float(last_row["close"]),
            open=float(last_row["open"]),
            high=float(last_row["high"]),
            low=float(last_row["low"]),
            close=float(last_row["close"]),
            volume=float(last_row["volume"]),
            oi=float(last_row.get("oi", 0.0)),
            timestamp=str(last_row["timestamp"]),
            source=self.last_data_source,
        )
