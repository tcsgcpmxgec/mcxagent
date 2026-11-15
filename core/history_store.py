"""Parquet storage for historical candles: local directory (tests/dev) or a GCS bucket (production)."""

from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger("mcxagent.history_store")

HISTORY_PREFIX = "history"


def history_key(symbol: str, mode: str, name: str) -> str:
    """e.g. history/CRUDEOIL/contract/CRUDEOIL26DECFUT.parquet or history/CRUDEOIL/continuous/5minute.parquet"""
    return f"{HISTORY_PREFIX}/{symbol}/{mode}/{name}.parquet"


class HistoryStore:
    def __init__(
        self,
        *,
        bucket: str | None = None,
        project_id: str | None = None,
        local_dir: str | Path | None = None,
        client: Any | None = None,
    ) -> None:
        if not bucket and not local_dir:
            raise ValueError("HistoryStore needs a GCS bucket or a local_dir.")
        self.bucket_name = bucket
        self.project_id = project_id
        self.local_dir = Path(local_dir) if local_dir else None
        self._client = client

    @property
    def location(self) -> str:
        return f"gs://{self.bucket_name}" if self.bucket_name else str(self.local_dir)

    def _bucket(self) -> Any:
        if self._client is None:
            from google.cloud import storage

            self._client = storage.Client(project=self.project_id)
        return self._client.bucket(self.bucket_name)

    def read(self, key: str) -> pd.DataFrame | None:
        if self.bucket_name:
            blob = self._bucket().blob(key)
            if not blob.exists():
                return None
            return pd.read_parquet(io.BytesIO(blob.download_as_bytes()))
        path = self.local_dir / key  # type: ignore[operator]
        return pd.read_parquet(path) if path.exists() else None

    def write(self, key: str, df: pd.DataFrame) -> None:
        if self.bucket_name:
            buf = io.BytesIO()
            df.to_parquet(buf, index=False)
            buf.seek(0)
            self._bucket().blob(key).upload_from_file(buf, content_type="application/octet-stream")
            return
        path = self.local_dir / key  # type: ignore[operator]
        path.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(path, index=False)

    def list_keys(self, prefix: str = HISTORY_PREFIX) -> list[str]:
        if self.bucket_name:
            return sorted(b.name for b in self._client_or_new().list_blobs(self.bucket_name, prefix=prefix))
        base = self.local_dir / prefix  # type: ignore[operator]
        if not base.exists():
            return []
        return sorted(str(p.relative_to(self.local_dir)) for p in base.rglob("*.parquet"))  # type: ignore[arg-type]

    def _client_or_new(self) -> Any:
        self._bucket()
        return self._client
