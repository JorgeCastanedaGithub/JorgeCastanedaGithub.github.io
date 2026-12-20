import os
import json
import time
import numpy as np
import pandas as pd
import yfinance as yf
import smtplib
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from dotenv import load_dotenv
from supabase import Client, create_client
from datetime import datetime, timezone, timedelta

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
EMAIL_TO = os.getenv("EMAIL_TO")

STOCK_TABLE = "smyfinance"
INDICATORS_TABLE = "smyfinance_indicators"
EMA_PERIODS = (9, 12, 20, 50, 100, 200)

INDICATOR_COLUMNS = [
    "ticker",
    "timestamp",
    "close",
    "high",
    "low",
    "ema_9",
    "ema_12",
    "ema_20",
    "ema_50",
    "ema_100",
    "ema_200",
    "vwap",
    "adx",
    "d_plus",
    "d_minus",
    "macd",
    "macd_signal",
    "macd_hist",
]

def get_supabase_client() -> Client:
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise ValueError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY")
    return create_client(SUPABASE_URL, SUPABASE_KEY)

def get_tickers(supabase: Client, fallback_tickers: list[str]) -> list[str]:
    """Fetch all distinct tickers from smyfinance via Postgres RPC."""
    try:
        res = supabase.rpc("get_volume_spikes").execute()
        tickers = [row["ticker"] for row in (res.data or []) if row.get("ticker") is not None]
        print(f"Found {len(tickers)} distinct tickers in {STOCK_TABLE}")
        return tickers if tickers else fallback_tickers
    except Exception as exc:
        print(f"Warning: get_distinct_tickers RPC failed ({exc}), using fallback list.")
        return fallback_tickers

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

    ema_12 = close.ewm(span=12, adjust=False).mean()
    ema_26 = close.ewm(span=26, adjust=False).mean()
    macd = ema_12 - ema_26
    macd_signal = macd.ewm(span=9, adjust=False).mean()
    macd_hist = macd - macd_signal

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
        "updated_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        "d_plus": d_plus.loc[latest_idx],
        "d_minus": d_minus.loc[latest_idx],
        "adx": adx.loc[latest_idx],
        "vwap": vwap.loc[latest_idx],
        "macd": macd.loc[latest_idx],
        "macd_signal": macd_signal.loc[latest_idx],
        "macd_hist": macd_hist.loc[latest_idx],
        "close": close.loc[latest_idx],
        "high": high.loc[latest_idx],
        "low": low.loc[latest_idx],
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

def load_flat_indicators(
    table_name: str = "smyfinance_indicators_view",
    columns: list[str] | None = None,
    batch_size: int = 1000,
) -> pd.DataFrame:
    url = os.environ["SUPABASE_URL"]
    key = os.environ["SUPABASE_KEY"]
    client = create_client(url, key)

    cols = columns or INDICATOR_COLUMNS
    select_expr = ", ".join(cols)

    rows: list[dict] = []
    start = 0

    while True:
        resp = (
            client.table(table_name)
            .select(select_expr)
            .range(start, start + batch_size - 1)
            .execute()
        )
        batch = resp.data or []
        rows.extend(batch)
        if len(batch) < batch_size:
            break
        start += batch_size

    df = pd.DataFrame(rows)
    if df.empty:
        return pd.DataFrame(columns=cols)

    # Ensure numeric indicator/price columns are floats
    for col in cols:
        if col not in ("ticker", "timestamp") and col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    if "timestamp" in df.columns:
        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")

    return df

