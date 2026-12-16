from datetime import datetime, timezone, timedelta
import os
import time
from typing import Any

import numpy as np
import pandas as pd
from dotenv import load_dotenv
from supabase import Client, create_client

load_dotenv()

STOCK_TABLE = "smyfinance"
INDICATORS_TABLE = "smyfinance_indicators"
EMA_PERIODS = (9, 12, 20, 50, 100, 200)


def get_supabase_client() -> Client:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY / SUPABASE_KEY.")
    return create_client(url, key)

def get_tickers(supabase: Client, fallback_tickers: list[str]) -> list[str]:
    """Fetch all distinct tickers from smyfinance via Postgres RPC."""
    try:
        resp = supabase.rpc("get_distinct_tickers").execute()
        raw = resp.data
        if isinstance(raw, dict):
            raw = raw.get("get_distinct_tickers") or []
        elif isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict):
            raw = next(iter(raw[0].values()), [])
        tickers = [str(t).strip().upper() for t in (raw or []) if t and str(t).strip()]
        
        print(f"Found {len(tickers)} distinct tickers in {STOCK_TABLE}: {tickers}")
        return tickers if tickers else fallback_tickers
    except Exception as exc:
        print(f"Warning: get_distinct_tickers RPC failed ({exc}), using fallback list.")
        return fallback_tickers

def fetch_raw_prices(supabase: Client, ticker: str, limit: int = 400) -> pd.DataFrame:
    """Read recent raw OHLCV bars for one ticker from smyfinance in chronological order."""
    resp = (
        supabase.table(STOCK_TABLE)
        .select("ticker,timestamp,open,high,low,close,volume")
        .eq("ticker", ticker.upper())
        .order("timestamp", desc=True)
        .limit(limit)
        .execute()
    )
    rows = resp.data or []
    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df = df.sort_values("timestamp").drop_duplicates(subset=["timestamp"], keep="last")
    return df.reset_index(drop=True)


def compute_latest_indicator_row(
    df: pd.DataFrame,
    ticker: str,
    adx_period: int = 14,
    ema_periods: tuple[int, ...] = EMA_PERIODS,
) -> dict[str, Any] | None:
    """Compute indicators over historical bars and return only the latest snapshot row."""
    if df.empty:
        return None

    high = pd.to_numeric(df["high"], errors="coerce")
    low = pd.to_numeric(df["low"], errors="coerce")
    close = pd.to_numeric(df["close"], errors="coerce")
    volume = pd.to_numeric(df.get("volume"), errors="coerce")

    prev_high = high.shift(1)
    prev_low = low.shift(1)
    prev_close = close.shift(1)

    up_move = high - prev_high
    down_move = prev_low - low

    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    alpha = 1.0 / adx_period
    atr = tr.ewm(alpha=alpha, adjust=False).mean()
    smooth_plus_dm = pd.Series(plus_dm, index=df.index).ewm(alpha=alpha, adjust=False).mean()
    smooth_minus_dm = pd.Series(minus_dm, index=df.index).ewm(alpha=alpha, adjust=False).mean()

    atr_safe = atr.replace(0, np.nan)
    d_plus = 100.0 * (smooth_plus_dm / atr_safe)
    d_minus = 100.0 * (smooth_minus_dm / atr_safe)

    di_sum = (d_plus + d_minus).replace(0, np.nan)
    dx = 100.0 * ((d_plus - d_minus).abs() / di_sum)
    adx = dx.ewm(alpha=alpha, adjust=False).mean()

    typical_price = (high + low + close) / 3.0
    if volume is not None and not volume.isna().all():
        cum_vol = volume.fillna(0).cumsum().replace(0, np.nan)
        cum_pv = (typical_price * volume.fillna(0)).cumsum()
        vwap = cum_pv / cum_vol
    else:
        vwap = pd.Series(np.nan, index=df.index)

    latest_idx = df.index[-1]
    record: dict[str, Any] = {
        "ticker": ticker.upper(),
        "updated_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        "d_plus": d_plus.loc[latest_idx],
        "d_minus": d_minus.loc[latest_idx],
        "adx": adx.loc[latest_idx],
        "vwap": vwap.loc[latest_idx],
    }

    for span in ema_periods:
        ema_series = close.ewm(span=span, adjust=False).mean()
        record[f"ema_{span}"] = ema_series.loc[latest_idx]

    cleaned: dict[str, Any] = {}
    for k, v in record.items():
        if v is None or (isinstance(v, float) and (np.isnan(v) or np.isinf(v))):
            cleaned[k] = None
        elif isinstance(v, (np.floating, float)):
            cleaned[k] = float(v)
        else:
            cleaned[k] = v
    return cleaned


def upsert_latest_indicators(supabase: Client, rows: list[dict[str, Any]], batch_size: int = 500) -> int:
    if not rows:
        return 0
    total = 0
    for i in range(0, len(rows), batch_size):
        batch = rows[i : i + batch_size]
        supabase.table(INDICATORS_TABLE).upsert(batch, on_conflict="ticker").execute()
        total += len(batch)
    return total

def main() -> None:
    fallback_tickers = ["ANT", "COST", "MSFT","MA","V"]
    supabase = get_supabase_client()
    tickers = get_tickers(supabase, fallback_tickers)
    print(f"Processing {len(tickers)} tickers...")

    latest_rows: list[dict[str, Any]] = []
    errors = 0

    for idx, ticker in enumerate(tickers, start=1):
        try:
            raw_df = fetch_raw_prices(supabase, ticker=ticker, limit=400)
            row = compute_latest_indicator_row(raw_df, ticker=ticker)
            if row:
                latest_rows.append(row)
            else:
                print(f"[{idx}/{len(tickers)}] {ticker}: no rows in {STOCK_TABLE}")
        except Exception as exc:
            errors += 1
            print(f"[{idx}/{len(tickers)}] {ticker}: error - {exc}")

        if idx % 50 == 0 or idx == len(tickers):
            print(f"Progress: {idx}/{len(tickers)} tickers processed ({len(latest_rows)} ready, {errors} errors)")

        time.sleep(0.03)

    saved = upsert_latest_indicators(supabase, latest_rows, batch_size=500)
    print(f"Done. Upserted {saved}/{len(tickers)} latest indicator rows into {INDICATORS_TABLE} ({errors} errors).")

if __name__ == "__main__":
    main()
