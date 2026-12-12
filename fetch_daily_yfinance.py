import os
import time
from typing import Any

import numpy as np
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv
from supabase import Client, create_client

load_dotenv()


def get_supabase_client() -> Client:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        raise ValueError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY in environment.")
    return create_client(url, key)


def fetch_and_normalize(ticker: str, period: str = "1d", interval: str = "1d") -> list[dict[str, Any]]:
    """Download the latest 1d bar for one ticker and normalize rows for Supabase."""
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

    # Keep only the most recent day's bar even if yfinance returns multiple rows
    df = df.tail(1).copy()
    df.columns = [str(col).strip().lower().replace(" ", "_") for col in df.columns]

    # Convert index to timezone-aware UTC timestamps
    idx = pd.to_datetime(df.index, utc=True)
    df["timestamp"] = idx.strftime("%Y-%m-%dT%H:%M:%SZ")
    df["ticker"] = ticker.upper()

    for col, default_val in [("dividends", 0.0), ("stock_splits", 0.0)]:
        if col not in df.columns:
            df[col] = default_val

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
    """Upsert rows into smyfinance in chunks and return total rows processed."""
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
    tickers = ["AAPL", "MSFT", "NVDA"]
    period = "1d"
    interval = "1d"

    supabase = get_supabase_client()

    for ticker in tickers:
        try:
            rows = fetch_and_normalize(ticker=ticker, period=period, interval=interval)
            count = upsert_rows(supabase=supabase, rows=rows, batch_size=500)
            print(f"{ticker}: upserted {count} rows ({period}, {interval})")
        except Exception as exc:
            print(f"{ticker}: error - {exc}")
        time.sleep(0.5)


if __name__ == "__main__":
    main()
