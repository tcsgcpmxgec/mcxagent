"""PROXY history for research: Dukascopy WTI (LIGHT.CMD/USD, 1-minute bid) x FRED USD/INR (DEXINUS, daily).

THIS IS NOT MCX DATA. Every file and every result built from it is labelled PROXY. It exists only because Kite has no
history for expired contracts; it is never used by the live engine.

Steps
  1. read the 1-minute Dukascopy CSVs (UTC epoch ms, USD bid prices)
  2. convert timestamps to IST and keep only MCX crude trading-hour bars: Mon-Fri 09:00 IST to 23:30 IST, or to
     23:55 IST while US daylight saving time is on (MCX follows NYMEX). MCX exchange holidays are NOT removed (no
     holiday list in the sources); the report counts how many weekdays this may affect.
  3. rupee proxy price = USD price x USD/INR, where the rate is FRED's latest observation dated BEFORE the bar's IST
     date (FRED is the New York noon rate, published a day later; using an earlier day avoids look-ahead). Days past the
     last FRED observation carry the last rate forward and are flagged (fx_stale_days).
  4. 1-, 5- and 15-minute files (5/15 anchored at 09:00 IST), parquet, local and optionally gs://<bucket>/proxy/
  5. data-quality report (JSON + Markdown): coverage, gaps, duplicates, flat bars, jumps, FX staleness, and how far the
     proxy is from REAL stored MCX bars where both exist (level ratio, return correlation)

Run:
  python3 -m research.proxy_data --m1-dir <dir with lightcmdusd-m1-*.csv> --fx DEXINUS.csv --out <dir> \
      [--mcx CRUDEOILM26NOVFUT.parquet ...] [--bucket mcx01-514711-mcx-history --project mcx01-514711]
"""

from __future__ import annotations

import argparse
from datetime import datetime, time
import glob
import json
import os
from typing import Any, Final
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

IST: Final[str] = "Asia/Kolkata"
NY: Final[ZoneInfo] = ZoneInfo("America/New_York")
SOURCE: Final[str] = "PROXY: Dukascopy LIGHT.CMD/USD 1m bid x FRED DEXINUS (not MCX)"
OPEN: Final[time] = time(9, 0)


def mcx_close(d: Any) -> time:
    """MCX crude closes 23:55 IST while New York is on daylight time, else 23:30 IST."""
    noon_ny = datetime(d.year, d.month, d.day, 12, tzinfo=NY)
    return time(23, 55) if noon_ny.dst() else time(23, 30)


def load_m1(m1_dir: str) -> pd.DataFrame:
    files = sorted(glob.glob(os.path.join(m1_dir, "lightcmdusd-m1-*.csv")))
    if not files:
        raise SystemExit(f"no lightcmdusd-m1-*.csv in {m1_dir}")
    df = pd.concat([pd.read_csv(f) for f in files], ignore_index=True)
    if "volume" not in df.columns:  # Dukascopy 1-minute CSVs from dukascopy-node carry no volume column
        df["volume"] = 0.0
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True).dt.tz_convert(IST)
    return df.sort_values("timestamp").reset_index(drop=True)


def trading_hours(df: pd.DataFrame) -> pd.DataFrame:
    d = df["timestamp"].dt.date
    t = df["timestamp"].dt.time
    closes = {x: mcx_close(x) for x in pd.unique(d)}
    weekday = df["timestamp"].dt.weekday < 5
    in_hours = (t >= OPEN) & np.array([tt < closes[dd] for tt, dd in zip(t, d)])
    return df[weekday & in_hours].reset_index(drop=True)


def load_fx(path: str) -> pd.DataFrame:
    fx = pd.read_csv(path)
    fx.columns = ["date", "usdinr"]
    fx["usdinr"] = pd.to_numeric(fx["usdinr"], errors="coerce")  # FRED marks holidays with "."
    fx = fx.dropna()
    fx["date"] = pd.to_datetime(fx["date"]).dt.date
    return fx.sort_values("date").reset_index(drop=True)


