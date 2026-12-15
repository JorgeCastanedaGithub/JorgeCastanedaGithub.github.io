import os
import smtplib
from email.message import EmailMessage
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
EMAIL_TO = os.getenv("EMAIL_TO")


def get_all_tickers(supabase: Client) -> list[str]:
    tickers: list[str] = []
    page_size = 1000
    start = 0

    while True:
        res = (
            supabase.table("companies")
            .select("ticker")
            .range(start, start + page_size - 1)
            .execute()
        )
        rows = res.data or []
        for row in rows:
            t = (row.get("ticker") or "").strip().upper()
            if t:
                tickers.append(t)
        if len(rows) < page_size:
            break
        start += page_size

    # Deduplicate while preserving order
    return list(dict.fromkeys(tickers))


def check_ticker_volume(supabase: Client, ticker: str) -> dict | None:
    y_res = (
        supabase.table("smyfinance")
        .select("ticker, timestamp, close, volume")
        .eq("ticker", ticker)
        .order("timestamp", desc=True)
        .limit(5)
        .execute()
    )
    y_rows = [r for r in (y_res.data or []) if r.get("volume") is not None]
    if len(y_rows) < 2:
        return None

    latest = y_rows[0]
    prev = y_rows[1]

    curr_vol = float(latest["volume"])
    prev_vol = float(prev["volume"])

    if prev_vol <= 0:
        return None

    # Fetch single gprices row for the ticker if needed for verification/context
    g_res = (
        supabase.table("smticker")
        .select("ticker, price, vol")
        .eq("ticker", ticker)
        .limit(1)
        .execute()
    )
    g_row = (g_res.data or [None])[0]

    ratio = curr_vol / prev_vol

    return {
        "ticker": ticker,
        "ratio": round(ratio, 2),
        "curr_vol": curr_vol,
        "prev_vol": prev_vol,
        "timestamp": latest.get("timestamp"),
        "close": latest.get("close"),
        "g_prices": g_row.get("prices") if g_row else None,
        "g_vol": g_row.get("vol") if g_row else None,
    }


def format_email_body(list_2x: list[dict], list_3x_plus: list[dict]) -> str:
    lines = ["VOLUME SPIKE REPORT", "=" * 40, ""]

    lines.append(f"LIST 1 — 2x Volume (2.0x to <3.0x prior day): {len(list_2x)}")
    if list_2x:
        for item in list_2x:
            lines.append(
                f"  - {item['ticker']}: {item['ratio']}x "
                f"(today: {item['curr_vol']:,.0f}, prev: {item['prev_vol']:,.0f}, date: {item['timestamp']})"
            )
    else:
        lines.append("  (None)")

    lines.append("")
    lines.append(f"LIST 2 — 3x or 3+ Volume (>=3.0x prior day): {len(list_3x_plus)}")
    if list_3x_plus:
        for item in list_3x_plus:
            lines.append(
                f"  - {item['ticker']}: {item['ratio']}x "
                f"(today: {item['curr_vol']:,.0f}, prev: {item['prev_vol']:,.0f}, date: {item['timestamp']})"
            )
    else:
        lines.append("  (None)")

    return "\n".join(lines)


def send_email(subject: str, body: str) -> None:
    if not all([SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, EMAIL_TO]):
        print("Email env vars not set; printing report instead:\n")
        print(body)
        return

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = EMAIL_TO
    msg.set_content(body)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.starttls()
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(msg)
    print(f"Email sent to {EMAIL_TO}")


def main() -> None:
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY in .env")

    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
    tickers = get_all_tickers(supabase)

    list_2x: list[dict] = []
    list_3x_plus: list[dict] = []

    for ticker in tickers:
        result = check_ticker_volume(supabase, ticker)
        if not result:
            continue

        ratio = result["ratio"]
        if ratio >= 3.0:
            list_3x_plus.append(result)
        elif ratio >= 2.0:
            list_2x.append(result)

    body = format_email_body(list_2x, list_3x_plus)
    send_email("Supabase Volume Alert: 2x and 3x+ Tickers", body)

if __name__ == "__main__":
    main()
