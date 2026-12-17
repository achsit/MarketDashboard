#!/usr/bin/env python3
"""
Daily / Weekly Fab Five Proxy + Bottom-Picking Overlay Generator for MarketDashboard.

Fetches scrape-resistant free sources:
  - yfinance: SPY, RSP, 11 SPDR Sector ETFs, ^VIX, ^VIX3M, ^IRX
  - FRED CSV: DGS10 (10Y Yield) & BAMLH0A0HYM2 (ICE BofA HY OAS; falls back to BAA10Y)
  - AAII XLS: Official AAII Investor Sentiment Survey (Bull-Bear Spread)

Outputs:
  1) data/fab5_latest.json   (current readings + trailing 2-year weekly history)
  2) Splices the rendered Fab Five panel into index.html between
     <!-- FAB5:START --> and <!-- FAB5:END -->.

Model parameters (locked from 20-year AAII backtest, Variant C):
  - Core Fab Five evaluated on Friday closes (-5 to +5); Bullish >= +1.5, Bearish < -1.5
  - Bottom-Picker Overlay evaluated daily during Bearish regimes (50% SPY on Credit Peak + Breadth Thrust)
  - Full Confirmation scales back to 100% SPY when Fab Five >= -1.5
"""

from __future__ import annotations

import argparse
import html
import io
import json
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "fab5_latest.json"
RATES_DATA_PATH = ROOT / "data" / "rates.json"
INDEX_PATH = ROOT / "index.html"
START_MARK = "<!-- FAB5:START -->"
END_MARK = "<!-- FAB5:END -->"

SECTOR_ETFS = [
    "XLB", "XLC", "XLE", "XLF", "XLI", "XLK",
    "XLP", "XLRE", "XLU", "XLV", "XLY",
]
CORE_TICKERS = ["SPY", "RSP", "^VIX", "^VIX3M", "^IRX"]
AAII_XLS_URL = "https://www.aaii.com/files/surveys/sentiment.xls"
CNN_FG_CSV_URL = "https://raw.githubusercontent.com/whit3rabbit/fear-greed-data/main/fear-greed.csv"
CNN_FG_API_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
NYFED_SOFR_RECENT_URL = "https://markets.newyorkfed.org/api/rates/secured/sofr/last/15.json"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Locked Variant C parameters + CNN Fear & Greed & SOFR-IORB extensions
PARAMS = {
    "breadth_bull": 0.60,
    "breadth_bear": 0.40,
    "aaii_spread_fear": -20.0,
    "aaii_spread_greed": 25.0,
    "vix_ratio_fear": 1.05,
    "vix_ratio_greed": 0.85,
    "cnn_fg_fear": 25.0,
    "cnn_fg_greed": 75.0,
    "hy_stress_mult": 1.15,
    "sofr_iorb_stress_bps": 5.0,
    "sofr_iorb_sma_days": 5,
    "cap_hy_mult": 1.15,
    "cap_watch_days": 60,
    "hy_peak_sma": 20,
    "thrust_lookback": 10,
    "thrust_sma": 20,
    "thrust_sector_pct": 0.80,
    "bear_threshold": -1.5,
    "bull_threshold": 1.5,
    "confirm_threshold": -1.5,
}


def load_previous() -> Optional[Dict[str, Any]]:
    try:
        return json.loads(DATA_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None


def fetch_fred_csv(series_id: str, start_date: str) -> pd.Series:
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={start_date}"
    try:
        res = subprocess.run(
            ["curl", "-sS", "--fail", "--max-time", "30", url],
            capture_output=True,
            text=True,
            check=True,
        )
        csv_text = res.stdout
    except Exception:
        r = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=45)
        r.raise_for_status()
        csv_text = r.text

    df = pd.read_csv(io.StringIO(csv_text))
    date_col, val_col = df.columns[0], df.columns[1]
    df[date_col] = pd.to_datetime(df[date_col], errors="coerce")
    df[val_col] = pd.to_numeric(df[val_col], errors="coerce")
    s = df.dropna(subset=[date_col, val_col]).set_index(date_col)[val_col].sort_index()
    if len(s) < 50:
        raise ValueError(f"FRED {series_id} returned too few rows ({len(s)})")
    s.name = series_id
    return s


def fetch_aaii_df() -> pd.DataFrame:
    import xlrd

    with tempfile.NamedTemporaryFile(suffix=".xls", delete=True) as tmp:
        subprocess.run(
            [
                "curl", "-sS", "-L", "--fail", "--max-time", "25",
                "-A", BROWSER_UA,
                "-H", "Accept: application/vnd.ms-excel,*/*",
                AAII_XLS_URL,
                "-o", tmp.name,
            ],
            check=True,
        )
        wb = xlrd.open_workbook(tmp.name)
        sheet_name = "SENTIMENT" if "SENTIMENT" in wb.sheet_names() else wb.sheet_names()[0]
        sh = wb.sheet_by_name(sheet_name)

        records = []
        for r_idx in range(sh.nrows):
            cell0 = sh.cell(r_idx, 0)
            dt = None
            if cell0.ctype == xlrd.XL_CELL_DATE:
                tup = xlrd.xldate_as_tuple(cell0.value, wb.datemode)
                dt = pd.Timestamp(tup[0], tup[1], tup[2])
            elif cell0.ctype == xlrd.XL_CELL_TEXT and cell0.value.strip():
                parsed = pd.to_datetime(cell0.value.strip(), errors="coerce")
                if pd.notna(parsed):
                    dt = parsed
            if dt is None:
                continue

            def num(col_i: int) -> Optional[float]:
                if col_i >= sh.ncols:
                    return None
                c = sh.cell(r_idx, col_i)
                if c.ctype == xlrd.XL_CELL_NUMBER:
                    return float(c.value)
                if c.ctype == xlrd.XL_CELL_TEXT:
                    try:
                        return float(c.value.replace("%", "").strip())
                    except ValueError:
                        return None
                return None

            bull = num(1)
            neut = num(2)
            bear = num(3)
            spread = num(6)
            if bull is None or bear is None:
                continue
            scale = 100.0 if abs(bull) <= 1.5 and abs(bear) <= 1.5 else 1.0
            bull_pp = bull * scale
            neut_pp = (neut * scale) if neut is not None else np.nan
            bear_pp = bear * scale
            spread_pp = (spread * scale) if spread is not None else (bull_pp - bear_pp)
            records.append((dt, bull_pp, neut_pp, bear_pp, spread_pp))

    df = pd.DataFrame(
        records,
        columns=["date", "aaii_bull", "aaii_neutral", "aaii_bear", "aaii_spread"],
    )
    df = df.dropna(subset=["date", "aaii_spread"]).sort_values("date")
    df = df.drop_duplicates(subset=["date"], keep="last").set_index("date")
    if len(df) < 50:
        raise ValueError("AAII spreadsheet returned too few rows")
    return df