def add_rupees(df: pd.DataFrame, fx: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    days = sorted(pd.unique(df["timestamp"].dt.date))
    fx_dates, fx_vals = list(fx["date"]), list(fx["usdinr"])
    rate, rate_date, stale = {}, {}, []
    j = -1
    for d in days:
        while j + 1 < len(fx_dates) and fx_dates[j + 1] < d:  # strictly before the bar's IST date: no look-ahead
            j += 1
        if j < 0:
            continue
        rate[d], rate_date[d] = fx_vals[j], fx_dates[j]
        if (d - fx_dates[j]).days > 5:
            stale.append(str(d))
    out = df.copy()
    dd = out["timestamp"].dt.date
    out["usdinr"] = dd.map(rate)
    out["usdinr_date"] = dd.map(lambda x: str(rate_date.get(x)))
    out = out.dropna(subset=["usdinr"])
    for c in ("open", "high", "low", "close"):
        out[f"{c}_usd"] = out[c]
        out[c] = (out[c] * out["usdinr"]).round(2)
    out["source"] = SOURCE
    out["is_proxy"] = True
    return out.reset_index(drop=True), stale


def resample(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    if minutes == 1:
        return df
    g = df.set_index("timestamp")
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum",
           "open_usd": "first", "high_usd": "max", "low_usd": "min", "close_usd": "last", "usdinr": "last",
           "usdinr_date": "last"}
    out = g.resample(f"{minutes}min", origin="start_day", offset="9h").agg(agg).dropna(subset=["open"])
    out = out.reset_index()
    out["source"] = SOURCE
    out["is_proxy"] = True
    return out


def quality(raw: pd.DataFrame, kept: pd.DataFrame, m1: pd.DataFrame, stale: list[str],
            mcx_paths: list[str]) -> dict[str, Any]:
    rep: dict[str, Any] = {"label": "PROXY DATA (not MCX)", "source": SOURCE,
                           "generated_at": datetime.now(ZoneInfo(IST)).isoformat()}
    rep["raw_rows"], rep["mcx_hours_rows"], rep["final_rows"] = len(raw), len(kept), len(m1)
    rep["first_bar"], rep["last_bar"] = str(m1["timestamp"].iloc[0]), str(m1["timestamp"].iloc[-1])
    days = m1.groupby(m1["timestamp"].dt.date)
    per_day = days.size()
    expected = pd.Series({d: (datetime.combine(d, mcx_close(d)) - datetime.combine(d, OPEN)).seconds // 60
                          for d in per_day.index})
    cov = (per_day / expected).clip(upper=1.0)
    rep["sessions"] = int(len(per_day))
    rep["coverage_per_session"] = {"median": round(float(cov.median()), 3), "p10": round(float(cov.quantile(0.1)), 3),
                                   "sessions_below_80pct": int((cov < 0.8).sum())}
    rep["thin_sessions_examples"] = [str(d) for d in cov[cov < 0.5].index[:15]]
    all_weekdays = pd.bdate_range(m1["timestamp"].iloc[0].date(), m1["timestamp"].iloc[-1].date()).date
    rep["weekdays_without_data"] = int(len(set(all_weekdays) - set(per_day.index)))
    rep["note_holidays"] = ("MCX holidays are not removed: on an Indian holiday the proxy still has bars (NYMEX trades); "
                            "on a US holiday it may be thin. Treat such days as proxy artefacts.")
    rep["duplicate_timestamps"] = int(m1["timestamp"].duplicated().sum())
    rep["non_increasing_timestamps"] = int((m1["timestamp"].diff().dt.total_seconds() <= 0).sum())
    rep["bad_ohlc"] = int(((m1["high"] < m1[["open", "close"]].max(axis=1)) | (m1["low"] > m1[["open", "close"]].min(axis=1))).sum())
    rep["flat_bars_pct"] = round(100 * float((m1["high"] == m1["low"]).mean()), 2)
    gaps = m1["timestamp"].diff().dt.total_seconds().div(60)
    same_day = m1["timestamp"].dt.date == m1["timestamp"].shift().dt.date
    g = gaps[same_day]
    rep["intraday_gaps"] = {"over_5min": int((g > 5).sum()), "over_30min": int((g > 30).sum()), "max_min": float(g.max())}
    ret = m1["close"].pct_change()[same_day]
    rep["largest_1m_moves_pct"] = [{"time": str(m1["timestamp"][i]), "pct": round(100 * float(ret[i]), 2)}
                                   for i in ret.abs().nlargest(5).index]
    rep["by_year"] = {str(y): {"sessions": int(x["timestamp"].dt.date.nunique()), "rows": int(len(x)),
                               "close_inr_min": round(float(x["close"].min())), "close_inr_max": round(float(x["close"].max())),
                               "usdinr_mean": round(float(x["usdinr"].mean()), 2)}
                      for y, x in m1.groupby(m1["timestamp"].dt.year)}
    rep["fx"] = {"source": "FRED DEXINUS (USD/INR, New York noon buying rate)",
                 "rule": "rate of the latest FRED date strictly before the bar's IST date (no look-ahead)",
                 "sessions_with_rate_older_than_5_days": len(stale), "stale_examples": stale[:10]}
    comps = []
    for path in mcx_paths:
        real = pd.read_parquet(path)[["timestamp", "close", "volume"]]
        real["timestamp"] = pd.to_datetime(real["timestamp"]).dt.tz_convert(IST)
        real = real[real["volume"] > 0]
        p5 = resample(m1, 5)[["timestamp", "close"]]
        j = real.merge(p5, on="timestamp", suffixes=("_mcx", "_proxy"))
        if len(j) < 100:
            continue
        ratio = j["close_mcx"] / j["close_proxy"]
        jd = j.groupby(j["timestamp"].dt.date)
        r_mcx, r_px = j["close_mcx"].pct_change(), j["close_proxy"].pct_change()
        same = j["timestamp"].dt.date == j["timestamp"].shift().dt.date
        comps.append({"mcx_file": os.path.basename(path), "overlap_5m_bars": int(len(j)),
                      "overlap_sessions": int(jd.ngroups),
                      "mcx_over_proxy_ratio": {"median": round(float(ratio.median()), 4),
                                               "p5": round(float(ratio.quantile(0.05)), 4),
                                               "p95": round(float(ratio.quantile(0.95)), 4)},
                      "level_diff_inr_median": round(float((j["close_mcx"] - j["close_proxy"]).median()), 1),
                      "corr_5m_returns": round(float(r_mcx[same].corr(r_px[same])), 3),
                      "corr_daily_returns": round(float(jd["close_mcx"].last().pct_change().corr(jd["close_proxy"].last().pct_change())), 3)})
    rep["vs_real_mcx"] = comps or "no overlap with the stored MCX files given"
    return rep


def to_markdown(rep: dict[str, Any]) -> str:
    lines = [f"# Data-quality report: {rep['label']}", "", f"Source: {rep['source']}", "",
             f"Bars {rep['first_bar']} .. {rep['last_bar']}; sessions {rep['sessions']}; rows {rep['final_rows']:,} "
             f"(raw {rep['raw_rows']:,}, in MCX hours {rep['mcx_hours_rows']:,})", "",
             "## Checks", ""]
    for k in ("coverage_per_session", "weekdays_without_data", "duplicate_timestamps", "non_increasing_timestamps",
              "bad_ohlc", "flat_bars_pct", "intraday_gaps", "largest_1m_moves_pct", "fx"):
        lines.append(f"- **{k}**: {json.dumps(rep[k], default=str)}")
    lines += ["", f"- {rep['note_holidays']}", "", "## By year", ""]
    for y, v in rep["by_year"].items():
        lines.append(f"- {y}: {json.dumps(v)}")
    lines += ["", "## Proxy vs real MCX (where both exist)", "", json.dumps(rep["vs_real_mcx"], indent=1, default=str)]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs downloaded data
    ap = argparse.ArgumentParser()
    ap.add_argument("--m1-dir", required=True)
    ap.add_argument("--fx", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--mcx", nargs="*", default=[])
    ap.add_argument("--bucket")
    ap.add_argument("--project")
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    raw = load_m1(a.m1_dir)
    kept = trading_hours(raw)
    m1, stale = add_rupees(kept, load_fx(a.fx))
    files = {}
    for minutes in (1, 5, 15):
        df = resample(m1, minutes)
        name = f"PROXY_WTI_INR_{minutes}minute.parquet"
        df.to_parquet(os.path.join(a.out, name), index=False)
        files[minutes] = name
        print(f"{name}: {len(df):,} rows")
    rep = quality(raw, kept, m1, stale, a.mcx)
    with open(os.path.join(a.out, "PROXY_quality_report.json"), "w") as fh:
        json.dump(rep, fh, indent=1, default=str)
    with open(os.path.join(a.out, "PROXY_quality_report.md"), "w") as fh:
        fh.write(to_markdown(rep))
    print(to_markdown(rep))
    if a.bucket:
        from google.cloud import storage

        b = storage.Client(project=a.project).bucket(a.bucket)
        for name in list(files.values()) + ["PROXY_quality_report.json", "PROXY_quality_report.md"]:
            b.blob(f"proxy/WTI_INR/{name}").upload_from_filename(os.path.join(a.out, name))
        print(f"Uploaded to gs://{a.bucket}/proxy/WTI_INR/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