def compute_scores_and_stops(
    df: pd.DataFrame,
    account_equity: float = 25000.0,
    risk_pct: float = 1.0,
    buy_thresh: float = 75.0,
    sell_thresh: float = 75.0,
    swing_lookback: int = 5,
    buffer_pct: float = 0.25,
) -> pd.DataFrame:
    """Computes Long/Short scores (0-100), signal lights, stop prices, and share sizes."""
    out = df.sort_values(["ticker", "timestamp"]).copy()
    g = out.groupby("ticker", sort=False)
    prev = lambda col: g[col].shift(1)

    # --- 1. Trend & Structure (0 - 40 pts) ---
    ema200_rising = out["ema_200"] > prev("ema_200")
    ema50_rising = out["ema_50"] > prev("ema_50")
    ema200_falling = out["ema_200"] < prev("ema_200")
    ema50_falling = out["ema_50"] < prev("ema_50")

    long_regime = np.where(
        (out["close"] > out["ema_200"]) & ema200_rising,
        15,
        np.where(
            (out["close"] > out["ema_200"])
            | ((out["close"] >= out["ema_200"]) & (prev("close") < prev("ema_200"))),
            5,
            0,
        ),
    )
    short_regime = np.where(
        (out["close"] < out["ema_200"]) & ema200_falling,
        15,
        np.where(
            (out["close"] < out["ema_200"])
            | ((out["close"] <= out["ema_200"]) & (prev("close") > prev("ema_200"))),
            5,
            0,
        ),
    )

    bull_stack = (out["ema_20"] > out["ema_50"]) & (out["ema_50"] > out["ema_100"])
    bear_stack = (out["ema_20"] < out["ema_50"]) & (out["ema_50"] < out["ema_100"])

    long_mid = np.where(bull_stack & ema50_rising, 15, np.where(bull_stack | ema50_rising, 8, 0))
    short_mid = np.where(bear_stack & ema50_falling, 15, np.where(bear_stack | ema50_falling, 8, 0))

    above_short = (out["close"] > out["ema_9"]) & (out["ema_9"] > out["ema_20"])
    below_short = (out["close"] < out["ema_9"]) & (out["ema_9"] < out["ema_20"])

    long_loc = np.where(above_short & (out["close"] >= out["vwap"]), 10, np.where(above_short, 5, 0))
    short_loc = np.where(below_short & (out["close"] <= out["vwap"]), 10, np.where(below_short, 5, 0))

    # --- 2. Directional Strength (0 - 30 pts) ---
    adx_rising = out["adx"] > prev("adx")
    adx_pts = np.where((out["adx"] > 25) & adx_rising, 15, np.where(out["adx"] >= 20, 8, 0))

    di_bull_cross = (out["d_plus"] > out["d_minus"]) & (prev("d_plus") <= prev("d_minus"))
    di_bear_cross = (out["d_minus"] > out["d_plus"]) & (prev("d_minus") <= prev("d_plus"))

    long_di = np.where(out["d_plus"] > out["d_minus"], np.where(di_bull_cross, 15, 10), 0)
    short_di = np.where(out["d_minus"] > out["d_plus"], np.where(di_bear_cross, 15, 10), 0)

    # --- 3. Momentum & Stretch Penalty (0 - 30 pts, minus penalty) ---
    hist_rising = out["macd_hist"] > prev("macd_hist")
    hist_falling = out["macd_hist"] < prev("macd_hist")

    long_mom = np.where(
        (out["macd"] > out["macd_signal"]) & hist_rising,
        15,
        np.where((out["macd"] > out["macd_signal"]) | hist_rising, 8, 0),
    )
    short_mom = np.where(
        (out["macd"] < out["macd_signal"]) & hist_falling,
        15,
        np.where((out["macd"] < out["macd_signal"]) | hist_falling, 8, 0),
    )

    dist_ema20_pct = ((out["close"] - out["ema_20"]) / out["ema_20"].replace(0, np.nan)) * 100.0
    long_pen = np.where(dist_ema20_pct > 12, 15, np.where(dist_ema20_pct > 8, 8, 0))
    short_pen = np.where(dist_ema20_pct < -12, 15, np.where(dist_ema20_pct < -8, 8, 0))

    out["long_score"] = np.clip(long_regime + long_mid + long_loc + adx_pts + long_di + long_mom - long_pen, 0, 100)
    out["short_score"] = np.clip(short_regime + short_mid + short_loc + adx_pts + short_di + short_mom - short_pen, 0, 100)

    # --- 4. Signal Light & Action ---
    buy_cond = (out["long_score"] >= buy_thresh) & (out["long_score"] > out["short_score"]) & (out["d_plus"] > out["d_minus"])
    sell_cond = (out["short_score"] >= sell_thresh) & (out["short_score"] > out["long_score"]) & (out["d_minus"] > out["d_plus"])

    out["action"] = np.where(buy_cond, "BUY", np.where(sell_cond, "SELL", "WATCH"))
    out["signal_light"] = np.where(
        out["action"] == "BUY",
        "🟢",
        np.where(out["action"] == "SELL", "🔴", "🟡"),
    )

    # --- 5. Structural Stop-Loss & Position Sizing ---
    prior_low = g["low"].shift(1).rolling(swing_lookback, min_periods=1).min()
    prior_high = g["high"].shift(1).rolling(swing_lookback, min_periods=1).max()

    long_anchor = np.minimum(prior_low, np.minimum(out["ema_20"], out["vwap"]))
    short_anchor = np.maximum(prior_high, np.maximum(out["ema_20"], out["vwap"]))

    long_stop = long_anchor * (1.0 - buffer_pct / 100.0)
    short_stop = short_anchor * (1.0 + buffer_pct / 100.0)

    out["stop_price"] = np.where(
        out["action"] == "BUY",
        long_stop,
        np.where(out["action"] == "SELL", short_stop, np.nan),
    )

    risk_per_share = np.where(
        out["action"] == "BUY",
        out["close"] - out["stop_price"],
        np.where(out["action"] == "SELL", out["stop_price"] - out["close"], np.nan),
    )
    valid_risk = risk_per_share > 0
    max_risk_dollars = account_equity * (risk_pct / 100.0)

    out["stop_dist_pct"] = np.where(
        valid_risk,
        (risk_per_share / out["close"].replace(0, np.nan)) * 100.0,
        np.nan,
    )
    out["shares"] = np.where(
        valid_risk,
        np.floor(max_risk_dollars / np.where(valid_risk, risk_per_share, np.nan)),
        0,
    )

    out["ema200_rising"] = ema200_rising
    out["adx_rising"] = adx_rising
    out["dist_ema20_pct"] = dist_ema20_pct

    #out = df.copy()
    # Determine action from scores and directional pressure
    buy_cond = (out["long_score"] >= 75.0) & (out["long_score"] > out["short_score"]) & (out["d_plus"] > out["d_minus"])
    sell_cond = (out["short_score"] >= 75.0) & (out["short_score"] > out["long_score"]) & (out["d_minus"] > out["d_plus"])
    out["action"] = np.where(buy_cond, "BUY", np.where(sell_cond, "SELL", "WATCH"))
    out["signal_light"] = np.where(out["action"] == "BUY", "🟢", np.where(out["action"] == "SELL", "🔴", "🟡"),)

    return out