def fetch_yf_window(start_date: str) -> pd.DataFrame:
    tickers = CORE_TICKERS + SECTOR_ETFS
    raw = yf.download(
        tickers,
        start=start_date,
        auto_adjust=True,
        progress=False,
        threads=True,
    )
    if isinstance(raw.columns, pd.MultiIndex):
        close = raw["Close"].copy()
    else:
        close = raw[["Close"]].copy()
    close.index = pd.to_datetime(close.index).tz_localize(None)
    return close.sort_index()


def round_opt(val: Any, digits: int = 2) -> Optional[float]:
    try:
        f = float(val)
        return None if not np.isfinite(f) else round(f, digits)
    except Exception:
        return None


def cnn_fg_rating(val: Optional[float]) -> str:
    if val is None or not np.isfinite(val):
        return "—"
    if val <= 25.0:
        return "Extreme Fear"
    if val < 45.0:
        return "Fear"
    if val <= 55.0:
        return "Neutral"
    if val < 75.0:
        return "Greed"
    return "Extreme Greed"


def fetch_cnn_fear_greed(start_date: str) -> Tuple[pd.Series, str]:
    """
    Fetches CNN Fear & Greed Index (0-100):
      1) Historical backbone from whit3rabbit/fear-greed-data CSV (2011-present).
      2) Overlays trailing 30d from CNN live API so same-day US-close readings are
         available even before whit3rabbit's 23:00 UTC daily pull.
    """
    parts: List[pd.Series] = []
    sources_used: List[str] = []

    try:
        r = requests.get(CNN_FG_CSV_URL, headers={"User-Agent": BROWSER_UA}, timeout=25)
        r.raise_for_status()
        df_csv = pd.read_csv(io.StringIO(r.text))
        date_col = next((c for c in df_csv.columns if c.strip().lower() == "date"), df_csv.columns[0])
        val_col = next((c for c in df_csv.columns if "fear" in c.strip().lower()), df_csv.columns[1])
        df_csv[date_col] = pd.to_datetime(df_csv[date_col], errors="coerce")
        df_csv[val_col] = pd.to_numeric(df_csv[val_col], errors="coerce")
        s_csv = (
            df_csv.dropna(subset=[date_col, val_col])
            .set_index(date_col)[val_col]
            .sort_index()
        )
        s_csv = s_csv.loc[s_csv.index >= pd.Timestamp(start_date)]
        if len(s_csv) > 0:
            parts.append(s_csv)
            sources_used.append("whit3rabbit CSV")
    except Exception:
        pass

    try:
        api_start = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%d")
        r = requests.get(
            f"{CNN_FG_API_URL}/{api_start}",
            headers={
                "User-Agent": BROWSER_UA,
                "Referer": "https://edition.cnn.com/markets/fear-and-greed",
                "Accept": "application/json,*/*",
            },
            timeout=20,
        )
        r.raise_for_status()
        payload = r.json()
        rows: List[Tuple[pd.Timestamp, float]] = []
        for item in payload.get("fear_and_greed_historical", {}).get("data", []):
            x_ms = item.get("x")
            y_val = item.get("y")
            if x_ms is not None and y_val is not None:
                dt = pd.to_datetime(x_ms, unit="ms", utc=True).tz_localize(None).normalize()
                rows.append((dt, float(y_val)))
        fg_now = payload.get("fear_and_greed", {})
        if fg_now.get("score") is not None and fg_now.get("timestamp"):
            dt_now = pd.to_datetime(fg_now["timestamp"], utc=True).tz_localize(None).normalize()
            rows.append((dt_now, float(fg_now["score"])))
        if rows:
            s_api = pd.Series(
                [v for _, v in rows],
                index=pd.DatetimeIndex([d for d, _ in rows]),
            )
            s_api = s_api.groupby(level=0).last().sort_index()
            parts.append(s_api)
            sources_used.append("CNN API")
    except Exception:
        pass

    if not parts:
        raise RuntimeError("Neither whit3rabbit CSV nor CNN Fear & Greed API responded")

    combined = parts[0]
    for extra in parts[1:]:
        combined = extra.combine_first(combined)
    combined = combined.sort_index()
    combined = combined[~combined.index.duplicated(keep="last")]
    combined.name = "cnn_fg"
    return combined, "CNN Fear & Greed (" + " + ".join(sources_used) + ")"


def _series_from_points(points: List[Dict[str, Any]], name: str) -> pd.Series:
    if not points:
        return pd.Series(dtype=float, name=name)
    dates = pd.to_datetime([p["date"] for p in points], errors="coerce")
    vals = pd.to_numeric([p["value"] for p in points], errors="coerce")
    s = pd.Series(vals, index=dates, name=name).dropna()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s


def fetch_sofr_iorb(start_date: str) -> Tuple[pd.Series, pd.Series, str]:
    """
    Loads official SOFR and IORB daily series:
      1) Reuses data/rates.json (maintained by scripts/fetch-rates.js) as primary store.
      2) Overlays live NY Fed recent SOFR prints + refreshes FRED SOFR/IORB if rates.json
         is missing or lags behind recent trading days.
    """
    sofr = pd.Series(dtype=float, name="SOFR")
    iorb = pd.Series(dtype=float, name="IORB")
    src_tags: List[str] = []

    if RATES_DATA_PATH.exists():
        try:
            rdata = json.loads(RATES_DATA_PATH.read_text(encoding="utf-8"))
            series_map = rdata.get("series", {})
            fred_sofr = _series_from_points(series_map.get("fredSofr", {}).get("points", []), "SOFR")
            ny_recent = _series_from_points(series_map.get("nyFedRecent", {}).get("points", []), "SOFR")
            ny_latest = _series_from_points(series_map.get("nyFedLatest", {}).get("points", []), "SOFR")
            fred_iorb = _series_from_points(series_map.get("fredIorb", {}).get("points", []), "IORB")
            if len(fred_sofr) > 0:
                sofr = fred_sofr
            for overlay in (ny_recent, ny_latest):
                if len(overlay) > 0:
                    sofr = overlay.combine_first(sofr)
            if len(fred_iorb) > 0:
                iorb = fred_iorb
            if len(sofr) > 0 and len(iorb) > 0:
                src_tags.append("rates.json (NY Fed + FRED)")
        except Exception:
            pass

    cutoff_fresh = pd.Timestamp(datetime.now(timezone.utc).date() - timedelta(days=5))
    need_sofr_refresh = len(sofr) < 50 or sofr.index.max() < cutoff_fresh
    need_iorb_refresh = len(iorb) < 50 or iorb.index.max() < cutoff_fresh

    if need_sofr_refresh:
        try:
            live_sofr = fetch_fred_csv("SOFR", start_date)
            sofr = live_sofr.combine_first(sofr)
            src_tags.append("FRED SOFR")
        except Exception:
            pass
        try:
            r = requests.get(NYFED_SOFR_RECENT_URL, headers={"User-Agent": BROWSER_UA}, timeout=20)
            r.raise_for_status()
            rows = [
                {"date": row["effectiveDate"], "value": float(row["percentRate"])}
                for row in r.json().get("refRates", [])
                if row.get("effectiveDate") and row.get("percentRate") is not None
            ]
            ny_live = _series_from_points(rows, "SOFR")
            if len(ny_live) > 0:
                sofr = ny_live.combine_first(sofr)
                src_tags.append("NY Fed SOFR")
        except Exception:
            pass

    if need_iorb_refresh:
        try:
            live_iorb = fetch_fred_csv("IORB", start_date)
            iorb = live_iorb.combine_first(iorb)
            src_tags.append("FRED IORB")
        except Exception:
            pass

    sofr = sofr.sort_index()
    iorb = iorb.sort_index()
    if len(sofr) < 50 or len(iorb) < 50:
        raise RuntimeError(f"Insufficient SOFR ({len(sofr)}) or IORB ({len(iorb)}) history")

    sofr.name = "SOFR"
    iorb.name = "IORB"
    label = " / ".join(dict.fromkeys(src_tags)) if src_tags else "NY Fed + FRED SOFR/IORB"
    return sofr, iorb, label


