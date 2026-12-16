from datetime import datetime
import os
import time
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv
from supabase import Client, create_client

load_dotenv()

CURRENCY_TABLE = "currency_rates"


def get_supabase_client() -> Client:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY in environment.")
    return create_client(url, key)


def fetch_currency_rows(
    pair: str,
    period: str = "1d",
    interval: str = "1d",
    require_today_cdmx: bool = True,
) -> list[dict[str, Any]]:
    """Download 1d FX bar for a currency pair (e.g. USDMXN=X) and normalize for currency_rates."""
    if not pair.upper().endswith("=X"):
        raise ValueError(f"Expected a yfinance currency pair ending with '=X', got: {pair}")

    df = yf.download(
        tickers=pair,
        period=period,
        interval=interval,
        actions=False,
        auto_adjust=False,
        multi_level_index=False,
        progress=False,
    )

    if df is None or df.empty:
        return []

    df = df.tail(1).copy()
    df.columns = [str(col).strip().lower().replace(" ", "_") for col in df.columns]

    idx_utc = pd.to_datetime(df.index, utc=True) - pd.Timedelta(days=1)

    df["timestamp"] = idx_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    df["pair"] = pair.upper()

    keep_cols = [
        "pair",
        "timestamp",
        "open",
        "high",
        "low",
        "close"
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


def upsert_currency_rows(
    supabase: Client,
    rows: list[dict[str, Any]],
    batch_size: int = 500,
) -> int:
    """Upsert currency rows into currency_rates in chunks and return total rows processed."""
    if not rows:
        return 0

    total = 0
    for i in range(0, len(rows), batch_size):
        batch = rows[i : i + batch_size]
        (
            supabase.table(CURRENCY_TABLE)
            .upsert(batch, on_conflict="pair,timestamp")
            .execute()
        )
        total += len(batch)
    return total


def main() -> None:
    currency_pairs = [
        "USDMXN=X",
        "EURMXN=X",
        "EURUSD=X",
    ]
    period = "1d"
    interval = "1d"

    supabase = get_supabase_client()

    for pair in currency_pairs:
        try:
            rows = fetch_currency_rows(
                pair=pair,
                period=period,
                interval=interval,
                require_today_cdmx=True,
            )
            count = upsert_currency_rows(supabase=supabase, rows=rows, batch_size=500)
            print(f"{pair}: upserted {count} rows into {CURRENCY_TABLE} ({period}, {interval})")
        except Exception as exc:
            print(f"{pair}: error - {exc}")
        time.sleep(0.5)


if __name__ == "__main__":
    main()