def select_buckets(scored_df: pd.DataFrame, min_score: float = 75.0, top_n: int = 15) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Splits latest bar per ticker into Fast Moves and Asymmetric Deals."""
    latest = scored_df.sort_values("timestamp").groupby("ticker", as_index=False).last()
    actionable = latest[latest["action"].isin(["BUY", "SELL"])].copy()

    actionable["score"] = np.where(
        actionable["action"] == "BUY",
        actionable["long_score"],
        actionable["short_score"],
    )
    actionable = actionable[actionable["score"] >= min_score]

    fast_mask = (
        actionable["adx_rising"]
        & (actionable["adx"] >= 20)
        & (actionable["dist_ema20_pct"].abs() <= 10)
    )
    fast_moves = actionable[fast_mask].sort_values("score", ascending=False).head(top_n).copy()
    fast_moves["bucket"] = "FAST_MOVE"

    deal_mask = (
        ((actionable["action"] == "BUY") & actionable["ema200_rising"] & (actionable["dist_ema20_pct"].between(-4, 6)))
        | ((actionable["action"] == "SELL") & (~actionable["ema200_rising"]) & (actionable["dist_ema20_pct"].between(-6, 4)))
    )
    deals = actionable[deal_mask].sort_values("score", ascending=False).head(top_n).copy()
    deals["bucket"] = "DEAL"

    return fast_moves, deals


def deduplicate_alerts(df: pd.DataFrame, seen_path: Path) -> pd.DataFrame:
    """Skips alerts already sent for the same (timestamp, ticker, bucket, action)."""
    if df.empty:
        return df

    if seen_path.exists():
        seen = set(json.loads(seen_path.read_text(encoding="utf-8")))
    else:
        seen = set()

    fresh_rows = []
    for idx, r in df.iterrows():
        key = f"{r['timestamp']}|{r['ticker']}|{r['bucket']}|{r['action']}"
        if key not in seen:
            seen.add(key)
            fresh_rows.append(idx)

    seen_path.write_text(json.dumps(sorted(seen), indent=2), encoding="utf-8")
    return df.loc[fresh_rows].copy()


def format_section(df: pd.DataFrame, title: str) -> str:
    if df.empty:
        return f"=== {title} ===\nNo new alerts.\n"

    lines = [f"=== {title} ==="]
    for _, r in df.iterrows():
        stop_str = f"{r['stop_price']:.2f} ({r['stop_dist_pct']:.2f}%)" if pd.notna(r["stop_price"]) else "N/A"
        lines.append(
            f"{r['signal_light']} {r['action']:<4} | {r['ticker']:<5} | Score: {r['score']:>5.1f} | "
            f"Close: {r['close']:>6.2f} | Stop: {stop_str} | Shares: {int(r['shares']):>4d} | "
            f"ADX: {r['adx']:>4.1f} | dEMA20: {r['dist_ema20_pct']:+6.2f}%"
        )
    return "\n".join(lines) + "\n"

def format_alerts_table(df: pd.DataFrame, title: str) -> str:
    if df.empty:
        return f"=== {title} ===\nNo setups met the threshold.\n"

    lines = [f"=== {title} ==="]
    for _, row in df.iterrows():
        lines.append(
            f"{row['ticker']:<6} | {row['side']:<5} | Score: {row['score']:>5.1f} | "
            f"Close: {row['close']:.2f} | ADX: {row['adx']:.1f} | "
            f"dEMA20: {row['dist_ema20_pct']:+.2f}%"
        )
    return "\n".join(lines) + "\n"

def send_email_report(fast_moves: pd.DataFrame, deals: pd.DataFrame, recipient: str, dry_run: bool = False) -> None:
    
    """
    body = (
        "Scanner Test Digest\n"
        "===================\n\n"
        + format_section(fast_moves, "FAST MOVES")
        + "\n"
        + format_section(deals, "ASYMMETRIC DEALS")
    )
    """

    body = (
        "Scanner Alert Digest\n"
        "===================\n\n"
        + format_alerts_table(fast_moves, "Fast Moves (Intraday / Quick Swing)")
        + "\n"
        + format_alerts_table(deals, "Asymmetric Deals (Swing / Multi-Year)")
    )

    if dry_run:
        print(body)
        return

    msg = EmailMessage()
    msg["Subject"] = f"Alerts: {len(fast_moves)} Fast | {len(deals)} Deals"
    msg["From"] = SMTP_USER
    msg["To"] = EMAIL_TO
    msg.set_content(body)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(msg)

def export_android_payload(fast_moves: pd.DataFrame, deals: pd.DataFrame, out_path: Path) -> None:
    cols = ["ticker", "bucket", "action", "signal_light", "score", "close", "stop_price", "stop_dist_pct", "shares", "adx", "dist_ema20_pct"]
    payload = {
        "fast_moves": json.loads(fast_moves[cols].to_json(orient="records")),
        "deals": json.loads(deals[cols].to_json(orient="records")),
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

def print_ticker_debug(scored_df: pd.DataFrame, tickers: list[str]) -> None:
    """Prints the latest row details and scores for specific tickers to debug alerts."""
    if not tickers:
        return

    latest = (
        scored_df[scored_df["ticker"].isin(tickers)]
        .sort_values("timestamp")
        .groupby("ticker", as_index=False)
        .last()
    )
    if latest.empty:
        print(f"[DEBUG] No rows found for tickers: {tickers}")
        return

    cols = [
        "ticker",
        "timestamp",
        "close",
        "action",
        "signal_light",
        "long_score",
        "short_score",
        "stop_price",
        "stop_dist_pct",
        "shares",
        "adx",
        "d_plus",
        "d_minus",
        "dist_ema20_pct",
    ]
    available_cols = [c for c in cols if c in latest.columns]
    print("\n--- TICKER DEBUG SNAPSHOT ---")
    print(latest[available_cols].to_string(index=False))
    print("-----------------------------\n")

def explain_ticker_scores(df: pd.DataFrame, tickers: list[str]) -> pd.DataFrame:
    """Returns a readable point-by-point breakdown on the latest bar for each requested ticker."""
    ordered = df.sort_values(["ticker", "timestamp"]).copy()
    g = ordered.groupby("ticker", sort=False)
    prev = lambda col: g[col].shift(1)

    ema200_rising = ordered["ema_200"] > prev("ema_200")
    ema50_rising = ordered["ema_50"] > prev("ema_50")
    ema200_falling = ordered["ema_200"] < prev("ema_200")
    ema50_falling = ordered["ema_50"] < prev("ema_50")

    long_regime = np.where(
        (ordered["close"] > ordered["ema_200"]) & ema200_rising,
        15,
        np.where(
            (ordered["close"] > ordered["ema_200"])
            | ((ordered["close"] >= ordered["ema_200"]) & (prev("close") < prev("ema_200"))),
            5,
            0,
        ),
    )
    short_regime = np.where(
        (ordered["close"] < ordered["ema_200"]) & ema200_falling,
        15,
        np.where(
            (ordered["close"] < ordered["ema_200"])
            | ((ordered["close"] <= ordered["ema_200"]) & (prev("close") > prev("ema_200"))),
            5,
            0,
        ),
    )

    bull_stack = (ordered["ema_20"] > ordered["ema_50"]) & (ordered["ema_50"] > ordered["ema_100"])
    bear_stack = (ordered["ema_20"] < ordered["ema_50"]) & (ordered["ema_50"] < ordered["ema_100"])

    long_mid = np.where(bull_stack & ema50_rising, 15, np.where(bull_stack | ema50_rising, 8, 0))
    short_mid = np.where(bear_stack & ema50_falling, 15, np.where(bear_stack | ema50_falling, 8, 0))

    above_short = (ordered["close"] > ordered["ema_9"]) & (ordered["ema_9"] > ordered["ema_20"])
    below_short = (ordered["close"] < ordered["ema_9"]) & (ordered["ema_9"] < ordered["ema_20"])

    long_loc = np.where(above_short & (ordered["close"] >= ordered["vwap"]), 10, np.where(above_short, 5, 0))
    short_loc = np.where(below_short & (ordered["close"] <= ordered["vwap"]), 10, np.where(below_short, 5, 0))

    adx_rising = ordered["adx"] > prev("adx")
    adx_pts = np.where((ordered["adx"] > 25) & adx_rising, 15, np.where(ordered["adx"] >= 20, 8, 0))

    di_bull_cross = (ordered["d_plus"] > ordered["d_minus"]) & (prev("d_plus") <= prev("d_minus"))
    di_bear_cross = (ordered["d_minus"] > ordered["d_plus"]) & (prev("d_minus") <= prev("d_plus"))

    long_di = np.where(ordered["d_plus"] > ordered["d_minus"], np.where(di_bull_cross, 15, 10), 0)
    short_di = np.where(ordered["d_minus"] > ordered["d_plus"], np.where(di_bear_cross, 15, 10), 0)

    hist_rising = ordered["macd_hist"] > prev("macd_hist")
    hist_falling = ordered["macd_hist"] < prev("macd_hist")

    long_mom = np.where(
        (ordered["macd"] > ordered["macd_signal"]) & hist_rising,
        15,
        np.where((ordered["macd"] > ordered["macd_signal"]) | hist_rising, 8, 0),
    )
    short_mom = np.where(
        (ordered["macd"] < ordered["macd_signal"]) & hist_falling,
        15,
        np.where((ordered["macd"] < ordered["macd_signal"]) | hist_falling, 8, 0),
    )

    dist_ema20_pct = ((ordered["close"] - ordered["ema_20"]) / ordered["ema_20"].replace(0, np.nan)) * 100.0
    long_pen = np.where(dist_ema20_pct > 12, -15, np.where(dist_ema20_pct > 8, -8, 0))
    short_pen = np.where(dist_ema20_pct < -12, -15, np.where(dist_ema20_pct < -8, -8, 0))

    ordered["L_regime"] = long_regime
    ordered["L_mid"] = long_mid
    ordered["L_loc"] = long_loc
    ordered["L_di"] = long_di
    ordered["L_mom"] = long_mom
    ordered["L_pen"] = long_pen
    ordered["ADX_pts"] = adx_pts

    ordered["S_regime"] = short_regime
    ordered["S_mid"] = short_mid
    ordered["S_loc"] = short_loc
    ordered["S_di"] = short_di
    ordered["S_mom"] = short_mom
    ordered["S_pen"] = short_pen

    ordered["long_total"] = np.clip(
        ordered["L_regime"] + ordered["L_mid"] + ordered["L_loc"] + ordered["L_di"] + ordered["ADX_pts"] + ordered["L_mom"] + ordered["L_pen"],
        0,
        100,
    )
    ordered["short_total"] = np.clip(
        ordered["S_regime"] + ordered["S_mid"] + ordered["S_loc"] + ordered["S_di"] + ordered["ADX_pts"] + ordered["S_mom"] + ordered["S_pen"],
        0,
        100,
    )

    latest = ordered[ordered["ticker"].isin(tickers)].groupby("ticker", as_index=False).last()
    show_cols = [
        "ticker", "timestamp", "close",
        "long_total", "L_regime", "L_mid", "L_loc", "L_di", "ADX_pts", "L_mom", "L_pen",
        "short_total", "S_regime", "S_mid", "S_loc", "S_di", "S_mom", "S_pen",
    ]
    return latest[show_cols]


def main() -> None:
    fallback_tickers = ["ANT"]
    supabase = get_supabase_client()
    tickers = get_tickers(supabase, fallback_tickers)
    print(f"Processing {len(tickers)} tickers...")

    
    period = "5y"
    interval = "1d"
    for ticker in tickers:
        try:
            rows = fetch_and_normalize(ticker=ticker, period=period)
            count = upsert_rows(supabase=supabase, rows=rows, batch_size=500)
            print(f"{ticker}: upserted {count} rows ({period}, {interval})")
        except Exception as exc:
            print(f"{ticker}: error - {exc}")
        time.sleep(0.5)  # Gentle pause between tickers

    latest_rows: list[dict[str, Any]] = []
    errors = 0
    for idx, ticker in enumerate(tickers, start=1):
        try:
            raw_df = fetch_raw_prices(supabase, ticker=ticker, limit=400)
            row = compute_latest_indicator_row(raw_df, ticker=ticker)
            if row:
                latest_rows.append(row)
            #else:
            #    print(f"[{idx}/{len(tickers)}] {ticker}: no rows in {STOCK_TABLE}")
        except Exception as exc:
            errors += 1
            print(f"[{idx}/{len(tickers)}] {ticker}: error - {exc}")

        if idx % 50 == 0 or idx == len(tickers):
            print(f"Progress: {idx}/{len(tickers)} tickers processed ({len(latest_rows)} ready, {errors} errors)")

        time.sleep(0.03)

    saved = upsert_latest_indicators(supabase, latest_rows, batch_size=500)
    print(f"Done. Upserted {saved}/{len(tickers)} latest indicator rows into {INDICATORS_TABLE} ({errors} errors).")
    
    df = load_flat_indicators(table_name="smyfinance_indicators_view")
    
    scored = compute_scores_and_stops(df, account_equity=25000.0, risk_pct=1.0)

    #print_ticker_debug(scored, tickers)
    #explain_ticker_scores(df, tickers);
    
    fast_moves, deals = select_buckets(scored, min_score=75.0, top_n=15)

    seen_file = Path("sent_alerts.json")
    fast_moves = deduplicate_alerts(fast_moves, seen_file)
    deals = deduplicate_alerts(deals, seen_file)

    export_android_payload(fast_moves, deals, Path("latest_alerts.json"))
    send_email_report(
        fast_moves=fast_moves,
        deals=deals,
        recipient=os.environ.get("ALERT_EMAIL_RECIPIENT", "you@example.com"),
        dry_run=True,  # Set True first to preview in terminal without sending email
    )


if __name__ == "__main__":
    main()
