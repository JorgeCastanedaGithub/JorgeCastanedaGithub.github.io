import os
import time
from typing import Any

import numpy as np
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv
from supabase import Client, create_client

load_dotenv()

#CDMX_TZ = ZoneInfo("America/Mexico_City")

def get_supabase_client() -> Client:
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not url or not key:
        raise ValueError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY in environment.")
    return create_client(url, key)


def fetch_and_normalize(ticker: str, period: str = "1d", interval: str = "1d") -> list[dict[str, Any]]:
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

    df = df.tail(1).copy()
    df.columns = [str(col).strip().lower().replace(" ", "_") for col in df.columns]

    #today_cdmx = datetime.now(CDMX_TZ).date()
    #raw_idx = pd.to_datetime(df.index)
    #if raw_idx.tz is None:
    #    bar_dates_cdmx = raw_idx.tz_localize("UTC").tz_convert(CDMX_TZ).date
    #else:
    #    bar_dates_cdmx = raw_idx.tz_convert(CDMX_TZ).date

    #if bar_dates_cdmx[0] != today_cdmx:
    #    print(f"{ticker}: skipped - bar date ({bar_dates_cdmx[0]}) != today CDMX ({today_cdmx})")
    #    return []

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
    tickers = ["A","AAPL","ABBV","ABNB","ABT","ACGL","ACN","ADBE","ADI","ADM","ADP","ADSK","AEE","AEP","AFL","AIG","AIZ","AJG","AKAM","ALB","ALGN","ALL","ALLE","AMAT","AMCR","AMD","AME","AMGN","AMP","AMZN","ANET","AON","AOS","APA","APD","APH","APO","APP","APTV","ARES","ATO","AVGO","AVY","AWK","AXON","AXP","AZO",
"BA","BAC","BALL","BAX","BBY","BDX","BE","BEN","BF.B","BG","BIIB","BIL","BKNG","BKR","BLK","BMY","BR","BRK.B","BRO","BSX","BX","BXP",
"C","CARR","CASY","CAT","CB","CBOE","CBRE","CCI","CCL","CDNS","CDW","CEG","CF","CFG","CHD","CHRW","CHTR","CI","CIEN","CINF","CL","CLX","CMCSA","CME","CMG","CMI","CMS","CNC","CNP","COF","COHR","COIN","COO","COP","COR","COST","CPAY","CPRT","CPT","CRL","CRM","CRWD","CSCO","CSGP","CSX","CTAS","CTSH","CVNA","CVS","CVX",
"D","DAL","DASH","DD","DDOG","DE","DECK","DELL","DG","DGX","DHI","DHR","DIS","DLR","DLTR","DOC","DOV","DOW","DPZ","DRI","DTE","DUK","DVA","DVN","DXCM",
"EBAY","ECHO","ECL","ED","EFX","EG","EIX","EL","ELV","EME","EMR","EOG","EQIX","EQT","ERIE","ES","ESS","ETN","ETR","EVRG","EW","EXC","EXE","EXPD","EXPE","EXR",
"F","FANG","FDS","FDX","FDXF","FE","FFIV","FIBRAPL14","FICO","FIS","FISV","FITB","FIX","FLEX","FMTY14","FOX","FOXA","FRT","FSLR","FTNT","FTV","FUNO11",
"GD","GDDY","GE","GEHC","GEN","GEV","GILD","GIS","GL","GLW","GM","GNRC","GOOGL","GPN","GRMN","GS","GWW",
"HAL","HAS","HBAN","HCA","HD","HIG","HII","HLT","HON","HONA","HOOD","HPE","HPQ","HRL","HST","HSY","HUBB","HUM","HWM",
"IAU","IBKR","IBM","ICE","IDXX","IEX","IFF","ILMN","INCY","INTC","INTU","INVH","INX","IP","IQV","IR","IRM","ISRG","IT","ITW","IVVPESOISHRS","IVZ",
"J","JBL","JCI","JEPI","JEPQ","JKHY","JNJ","JPM",
"KDP","KEY","KEYS","KHC","KIM","KLAC","KMB","KMI","KO","KR",
"L","LDOS","LEN","LH","LHX","LII","LIN","LITE","LLY","LMT","LNT","LOW","LRCX","LULU","LUV","LVS","LYB","LYV",
"MA","MAA","MAR","MAS","MCD","MCHP","MCK","MCO","MDLZ","MDT","MET","META","MGM","MKC","MMM","MNST","MO","MOS","MPC","MPWR","MRK","MRNA","MRSH","MRVL","MS","MSCI","MSFT","MSI","MTB","MTD","MU",
"NCLH","NDAQ","NDSN","NEE","NFLX","NI","NKE","NOC","NOW","NRG","NSC","NTAP","NTRS","NVDA","NVR","NWS","NWSA","NXPI",
"O","ODFL","OKE","OKTA","OMC","ON","ORCL","ORLY","OTIS","OXY",
"P","PANW","PAYX","PCAR","PCG","PEG","PEP","PFE","PFG","PG","PGR","PH","PHM","PKG","PLD","PLTR","PM","PNR","PNW","PODD","PPG","PPL","PRU","PSA","PSX","PTC","PWR","PYPL",
"Q","QCOM","QQQ",
"RCL","RDDT","REG","REGN","RF","RJF","RL","RMD","ROK","ROL","ROP","ROST","RSG","RTX","RVTY",
"SBAC","SBUX","SCHD","SCHW","SGOV","SHW","SJM","SKYD","SLB","SMCI","SN","SNA","SNDK","SNPS","SO","SOLV","SPG","SPGI","SPLG","SPX","SPY","SQQQ","SRE","STE","STT","STX","STZ","SW","SWK","SWKS","SYF","SYK",
"TDG","TDY","TEL","TER","TFC","TGT","TJX","TKO","TMO","TPR","TQQQ","TRGP","TRMB","TROW","TRV","TSCO","TSLA","TSN","TT","TTWO","TWLO","TXN","TXT","TYL","UAL","UBER","UDR","UHS","ULTA","UNH","UNP","UPS","URI",
"V","VEEV","VICI","VIG","VLO","VLTO","VMRK","VOO","VRSK","VRSN","VRT","VRTX","VST","VT","VTR","VTRS","VYLR",
"WAB","WAT","WDAY","WDC","WEC","WELL","WFC","WM","WMB","WMT","WRB","WSM","WTW","WY","WYNN",
"XEL","XOM","XYL","XYZ","YUM","ZBH","ZBRA","ZST","CAH","CRH","FAST","FCX","FERG","GPC","HSIC","MLM","NEM","NUE","STLD","SYY","T","TMUS","VMC","VZ","ANT","BIMBOA","GMEXICOB",]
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