def compute_model(previous: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    now_hkt = now_utc + timedelta(hours=8)
    start_date = (now_utc - timedelta(days=365 * 4)).strftime("%Y-%m-%d")

    warnings: List[str] = []

    # 1. Yahoo Finance prices
    prices = fetch_yf_window(start_date)
    idx = prices["SPY"].dropna().index

    # 2. FRED DGS10 (with ^TNX fallback if FRED times out)
    dgs10_source = "FRED DGS10"
    try:
        dgs10 = fetch_fred_csv("DGS10", start_date)
    except Exception as exc:
        warnings.append(f"FRED DGS10 unavailable ({exc}); fell back to Yahoo ^TNX")
        tnx = yf.download("^TNX", start=start_date, auto_adjust=False, progress=False)["Close"]
        if isinstance(tnx, pd.DataFrame):
            tnx = tnx.iloc[:, 0]
        tnx.index = pd.to_datetime(tnx.index).tz_localize(None)
        dgs10 = tnx.dropna().sort_index()
        dgs10_source = "Yahoo ^TNX (fallback)"

    # 3. FRED High-Yield Credit Spread (BAMLH0A0HYM2 primary, BAA10Y fallback)
    hy_source = "FRED BAMLH0A0HYM2 (HY OAS)"
    try:
        hy_oas = fetch_fred_csv("BAMLH0A0HYM2", start_date)
    except Exception as exc:
        warnings.append(f"FRED BAMLH0A0HYM2 unavailable ({exc}); fell back to FRED BAA10Y")
        hy_oas = fetch_fred_csv("BAA10Y", start_date)
        hy_source = "FRED BAA10Y (fallback)"

    # 4. AAII Sentiment Survey (fallback to prior cached AAII history if blocked)
    aaii_source = "AAII Survey (sentiment.xls)"
    aaii_stale = False
    try:
        aaii = fetch_aaii_df()
    except Exception as exc:
        aaii_stale = True
        warnings.append(f"AAII refresh failed ({exc}); kept prior AAII reading")
        prev_aaii = (previous or {}).get("rawCache", {}).get("aaii", [])
        if prev_aaii:
            aaii = pd.DataFrame(prev_aaii)
            aaii["date"] = pd.to_datetime(aaii["date"])
            aaii = aaii.set_index("date").sort_index()
        else:
            aaii = pd.DataFrame(columns=["aaii_bull", "aaii_neutral", "aaii_bear", "aaii_spread"])

    # 5. CNN Fear & Greed Index (whit3rabbit CSV + CNN live API overlay, cached fallback)
    cnn_fg_source = "CNN Fear & Greed"
    cnn_fg_stale = False
    try:
        cnn_fg, cnn_fg_source = fetch_cnn_fear_greed(start_date)
    except Exception as exc:
        cnn_fg_stale = True
        warnings.append(f"CNN Fear & Greed refresh failed ({exc}); kept prior reading")
        prev_fg = (previous or {}).get("rawCache", {}).get("cnnFg", [])
        cnn_fg = _series_from_points(prev_fg, "cnn_fg")

    # 6. SOFR & IORB (rates.json primary + FRED/NY Fed fallback, cached fallback)
    funding_source = "NY Fed + FRED SOFR/IORB"
    funding_stale = False
    try:
        sofr, iorb, funding_source = fetch_sofr_iorb(start_date)
    except Exception as exc:
        funding_stale = True
        warnings.append(f"SOFR/IORB refresh failed ({exc}); kept prior reading")
        prev_si = (previous or {}).get("rawCache", {}).get("sofrIorb", [])
        if prev_si:
            df_si = pd.DataFrame(prev_si)
            df_si["date"] = pd.to_datetime(df_si["date"])
            df_si = df_si.set_index("date").sort_index()
            sofr = pd.to_numeric(df_si["sofr"], errors="coerce").dropna()
            iorb = pd.to_numeric(df_si["iorb"], errors="coerce").dropna()
        else:
            sofr = pd.Series(dtype=float, name="SOFR")
            iorb = pd.Series(dtype=float, name="IORB")

    # --- Assemble daily feature DataFrame ---
    df = pd.DataFrame(index=idx)
    df["SPY"] = prices["SPY"].reindex(idx)
    df["RSP"] = prices["RSP"].reindex(idx)
    df["VIX"] = prices["^VIX"].reindex(idx).ffill()
    df["VIX3M"] = prices["^VIX3M"].reindex(idx).ffill()
    df["IRX"] = prices["^IRX"].reindex(idx).ffill()

    df["spy_sma20"] = df["SPY"].rolling(20).mean()
    df["spy_sma50"] = df["SPY"].rolling(50).mean()
    df["spy_sma200"] = df["SPY"].rolling(200).mean()
    df["spy_sma10m"] = df["SPY"].rolling(210).mean()
    df["spy_12m_ret"] = df["SPY"].pct_change(252)
    df["tbill_ann"] = df["IRX"].clip(lower=0.0) / 100.0

    sec_cols = [c for c in SECTOR_ETFS if c in prices.columns]
    sec = prices[sec_cols].reindex(idx)
    sec_sma200 = sec.rolling(200).mean()
    sec_sma20 = sec.rolling(20).mean()
    df["sec_pct_200"] = (sec > sec_sma200).where(sec_sma200.notna()).mean(axis=1)
    df["sec_pct_20"] = (sec > sec_sma20).where(sec_sma20.notna()).mean(axis=1)
    df["sec_above_200_n"] = (sec > sec_sma200).sum(axis=1)
    df["sec_above_20_n"] = (sec > sec_sma20).sum(axis=1)
    df["sec_total_n"] = sec_sma200.notna().sum(axis=1)

    df["rsp_spy"] = df["RSP"] / df["SPY"]
    df["rsp_spy_sma200"] = df["rsp_spy"].rolling(200).mean()
    df["rsp_10d"] = df["RSP"].pct_change(PARAMS["thrust_lookback"])
    df["spy_10d"] = df["SPY"].pct_change(PARAMS["thrust_lookback"])

    df["vix_ratio"] = df["VIX"] / df["VIX3M"]

    if len(aaii) > 0:
        for col in ("aaii_bull", "aaii_bear", "aaii_spread"):
            df[col] = aaii[col].reindex(idx.union(aaii.index)).sort_index().ffill().reindex(idx)
        latest_aaii_date = aaii.index.max().strftime("%Y-%m-%d")
    else:
        df["aaii_bull"] = df["aaii_bear"] = df["aaii_spread"] = np.nan
        latest_aaii_date = None

    if len(cnn_fg) > 0:
        df["cnn_fg"] = cnn_fg.reindex(idx.union(cnn_fg.index)).sort_index().ffill().reindex(idx)
        latest_cnn_fg_date = cnn_fg.index.max().strftime("%Y-%m-%d")
    else:
        df["cnn_fg"] = np.nan
        latest_cnn_fg_date = None

    df["DGS10"] = dgs10.reindex(idx.union(dgs10.index)).sort_index().ffill().reindex(idx)
    df["HY_OAS"] = hy_oas.reindex(idx.union(hy_oas.index)).sort_index().ffill().reindex(idx)
    df["DGS10_sma200"] = df["DGS10"].rolling(200).mean()
    df["HY_sma200"] = df["HY_OAS"].rolling(200).mean()
    df["HY_sma20"] = df["HY_OAS"].rolling(PARAMS["hy_peak_sma"]).mean()

    if len(sofr) > 0 and len(iorb) > 0:
        df["SOFR"] = sofr.reindex(idx.union(sofr.index)).sort_index().ffill().reindex(idx)
        df["IORB"] = iorb.reindex(idx.union(iorb.index)).sort_index().ffill().reindex(idx)
        df["sofr_iorb_bps"] = (df["SOFR"] - df["IORB"]) * 100.0
        df["sofr_iorb_sma5"] = df["sofr_iorb_bps"].rolling(PARAMS["sofr_iorb_sma_days"]).mean()
        latest_sofr_iorb_date = min(sofr.index.max(), iorb.index.max()).strftime("%Y-%m-%d")
    else:
        df["SOFR"] = df["IORB"] = df["sofr_iorb_bps"] = df["sofr_iorb_sma5"] = np.nan
        latest_sofr_iorb_date = None

    iso = df.index.isocalendar()
    week_id = iso.year.astype(str) + "-" + iso.week.astype(str).str.zfill(2)
    df["is_week_end"] = (week_id != week_id.shift(-1)).values

    # --- Component Scores ---
    trend_bull = (df["SPY"] > df["spy_sma200"]) & (df["spy_sma50"] > df["spy_sma200"])
    trend_bear = (df["SPY"] < df["spy_sma200"]) & (df["spy_sma50"] < df["spy_sma200"])
    tape_trend = np.where(trend_bull, 1.0, np.where(trend_bear, -1.0, 0.0))

    breadth_bull = (df["sec_pct_200"] >= PARAMS["breadth_bull"]) | (
        (df["sec_pct_200"] >= 0.50) & (df["rsp_spy"] > df["rsp_spy_sma200"])
    )
    breadth_bear = (df["sec_pct_200"] <= PARAMS["breadth_bear"]) | (
        (df["sec_pct_200"] < 0.50) & (df["rsp_spy"] < df["rsp_spy_sma200"])
    )
    tape_breadth = np.where(breadth_bull, 1.0, np.where(breadth_bear, -1.0, 0.0))
    df["score_tape"] = tape_trend + tape_breadth

    vix_fear = df["vix_ratio"] > PARAMS["vix_ratio_fear"]
    aaii_fear = df["aaii_spread"].notna() & (df["aaii_spread"] < PARAMS["aaii_spread_fear"])
    cnn_fear = df["cnn_fg"].notna() & (df["cnn_fg"] <= PARAMS["cnn_fg_fear"])
    sent_bull = vix_fear | aaii_fear | cnn_fear

    vix_greed = df["vix_ratio"] < PARAMS["vix_ratio_greed"]
    aaii_greed = df["aaii_spread"].notna() & (df["aaii_spread"] > PARAMS["aaii_spread_greed"])
    cnn_greed = df["cnn_fg"].notna() & (df["cnn_fg"] >= PARAMS["cnn_fg_greed"])
    greed_votes = vix_greed.astype(int) + aaii_greed.astype(int) + cnn_greed.astype(int)
    sent_bear = greed_votes >= 2
    df["score_sentiment"] = np.where(sent_bull, 1.0, np.where(sent_bear, -1.0, 0.0))

    hy_tight = df["HY_OAS"] < df["HY_sma200"]
    hy_stress = df["HY_OAS"] > (df["HY_sma200"] * PARAMS["hy_stress_mult"])
    hy_above = df["HY_OAS"] > df["HY_sma200"]
    rate_friendly = df["DGS10"] <= df["DGS10_sma200"]
    funding_stress = df["sofr_iorb_sma5"].notna() & (df["sofr_iorb_sma5"] > PARAMS["sofr_iorb_stress_bps"])
    funding_ok = df["sofr_iorb_sma5"].isna() | (df["sofr_iorb_sma5"] <= PARAMS["sofr_iorb_stress_bps"])
    mon_bull = hy_tight & rate_friendly & funding_ok
    mon_bear = hy_stress | funding_stress | (hy_above & (~rate_friendly))
    df["score_monetary"] = np.where(mon_bear, -1.0, np.where(mon_bull, 1.0, 0.0))

    combo_bull = (df["SPY"] > df["spy_sma10m"]) & (df["spy_12m_ret"] > df["tbill_ann"])
    combo_bear = (df["SPY"] < df["spy_sma10m"]) & (df["spy_12m_ret"] < df["tbill_ann"])
    df["score_combo"] = np.where(combo_bull, 1.0, np.where(combo_bear, -1.0, 0.0))

    df["fab5_daily"] = (
        df["score_tape"]
        + df["score_sentiment"]
        + df["score_monetary"]
        + df["score_combo"]
    )
    df["fab5_score"] = df["fab5_daily"].where(df["is_week_end"]).ffill().fillna(df["fab5_daily"])

    # --- Bottom-Picking Overlay State Machine ---
    cap_setup = (
        (df["fab5_score"] < PARAMS["bear_threshold"])
        & (df["score_sentiment"] >= 1.0)
        & (df["HY_OAS"] > df["HY_sma200"] * PARAMS["cap_hy_mult"])
    )
    credit_peak = df["HY_OAS"] < df["HY_sma20"]
    breadth_thrust = ((df["rsp_10d"] > df["spy_10d"]) & (df["SPY"] > df["spy_sma20"])) | (
        df["sec_pct_20"] >= PARAMS["thrust_sector_pct"]
    )

    df["cap_setup"] = cap_setup
    df["credit_peak"] = credit_peak
    df["breadth_thrust"] = breadth_thrust

    n = len(df)
    bp_state = np.empty(n, dtype=object)
    alloc_pct = np.zeros(n, dtype=int)
    watch_ttl_arr = np.zeros(n, dtype=int)
    trigger_events: List[Dict[str, Any]] = []

    watch_ttl = 0
    early_active = False
    scores = df["fab5_score"].values
    cap_arr = cap_setup.values
    cp_arr = credit_peak.values
    bt_arr = breadth_thrust.values

    for i in range(n):
        sc = scores[i]
        if np.isnan(sc):
            bp_state[i] = "INACTIVE"
            alloc_pct[i] = 100
            continue
        if sc >= PARAMS["confirm_threshold"]:
            watch_ttl = 0
            early_active = False
            bp_state[i] = "INACTIVE"
            alloc_pct[i] = 100
        else:
            if cap_arr[i]:
                watch_ttl = PARAMS["cap_watch_days"]
            elif watch_ttl > 0:
                watch_ttl -= 1

            if not early_active and watch_ttl > 0 and cp_arr[i] and bt_arr[i]:
                early_active = True
                row_i = df.iloc[i]
                trigger_events.append({
                    "date": df.index[i].strftime("%Y-%m-%d"),
                    "spy": round_opt(row_i["SPY"], 2),
                    "score": int(round(sc)),
                    "hyOas": round_opt(row_i["HY_OAS"], 2),
                    "secPct20": round_opt(row_i["sec_pct_20"] * 100.0, 1),
                    "aaiiSpread": round_opt(row_i["aaii_spread"], 1),
                    "vixRatio": round_opt(row_i["vix_ratio"], 2),
                })

            if early_active:
                bp_state[i] = "RE-ENTRY TRIGGERED"
                alloc_pct[i] = 50
            elif watch_ttl > 0:
                bp_state[i] = "CAPITULATION WATCH"
                alloc_pct[i] = 0
            else:
                bp_state[i] = "INACTIVE"
                alloc_pct[i] = 0
        watch_ttl_arr[i] = watch_ttl

    df["bp_state"] = bp_state
    df["alloc_pct"] = alloc_pct
    df["watch_ttl"] = watch_ttl_arr

    # Trim to valid 200d+ history, trailing 2 years for chart
    valid = df.dropna(subset=["spy_sma200", "HY_sma200", "DGS10_sma200", "spy_sma10m"])
    cutoff_2y = valid.index.max() - pd.Timedelta(days=730)
    win_2y = valid.loc[cutoff_2y:]

    # Weekly samples (week-end + any trigger days + latest day)
    trigger_dates_2y = {e["date"] for e in trigger_events if e["date"] >= cutoff_2y.strftime("%Y-%m-%d")}
    mask_keep = (
        win_2y["is_week_end"]
        | win_2y.index.strftime("%Y-%m-%d").isin(trigger_dates_2y)
        | (win_2y.index == win_2y.index[-1])
    )
    sampled = win_2y.loc[mask_keep]

    def regime_of(score: float) -> str:
        if score >= PARAMS["bull_threshold"]:
            return "BULLISH"
        if score < PARAMS["bear_threshold"]:
            return "BEARISH"
        return "NEUTRAL"

    history = []
    for dt, row in sampled.iterrows():
        d_str = dt.strftime("%Y-%m-%d")
        sc = int(round(row["fab5_score"]))
        history.append({
            "date": d_str,
            "spy": round_opt(row["SPY"], 2),
            "spySma200": round_opt(row["spy_sma200"], 2),
            "score": sc,
            "dailyScore": int(round(row["fab5_daily"])),
            "regime": regime_of(sc),
            "bpState": str(row["bp_state"]),
            "allocationPct": int(row["alloc_pct"]),
            "isTrigger": d_str in trigger_dates_2y,
            "tape": int(round(row["score_tape"])),
            "sentiment": int(round(row["score_sentiment"])),
            "monetary": int(round(row["score_monetary"])),
            "combo": int(round(row["score_combo"])),
            "secPct200": round_opt(row["sec_pct_200"] * 100.0, 1),
            "rspSpyAbove200": bool(row["rsp_spy"] > row["rsp_spy_sma200"]) if pd.notna(row["rsp_spy_sma200"]) else None,
            "cnnFg": round_opt(row["cnn_fg"], 1),
            "aaiiSpread": round_opt(row["aaii_spread"], 1),
            "vixRatio": round_opt(row["vix_ratio"], 3),
            "hyOas": round_opt(row["HY_OAS"], 2),
            "hySma200": round_opt(row["HY_sma200"], 2),
            "dgs10": round_opt(row["DGS10"], 2),
            "sofrIorbBps": round_opt(row["sofr_iorb_bps"], 1),
            "sofrIorbSma5Bps": round_opt(row["sofr_iorb_sma5"], 1),
        })

    last = valid.iloc[-1]
    last_date = valid.index[-1].strftime("%Y-%m-%d")
    score_now = int(round(last["fab5_score"]))
    daily_now = int(round(last["fab5_daily"]))
    regime_now = regime_of(score_now)
    bp_now = str(last["bp_state"])
    alloc_now = int(last["alloc_pct"])
    if alloc_now == 100:
        alloc_label = "100% SPY"
    elif alloc_now == 50:
        alloc_label = "50% SPY / 50% T-Bills (Early Re-entry)"
    else:
        alloc_label = "0% SPY / 100% T-Bills (Defensive)"

    spy_vs_200 = (last["SPY"] / last["spy_sma200"] - 1.0) * 100.0
    hy_vs_200 = (last["HY_OAS"] / last["HY_sma200"] - 1.0) * 100.0
    dgs10_vs_200 = last["DGS10"] - last["DGS10_sma200"]
    spy_vs_10m = (last["SPY"] / last["spy_sma10m"] - 1.0) * 100.0
    excess_12m = (last["spy_12m_ret"] - last["tbill_ann"]) * 100.0

    # Keep recent AAII, CNN F&G, and SOFR/IORB points for resilient fallback in CI
    aaii_tail = []
    if len(aaii) > 0:
        for dt, r in aaii.tail(160).iterrows():
            aaii_tail.append({
                "date": dt.strftime("%Y-%m-%d"),
                "aaii_bull": round_opt(r["aaii_bull"], 2),
                "aaii_neutral": round_opt(r["aaii_neutral"], 2),
                "aaii_bear": round_opt(r["aaii_bear"], 2),
                "aaii_spread": round_opt(r["aaii_spread"], 2),
            })

    cnn_fg_tail = []
    if len(cnn_fg) > 0:
        for dt, val in cnn_fg.tail(600).items():
            cnn_fg_tail.append({"date": dt.strftime("%Y-%m-%d"), "value": round_opt(val, 2)})

    sofr_iorb_tail = []
    if len(sofr) > 0 and len(iorb) > 0:
        si_idx = sofr.index.union(iorb.index).sort_values()
        si_df = pd.DataFrame(index=si_idx)
        si_df["sofr"] = sofr.reindex(si_idx).ffill()
        si_df["iorb"] = iorb.reindex(si_idx).ffill()
        for dt, r in si_df.dropna().tail(600).iterrows():
            sofr_iorb_tail.append({
                "date": dt.strftime("%Y-%m-%d"),
                "sofr": round_opt(r["sofr"], 4),
                "iorb": round_opt(r["iorb"], 4),
            })

    cnn_fg_now = round_opt(last["cnn_fg"], 1)

    return {
        "schema": 2,
        "asOfUtc": now_utc.strftime("%Y-%m-%d %H:%M UTC"),
        "asOfHkt": now_hkt.strftime("%Y-%m-%d %H:%M HKT"),
        "latestDate": last_date,
        "warnings": warnings,
        "sources": {
            "prices": "Yahoo Finance (SPY, RSP, 11 SPDR Sectors, ^VIX, ^VIX3M, ^IRX)",
            "rates": dgs10_source,
            "credit": hy_source,
            "sentiment": aaii_source,
            "aaiiDate": latest_aaii_date,
            "aaiiStale": aaii_stale,
            "cnnFg": cnn_fg_source,
            "cnnFgDate": latest_cnn_fg_date,
            "cnnFgStale": cnn_fg_stale,
            "funding": funding_source,
            "sofrIorbDate": latest_sofr_iorb_date,
            "fundingStale": funding_stale,
            "fredDgs10Date": dgs10.index.max().strftime("%Y-%m-%d"),
            "fredCreditDate": hy_oas.index.max().strftime("%Y-%m-%d"),
        },
        "headline": {
            "score": score_now,
            "dailyScore": daily_now,
            "minScore": -5,
            "maxScore": 5,
            "regime": regime_now,
            "bottomPickerState": bp_now,
            "allocationPct": alloc_now,
            "allocationLabel": alloc_label,
        },
        "components": {
            "tape": {
                "weightPct": 40,
                "score": int(round(last["score_tape"])),
                "minScore": -2,
                "maxScore": 2,
                "spyClose": round_opt(last["SPY"], 2),
                "spySma50": round_opt(last["spy_sma50"], 2),
                "spySma200": round_opt(last["spy_sma200"], 2),
                "spyVs200Pct": round_opt(spy_vs_200, 2),
                "sectorsAbove200Pct": round_opt(last["sec_pct_200"] * 100.0, 1),
                "sectorsAbove200Count": int(last["sec_above_200_n"]),
                "sectorsTotal": int(last["sec_total_n"]),
                "rspSpyRatio": round_opt(last["rsp_spy"], 4),
                "rspSpyAbove200": bool(last["rsp_spy"] > last["rsp_spy_sma200"]),
            },
            "sentiment": {
                "weightPct": 20,
                "score": int(round(last["score_sentiment"])),
                "minScore": -1,
                "maxScore": 1,
                "aaiiSpreadPp": round_opt(last["aaii_spread"], 1),
                "aaiiBullPct": round_opt(last["aaii_bull"], 1),
                "aaiiBearPct": round_opt(last["aaii_bear"], 1),
                "aaiiDate": latest_aaii_date,
                "cnnFg": cnn_fg_now,
                "cnnFgRating": cnn_fg_rating(cnn_fg_now),
                "cnnFgDate": latest_cnn_fg_date,
                "vix": round_opt(last["VIX"], 2),
                "vix3m": round_opt(last["VIX3M"], 2),
                "vixRatio": round_opt(last["vix_ratio"], 3),
                "fearThresholdAaii": PARAMS["aaii_spread_fear"],
                "fearThresholdVixRatio": PARAMS["vix_ratio_fear"],
                "fearThresholdCnnFg": PARAMS["cnn_fg_fear"],
                "greedThresholdCnnFg": PARAMS["cnn_fg_greed"],
            },
            "monetary": {
                "weightPct": 20,
                "score": int(round(last["score_monetary"])),
                "minScore": -1,
                "maxScore": 1,
                "dgs10Pct": round_opt(last["DGS10"], 2),
                "dgs10Sma200Pct": round_opt(last["DGS10_sma200"], 2),
                "dgs10Vs200Pp": round_opt(dgs10_vs_200, 2),
                "creditSpreadPct": round_opt(last["HY_OAS"], 2),
                "creditSma200Pct": round_opt(last["HY_sma200"], 2),
                "creditVs200Pct": round_opt(hy_vs_200, 1),
                "creditSource": hy_source,
                "sofrPct": round_opt(last["SOFR"], 2),
                "iorbPct": round_opt(last["IORB"], 2),
                "sofrIorbBps": round_opt(last["sofr_iorb_bps"], 1),
                "sofrIorbSma5Bps": round_opt(last["sofr_iorb_sma5"], 1),
                "sofrIorbStressBps": PARAMS["sofr_iorb_stress_bps"],
                "sofrIorbDate": latest_sofr_iorb_date,
            },
            "combo": {
                "weightPct": 20,
                "score": int(round(last["score_combo"])),
                "minScore": -1,
                "maxScore": 1,
                "spyVs10mPct": round_opt(spy_vs_10m, 2),
                "spy12mRetPct": round_opt(last["spy_12m_ret"] * 100.0, 2),
                "tbill3mPct": round_opt(last["tbill_ann"] * 100.0, 2),
                "excess12mPct": round_opt(excess_12m, 2),
            },
        },
        "bottomPicker": {
            "state": bp_now,
            "watchDaysLeft": int(last["watch_ttl"]),
            "creditPeak": bool(last["credit_peak"]),
            "creditSma20Pct": round_opt(last["HY_sma20"], 2),
            "breadthThrust": bool(last["breadth_thrust"]),
            "sectorsAbove20Pct": round_opt(last["sec_pct_20"] * 100.0, 1),
            "sectorsAbove20Count": int(last["sec_above_20_n"]),
            "spyAbove20": bool(last["SPY"] > last["spy_sma20"]),
            "rspOutperf10d": bool(last["rsp_10d"] > last["spy_10d"]),
            "recentTriggers": [e for e in trigger_events if e["date"] >= cutoff_2y.strftime("%Y-%m-%d")],
        },
        "history": history,
        "rawCache": {
            "aaii": aaii_tail,
            "cnnFg": cnn_fg_tail,
            "sofrIorb": sofr_iorb_tail,
        },
    }


def esc(v: Any) -> str:
    return html.escape(str(v), quote=True)


def fmt_signed(v: Optional[float], digits: int = 1, suffix: str = "") -> str:
    if v is None:
        return "—"
    sign = "+" if v > 0 else ("−" if v < 0 else "")
    return f"{sign}{abs(v):.{digits}f}{suffix}"


def tone_class(score: int) -> str:
    if score > 0:
        return "is-bull"
    if score < 0:
        return "is-bear"
    return "is-neutral"


def render_html(model: Dict[str, Any]) -> str:
    h = model["headline"]
    c = model["components"]
    bp = model["bottomPicker"]
    src = model["sources"]

    regime_cls = {
        "BULLISH": "is-bull",
        "NEUTRAL": "is-neutral",
        "BEARISH": "is-bear",
    }.get(h["regime"], "is-neutral")

    bp_cls = {
        "RE-ENTRY TRIGGERED": "is-trigger",
        "CAPITULATION WATCH": "is-watch",
        "INACTIVE": "is-inactive",
    }.get(h["bottomPickerState"], "is-inactive")

    score_sign = "+" if h["score"] > 0 else ("−" if h["score"] < 0 else "")
    score_str = f"{score_sign}{abs(h['score'])} / +5"
    daily_sign = "+" if h["dailyScore"] > 0 else ("−" if h["dailyScore"] < 0 else "")
    daily_str = f"{daily_sign}{abs(h['dailyScore'])}"

    warn_html = ""
    if model["warnings"]:
        items = "".join(f"<li>{esc(w)}</li>" for w in model["warnings"])
        warn_html = f'<ul class="rates-alert">{items}</ul>'

    # Header Banner
    banner = (
        f'<div class="fab5-banner {regime_cls}">'
        f'<div class="fab5-banner-main">'
        f'<span class="fab5-kicker">Core Regime (Friday Eval)</span>'
        f'<div class="fab5-regime-row">'
        f'<span class="fab5-pill {regime_cls}">{esc(h["regime"])}</span>'
        f'<span class="fab5-score">{esc(score_str)}</span>'
        f'<span class="fab5-subscore">Daily snapshot: {esc(daily_str)} / +5</span>'
        f'</div>'
        f'<p class="fab5-alloc">Target Exposure: <strong>{esc(h["allocationLabel"])}</strong></p>'
        f'</div>'
        f'<div class="fab5-banner-overlay">'
        f'<span class="fab5-kicker">Bottom-Picker Overlay (Daily)</span>'
        f'<div class="fab5-regime-row">'
        f'<span class="fab5-pill {bp_cls}">{esc(h["bottomPickerState"])}</span>'
        f'</div>'
        f'<p class="fab5-overlay-meta">'
        f'Credit Peak (&lt;20d SMA): <strong>{"YES" if bp["creditPeak"] else "NO"}</strong> · '
        f'Breadth Thrust: <strong>{"YES" if bp["breadthThrust"] else "NO"}</strong> '
        f'({bp["sectorsAbove20Count"]}/{c["tape"]["sectorsTotal"]} sectors &gt; 20d SMA)'
        f'</p>'
        f'</div>'
        f'</div>'
    )

    # 4 Component Cards
    tape = c["tape"]
    sent = c["sentiment"]
    mon = c["monetary"]
    combo = c["combo"]

    def card(title: str, weight: int, score: int, max_s: int, primary: str, lines: List[str]) -> str:
        t_cls = tone_class(score)
        s_txt = f"{'+' if score > 0 else ('−' if score < 0 else '')}{abs(score)} / +{max_s}"
        rows = "".join(f"<li>{line}</li>" for line in lines)
        return (
            f'<article class="fab5-card {t_cls}">'
            f'<div class="fab5-card-top">'
            f'<div><p class="fab5-card-title">{esc(title)}</p><span class="fab5-card-wt">{weight}% weight</span></div>'
            f'<span class="fab5-score-badge {t_cls}">{esc(s_txt)}</span>'
            f'</div>'
            f'<p class="fab5-card-primary">{primary}</p>'
            f'<ul class="fab5-card-metrics">{rows}</ul>'
            f'</article>'
        )

    cnn_str = f'{sent["cnnFg"]:.1f} ({esc(sent["cnnFgRating"])})' if sent.get("cnnFg") is not None else "—"
    sofr_spr_str = fmt_signed(mon.get("sofrIorbBps"), 1, " bp")
    sofr_sma5_str = fmt_signed(mon.get("sofrIorbSma5Bps"), 1, " bp")

    cards_html = (
        '<div class="fab5-cards">'
        + card(
            "Tape",
            tape["weightPct"],
            tape["score"],
            tape["maxScore"],
            f'SPY ${tape["spyClose"]:.2f} <span>({fmt_signed(tape["spyVs200Pct"], 1, "%")} vs 200d)</span>',
            [
                f'50d / 200d SMA: <strong>${tape["spySma50"]:.2f}</strong> / <strong>${tape["spySma200"]:.2f}</strong>',
                f'Sector Breadth &gt;200d: <strong>{tape["sectorsAbove200Count"]}/{tape["sectorsTotal"]} ({tape["sectorsAbove200Pct"]:.0f}%)</strong> (Bull ≥60%, Bear ≤40%)',
                f'RSP/SPY Ratio: <strong>{tape["rspSpyRatio"]:.4f}</strong> ({"above" if tape["rspSpyAbove200"] else "below"} 200d SMA)',
            ],
        )
        + card(
            "Sentiment (Contrarian)",
            sent["weightPct"],
            sent["score"],
            sent["maxScore"],
            f'CNN F&amp;G {cnn_str} <span>· AAII {fmt_signed(sent["aaiiSpreadPp"], 1, " pp")}</span>',
            [
                f'CNN Fear &amp; Greed: <strong>{cnn_str}</strong> ({esc(sent.get("cnnFgDate") or "—")})',
                f'AAII Bull / Bear: <strong>{sent["aaiiBullPct"]:.1f}%</strong> / <strong>{sent["aaiiBearPct"]:.1f}%</strong> · VIX/VIX3M: <strong>{sent["vixRatio"]:.2f}</strong>',
                f'Panic (+1): CNN ≤ <strong>25</strong>, AAII &lt; <strong>−20 pp</strong>, or VIX/3M &gt; <strong>1.05</strong> · Greed (−1): 2 of 3',
            ],
        )
        + card(
            "Monetary",
            mon["weightPct"],
            mon["score"],
            mon["maxScore"],
            f'HY OAS {mon["creditSpreadPct"]:.2f}% <span>· SOFR−IORB {sofr_spr_str}</span>',
            [
                f'Credit 200d / 20d SMA: <strong>{mon["creditSma200Pct"]:.2f}%</strong> / <strong>{bp["creditSma20Pct"]:.2f}%</strong> ({fmt_signed(mon["creditVs200Pct"], 1, "%")} vs 200d)',
                f'SOFR − IORB: <strong>{sofr_spr_str}</strong> (5d SMA: <strong>{sofr_sma5_str}</strong> · stress &gt; <strong>+5 bp</strong>)',
                f'10Y Yield (DGS10): <strong>{mon["dgs10Pct"]:.2f}%</strong> ({fmt_signed(mon["dgs10Vs200Pp"], 2, " pp")} vs 200d {mon["dgs10Sma200Pct"]:.2f}%)',
            ],
        )
        + card(
            "Combo",
            combo["weightPct"],
            combo["score"],
            combo["maxScore"],
            f'12M vs T-Bill {fmt_signed(combo["excess12mPct"], 1, "%")}',
            [
                f'SPY vs 10M SMA (210d): <strong>{fmt_signed(combo["spyVs10mPct"], 1, "%")}</strong>',
                f'SPY 12M Return: <strong>{fmt_signed(combo["spy12mRetPct"], 1, "%")}</strong>',
                f'3M T-Bill (^IRX): <strong>{combo["tbill3mPct"]:.2f}%</strong>',
            ],
        )
        + "</div>"
    )

    # Interactive Chart container + embedded JSON payload for Chart.js
    chart_payload = json.dumps(
        {
            "history": model["history"],
            "recentTriggers": bp["recentTriggers"],
        },
        separators=(",", ":"),
    ).replace("</", "<\\/")

    triggers_note = ""
    if bp["recentTriggers"]:
        t_items = " · ".join(
            f'{esc(t["date"])} (SPY ${t["spy"]:.2f}, HY {t["hyOas"]:.2f}%)'
            for t in bp["recentTriggers"]
        )
        triggers_note = f'<p class="fab5-triggers-line"><strong>Recent Bottom-Picker Triggers (2Y):</strong> {t_items}</p>'

    def subpanel(canvas_id: str, title: str, legend_html: str, box_cls: str = "") -> str:
        cls = f"fab5-subpanel-box {box_cls}".strip()
        return (
            '<div class="fab5-subpanel">'
            f'<div class="fab5-subpanel-head">'
            f'<span class="fab5-subpanel-title">{title}</span>'
            f'<div class="fab5-subpanel-legend">{legend_html}</div>'
            '</div>'
            f'<div class="{cls}"><canvas id="{canvas_id}" aria-label="{esc(title)}"></canvas></div>'
            '</div>'
        )

    subpanels_html = (
        '<div class="fab5-subpanels">'
        + subpanel(
            "fab5SubScore",
            "Composite Score (−5 to +5)",
            '<span><i class="fab5-dot" style="background:#38bdf8"></i>Weekly Score</span>'
            '<span><i class="fab5-dash" style="border-color:#6ee7b7"></i>+1.5 Bull</span>'
            '<span><i class="fab5-dash" style="border-color:#f87171"></i>−1.5 Bear</span>',
            "is-compact",
        )
        + subpanel(
            "fab5SubBreadth",
            "Tape — Sector Breadth (% &gt; 200d SMA)",
            '<span><i class="fab5-dot" style="background:#34d399"></i>Sectors &gt; 200d</span>'
            '<span><i class="fab5-dash" style="border-color:#6ee7b7"></i>60% Bull</span>'
            '<span><i class="fab5-dash" style="border-color:#f87171"></i>40% Bear</span>',
            "is-compact",
        )
        + subpanel(
            "fab5SubSentiment",
            "Sentiment — CNN Fear &amp; Greed (L) &amp; AAII Spread (R)",
            '<span><i class="fab5-dot" style="background:#38bdf8"></i>CNN F&amp;G (0–100)</span>'
            '<span><i class="fab5-dot" style="background:#fbbf24"></i>AAII Spread (pp)</span>'
            f'<span>VIX/3M now: <strong>{sent["vixRatio"]:.2f}</strong></span>',
        )
        + subpanel(
            "fab5SubMonetary",
            "Credit &amp; Rates — HY OAS (L) &amp; 10Y Yield (R)",
            '<span><i class="fab5-dot" style="background:#f87171"></i>HY OAS (%)</span>'
            '<span><i class="fab5-dash" style="border-color:#94a3b8"></i>HY 200d SMA</span>'
            '<span><i class="fab5-dot" style="background:#a78bfa"></i>10Y Yield (%)</span>',
        )
        + subpanel(
            "fab5SubFunding",
            "Funding Liquidity — SOFR − IORB Spread (bps)",
            '<span><i class="fab5-dot" style="background:#7dd3fc"></i>Daily Spread</span>'
            '<span><i class="fab5-dot" style="background:#e8eefc"></i>5d SMA</span>'
            '<span><i class="fab5-dash" style="border-color:#f87171"></i>+5 bp Stress</span>',
            "is-bottom",
        )
        + "</div>"
    )

    chart_html = (
        '<figure class="rates-chart fab5-chart-wrap">'
        '<figcaption>SPY Price with Fab Five Regime Bands, Bottom-Picker Triggers &amp; Indicator Sub-Panels (Trailing 2 Years)</figcaption>'
        '<div class="fab5-legend">'
        '<span><i class="fab5-swatch is-bull"></i>Bullish (≥ +1.5)</span>'
        '<span><i class="fab5-swatch is-neutral"></i>Neutral (−1.5 to +1.5)</span>'
        '<span><i class="fab5-swatch is-bear"></i>Bearish (&lt; −1.5)</span>'
        '<span><i class="fab5-swatch is-trigger"></i>50% Early Re-entry Trigger</span>'
        '<span><i class="fab5-dash" style="border-color:#94a3b8"></i>SPY 200d SMA</span>'
        '</div>'
        '<div class="fab5-canvas-box"><canvas id="fab5Chart" aria-label="SPY price with Fab Five regime bands"></canvas></div>'
        f'{subpanels_html}'
        f'{triggers_note}'
        '<p class="rates-note">Core Fab Five scores are evaluated on Friday closes (−5 to +5); the Bottom-Picker overlay monitors daily Credit Peak (&lt;20d SMA) + Breadth Thrust during Bearish regimes. JSON feed: <a href="data/fab5_latest.json">data/fab5_latest.json</a>.</p>'
        f'<script type="application/json" id="fab5-data">{chart_payload}</script>'
        '</figure>'
    )

    asof = (
        f'<p class="rates-asof">US session {esc(model["latestDate"])}. '
        f'Updated {esc(model["asOfHkt"])} · Sources: Yahoo Finance, '
        f'{esc(src["rates"])} ({esc(src["fredDgs10Date"])}), '
        f'{esc(src["credit"])} ({esc(src["fredCreditDate"])}), '
        f'{esc(src["sentiment"])} ({esc(src["aaiiDate"] or "—")}), '
        f'{esc(src["cnnFg"])} ({esc(src["cnnFgDate"] or "—")}), '
        f'{esc(src["funding"])} ({esc(src["sofrIorbDate"] or "—")}).</p>'
    )

    return asof + warn_html + banner + cards_html + chart_html


def splice_index(html_text: str, block: str) -> str:
    start = html_text.find(START_MARK)
    end = html_text.find(END_MARK)
    if start < 0 or end < start:
        raise RuntimeError(f"index.html is missing {START_MARK} / {END_MARK} markers")
    return f"{html_text[:start + len(START_MARK)]}\n{block}\n      {html_text[end:]}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate data/fab5_latest.json and render Fab Five panel")
    parser.add_argument("--json-only", action="store_true", help="Write data/fab5_latest.json without updating index.html")
    args = parser.parse_args()

    previous = load_previous()
    model = compute_model(previous)

    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(model, indent=2) + "\n", encoding="utf-8")

    h = model["headline"]
    print(
        f"Fab Five updated ({model['latestDate']}): "
        f"Score={h['score']:+d}/+5 ({h['regime']}) | "
        f"Overlay={h['bottomPickerState']} | Alloc={h['allocationLabel']} | "
        f"History={len(model['history'])} pts"
    )
    if model["warnings"]:
        for w in model["warnings"]:
            print(f"  WARN: {w}")

    if not args.json_only:
        rendered = render_html(model)
        current_html = INDEX_PATH.read_text(encoding="utf-8")
        updated_html = splice_index(current_html, rendered)
        INDEX_PATH.write_text(updated_html, encoding="utf-8")
        print(f"Spliced Fab Five panel into {INDEX_PATH}")


if __name__ == "__main__":
    main()
