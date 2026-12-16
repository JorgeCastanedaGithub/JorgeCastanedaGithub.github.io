import os
import time
from typing import Any

import numpy as np
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv
from supabase import Client, create_client

load_dotenv()

def get_tickers(supabase: Client, fallback_tickers: list[str]) -> list[str]:

    try:
        resp = supabase.rpc("get_distinct_tickers").execute()
        raw = resp.data
        if isinstance(raw, dict):
            raw = raw.get("get_distinct_tickers") or []
        elif isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict):
            raw = next(iter(raw[0].values()), [])
        tickers = [str(t).strip().upper() for t in (raw or []) if t and str(t).strip()]
        print(f"Found {len(tickers)}")
        return tickers if tickers else fallback_tickers
    except Exception as exc:
        print(f"Warning: get_distinct_tickers RPC failed ({exc}), using fallback list.")
        return fallback_tickers

def get_supabase_client() -> Client:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY in environment.")
    return create_client(url, key)


def fetch_and_normalize(ticker: str, period: str = "5y", interval: str = "1d") -> list[dict[str, Any]]:
    """Download historical data for one ticker and normalize rows for public.stock_prices."""
    # multi_level_index=False keeps single-level columns; auto_adjust=False keeps raw OHLC
    # alongside Dividends and Stock Splits when actions=True.
    df = yf.download(
        tickers=ticker,
        period=period,
        interval=interval,
        actions=True,
        auto_adjust=False,
        multi_level_index=False,
        progress=False,
    )

    if df is None or df.empty:
        return []

    # Normalize column names: "Stock Splits" -> "stock_splits", "Adj Close" -> "adj_close"
    df = df.copy()
    df.columns = [str(col).strip().lower().replace(" ", "_") for col in df.columns]

    # Convert index to timezone-aware UTC timestamps
    idx = pd.to_datetime(df.index, utc=True)
    df["timestamp"] = idx.strftime("%Y-%m-%dT%H:%M:%SZ")
    df["ticker"] = ticker.upper()
    #df["interval"] = interval

    # Ensure expected columns exist even if a ticker has no dividends/splits in the window
    for col, default_val in [("dividends", 0.0), ("stock_splits", 0.0)]:
        if col not in df.columns:
            df[col] = default_val

    # Fill zero-default columns and convert NaN/inf to None for JSON serialization
    df["dividends"] = df["dividends"].fillna(0.0)
    df["stock_splits"] = df["stock_splits"].fillna(0.0)

    keep_cols = [
        "ticker",
        "timestamp",
        "open",
        "high",
        "low",
        "close",
        "volume",
    ]
    available_cols = [c for c in keep_cols if c in df.columns]
    clean_df = df[available_cols].replace([np.inf, -np.inf], np.nan)

    rows: list[dict[str, Any]] = []
    for record in clean_df.to_dict(orient="records"):
        cleaned: dict[str, Any] = {}
        for k, v in record.items():
            if pd.isna(v):
                cleaned[k] = None
            elif k == "volume" and v is not None:
                cleaned[k] = int(v)
            else:
                cleaned[k] = v
        rows.append(cleaned)

    return rows


def upsert_rows(supabase: Client, rows: list[dict[str, Any]], batch_size: int = 500) -> int:
    """Upsert rows into public.stock_prices in chunks and return total rows processed."""
    if not rows:
        return 0

    total = 0
    for i in range(0, len(rows), batch_size):
        batch = rows[i : i + batch_size]
        (
            supabase.table("smyfinance")
            .upsert(batch, on_conflict="ticker,timestamp")
            .execute()
        )
        total += len(batch)
    return total


def main() -> None:
    fallback_tickers = ["ANT", "COST", "MSFT","MA","V"]
    supabase = get_supabase_client()
    tickers = get_tickers(supabase, fallback_tickers)
    period = "5y"
    interval = "1d"

    supabase = get_supabase_client()

    for ticker in tickers:
        try:
            rows = fetch_and_normalize(ticker=ticker, period=period)
            count = upsert_rows(supabase=supabase, rows=rows, batch_size=500)
            print(f"{ticker}: upserted {count} rows ({period}, {interval})")
        except Exception as exc:
            print(f"{ticker}: error - {exc}")
        time.sleep(0.5)  # Gentle pause between tickers


if __name__ == "__main__":
    main()
