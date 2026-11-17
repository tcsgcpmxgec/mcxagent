"""Download REAL MCX 1-minute candles from Kite for research (the scalping guide uses 1-3 minute charts).

Reads the broker API key and today's access token from Secret Manager (broker-api-key, BROKER_ACCESS_TOKEN) in
memory only; nothing secret is printed or written. Kite serves minute candles in windows of at most 60 days, so the
range is fetched in 30-day pieces. Output: <out>/<TRADINGSYMBOL>_1minute.parquet (timestamp IST, open, high, low,
close, volume), the same columns as the stored 5-minute history.

Run: python3 -m research.fetch_kite_minute --name CRUDEOIL --start 2026-09-20 --out ~/hist_1m
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import os
import subprocess
import time

import pandas as pd

PROJECT = "mcx01-514711"
IST = timezone(timedelta(hours=5, minutes=30))


def _secret(name: str) -> str:
    return subprocess.run(["gcloud", "secrets", "versions", "access", "latest", f"--secret={name}", f"--project={PROJECT}"],
                          check=True, capture_output=True, text=True).stdout.strip()


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs a live Kite session
    from kiteconnect import KiteConnect

    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="CRUDEOIL")
    ap.add_argument("--start", default="2026-09-20")
    ap.add_argument("--contracts", type=int, default=2, help="nearest N futures")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    k = KiteConnect(api_key=_secret("broker-api-key"))
    k.set_access_token(_secret("BROKER_ACCESS_TOKEN"))
    today = datetime.now(IST).date()
    ins = sorted([i for i in k.instruments("MCX") if i["name"] == a.name and i["instrument_type"] == "FUT"
                  and i["expiry"] >= today], key=lambda i: i["expiry"])[:a.contracts]
    os.makedirs(os.path.expanduser(a.out), exist_ok=True)
    for i in ins:
        rows: list[dict] = []
        s = datetime.fromisoformat(a.start)
        end = datetime.now(IST).replace(tzinfo=None)     # Kite reads naive times as IST; this machine runs in UTC
        while s < end:
            e = min(s + timedelta(days=30), end)
            rows += k.historical_data(i["instrument_token"], s, e, "minute")
            s = e + timedelta(minutes=1)
            time.sleep(0.4)
        df = pd.DataFrame(rows).rename(columns={"date": "timestamp"}).drop_duplicates("timestamp").sort_values("timestamp")
        path = os.path.join(os.path.expanduser(a.out), f"{i['tradingsymbol']}_1minute.parquet")
        df[["timestamp", "open", "high", "low", "close", "volume"]].to_parquet(path, index=False)
        print(f"{i['tradingsymbol']} (expiry {i['expiry']}): {len(df)} 1-minute bars, {df.timestamp.min()} .. "
              f"{df.timestamp.max()} -> {path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
