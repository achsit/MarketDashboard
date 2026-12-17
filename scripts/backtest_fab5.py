#!/usr/bin/env python3
"""
Fab Five Proxy + Capitulation / Breadth-Thrust Bottom-Picking Backtest (2006-2026)

Two-layer architecture:
  Layer 1: Core Fab Five Proxy (-5 to +5)
    - Tape     (40%, -2 to +2): SPY 50/200d SMA trend + 11 SPDR Sector ETF breadth & RSP/SPY
    - Sentiment(20%, -1 to +1): Contrarian AAII Bull-Bear Spread + VIX/VIX3M term structure
    - Monetary (20%, -1 to +1): FRED 10Y yield (DGS10) + Credit Spread (BAA10Y / BAMLH0A0HYM2) vs 200d SMA
    - Combo    (20%, -1 to +1): SPY vs 10-month SMA + 12M return vs 3M T-Bill (^IRX)

  Layer 2: Capitulation / Breadth-Thrust Overlay (during Bearish regimes, score < -1.5)
    - Setup (Capitulation Watch): Bearish Fab Five + Sentiment == +1 + Credit Spread spike above 200d SMA
    - Early Re-entry (50% SPY):   Credit Spread < 20d SMA (Credit Peak) AND Breadth Thrust
                                  (RSP 10d > SPY 10d & SPY > 20d SMA, OR >= 80% sectors > 20d SMA)
    - Full Confirmation (100%):   Fab Five score crosses back >= confirm_threshold (-1.5)

Point-in-time discipline (zero lookahead bias):
  - Weekly AAII Survey (Thursday release):             shifted forward by +1 trading day
  - FRED DGS10 & BAA10Y (T+1 reporting lag):           shifted forward by +2 trading days
  - Signals evaluated on trading-day closes; trades execute on the next trading day's return.

Usage:
  python3 scripts/backtest_fab5.py
  python3 scripts/backtest_fab5.py --start 2006-07-01 --sensitivity
"""

from __future__ import annotations

import argparse
import io
import math
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd
import requests
import yfinance as yf

SECTOR_ETFS = [
    "XLB", "XLC", "XLE", "XLF", "XLI", "XLK",
    "XLP", "XLRE", "XLU", "XLV", "XLY",
]
CORE_TICKERS = ["SPY", "RSP", "^VIX", "^VIX3M", "^IRX"]
FRED_SERIES = {
    "DGS10": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10&cosd=2003-01-01",
    # FRED caps ICE BofA BAMLH0A0HYM2 public CSV to trailing 3 years;
    # BAA10Y (Moody's Baa Corporate Spread vs 10Y) provides full daily history since 1986.
    "HY_OAS": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAA10Y&cosd=2003-01-01",
    "SOFR": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=SOFR&cosd=2018-04-01",
    "IORB": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=IORB&cosd=2021-07-29",
}
AAII_XLS_URL = "https://www.aaii.com/files/surveys/sentiment.xls"
CNN_FG_CSV_URL = "https://raw.githubusercontent.com/whit3rabbit/fear-greed-data/main/fear-greed.csv"
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / ".backtest_cache"


@dataclass(frozen=True)
class ModelParams:
    # Core Fab Five thresholds
    breadth_bull: float = 0.60
    breadth_bear: float = 0.40
    aaii_spread_fear: float = -20.0     # AAII Bull-Bear Spread < -20 pp -> contrarian +1
    aaii_spread_greed: float = 25.0     # AAII Bull-Bear Spread > +25 pp -> contrarian -1 (with low VIX ratio)
    vix_ratio_fear: float = 1.05        # VIX / VIX3M > 1.05 (backwardation) -> contrarian +1
    vix_ratio_greed: float = 0.85       # VIX / VIX3M < 0.85 (complacency)
    vix_fallback_fear: float = 28.0     # Used only pre-Jul 2006 before ^VIX3M existed
    cnn_fg_fear: float = 25.0           # CNN Fear & Greed <= 25 -> contrarian +1
    cnn_fg_greed: float = 75.0          # CNN Fear & Greed >= 75 -> participates in 2-of-3 greed -1
    use_cnn_fg: bool = True
    hy_stress_mult: float = 1.15        # Credit spread > 1.15 * 200d SMA -> credit stress
    sofr_iorb_stress_bps: float = 5.0   # 5d SMA of SOFR - IORB > +5 bps -> funding stress
    sofr_iorb_sma_days: int = 5
    use_sofr_iorb: bool = True
    bear_threshold: float = -1.5
    bull_threshold: float = 1.5

    # Bottom-Picking Overlay thresholds
    cap_hy_mult: float = 1.15           # Credit spread spike for Capitulation Watch
    cap_watch_days: int = 60            # Trading days Capitulation Watch stays armed
    hy_peak_sma: int = 20               # Credit spread < 20d SMA = Credit Peak
    thrust_lookback: int = 10           # RSP vs SPY relative return window
    thrust_sma: int = 20                # SPY / sector short-term reclaim SMA
    thrust_sector_pct: float = 0.80     # >= 80% sectors above 20d SMA
    early_weight: float = 0.50          # 50% SPY on early re-entry trigger
    confirm_threshold: float = -1.5     # Scale back to 100% when Fab5 >= confirm_threshold
    eval_weekly_friday: bool = True     # Evaluate core Fab Five on Friday closes (NDR style)
    overlay_daily: bool = True          # Evaluate bottom-picking trigger daily


# ---------------------------------------------------------------------------
# Data Fetching (with local cache for fast sensitivity sweeps)
# ---------------------------------------------------------------------------

def fetch_yf_prices(start: str = "2003-01-01", use_cache: bool = True) -> pd.DataFrame:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / "yf_close.csv"
    if use_cache and cache_file.exists():
        df = pd.read_csv(cache_file, index_col=0, parse_dates=True)
        if len(df) > 1000:
            return df

    tickers = CORE_TICKERS + SECTOR_ETFS
    raw = yf.download(
        tickers,
        start=start,
        auto_adjust=True,
        progress=False,
        threads=True,
    )
    if isinstance(raw.columns, pd.MultiIndex):
        close = raw["Close"].copy()
    else:
        close = raw[["Close"]].copy()
    close.index = pd.to_datetime(close.index).tz_localize(None)
    close = close.sort_index()
    close.to_csv(cache_file)
    return close


def fetch_fred_series(name: str, url: str, use_cache: bool = True) -> pd.Series:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"fred_{name}.csv"
    if use_cache and cache_file.exists():
        df = pd.read_csv(cache_file)
        if len(df) > 1000:
            date_col, val_col = df.columns[0], df.columns[1]
            df[date_col] = pd.to_datetime(df[date_col])
            df[val_col] = pd.to_numeric(df[val_col], errors="coerce")
            s = df.set_index(date_col)[val_col].dropna().sort_index()
            s.name = name
            return s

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
    df[date_col] = pd.to_datetime(df[date_col])
    df[val_col] = pd.to_numeric(df[val_col], errors="coerce")
    s = df.set_index(date_col)[val_col].dropna().sort_index()
    s.name = name
    s.to_frame().to_csv(cache_file)
    return s


def parse_aaii_xls(xls_path: Path) -> pd.DataFrame:
    """Parse AAII sentiment.xls -> DataFrame indexed by date with bullish/neutral/bearish/spread in pct pts."""
    import xlrd

    wb = xlrd.open_workbook(str(xls_path))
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
        # Convert decimals (0.415) to percentage points (41.5)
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
    return df


def fetch_aaii(aaii_file: Optional[str] = None, use_cache: bool = True) -> Tuple[pd.DataFrame, str]:
    """
    Loads AAII Investor Sentiment Survey (1987-present).
    Uses official AAII sentiment.xls via curl (or local file if provided).
    """
    if aaii_file:
        p = Path(aaii_file)
        df = parse_aaii_xls(p)
        return df, f"local file ({p.name}: {df.index.min().date()} to {df.index.max().date()}, {len(df)} wks)"

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    xls_path = CACHE_DIR / "aaii_sentiment.xls"
    if not (use_cache and xls_path.exists() and xls_path.stat().st_size > 100_000):
        subprocess.run(
            [
                "curl", "-sS", "-L", "--fail", "--max-time", "25",
                "-A", BROWSER_UA,
                "-H", "Accept: application/vnd.ms-excel,*/*",
                AAII_XLS_URL,
                "-o", str(xls_path),
            ],
            check=True,
        )
    df = parse_aaii_xls(xls_path)
    return df, f"AAII official sentiment.xls ({df.index.min().date()} to {df.index.max().date()}, {len(df)} wks)"


def fetch_cnn_fg(use_cache: bool = True) -> pd.Series:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / "cnn_fg.csv"
    if use_cache and cache_file.exists():
        df = pd.read_csv(cache_file)
        if len(df) > 500:
            df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
            df["Fear Greed"] = pd.to_numeric(df["Fear Greed"], errors="coerce")
            s = df.dropna(subset=["Date", "Fear Greed"]).set_index("Date")["Fear Greed"].sort_index()
            s.name = "cnn_fg"
            return s

    r = requests.get(CNN_FG_CSV_URL, headers={"User-Agent": BROWSER_UA}, timeout=30)
    r.raise_for_status()
    cache_file.write_text(r.text, encoding="utf-8")
    df = pd.read_csv(io.StringIO(r.text))
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    df["Fear Greed"] = pd.to_numeric(df["Fear Greed"], errors="coerce")
    s = df.dropna(subset=["Date", "Fear Greed"]).set_index("Date")["Fear Greed"].sort_index()
    s.name = "cnn_fg"
    return s


# ---------------------------------------------------------------------------
# Feature Engineering with Strict Point-in-Time Alignment
# ---------------------------------------------------------------------------

def build_dataset(
    prices: pd.DataFrame,
    dgs10: pd.Series,
    hy_oas: pd.Series,
    aaii: pd.DataFrame,
    cnn_fg: Optional[pd.Series] = None,
    sofr: Optional[pd.Series] = None,
    iorb: Optional[pd.Series] = None,
) -> pd.DataFrame:
    """
    Aligns all inputs to SPY trading days with strict publication lags:
      - FRED DGS10, BAA10Y, SOFR, IORB: shifted forward +2 trading days (T+1 release + safety buffer)
      - Weekly AAII Survey & CNN F&G:   shifted +1 trading day, forward-filled
    """
    idx = prices["SPY"].dropna().index
    df = pd.DataFrame(index=idx)

    df["SPY"] = prices["SPY"].reindex(idx)
    df["RSP"] = prices["RSP"].reindex(idx)
    df["VIX"] = prices["^VIX"].reindex(idx).ffill()
    df["VIX3M"] = prices["^VIX3M"].reindex(idx).ffill()
    df["IRX"] = prices["^IRX"].reindex(idx).ffill()

    df["spy_ret"] = df["SPY"].pct_change().fillna(0.0)
    df["tbill_ret"] = (df["IRX"].clip(lower=0.0) / 100.0) / 252.0

    # --- Tape raw features ---
    df["spy_sma20"] = df["SPY"].rolling(20).mean()
    df["spy_sma50"] = df["SPY"].rolling(50).mean()
    df["spy_sma200"] = df["SPY"].rolling(200).mean()

    sec = prices[[c for c in SECTOR_ETFS if c in prices.columns]].reindex(idx)
    sec_sma200 = sec.rolling(200).mean()
    sec_sma20 = sec.rolling(20).mean()
    above_200 = (sec > sec_sma200).where(sec_sma200.notna())
    above_20 = (sec > sec_sma20).where(sec_sma20.notna())
    df["sec_pct_200"] = above_200.mean(axis=1)
    df["sec_pct_20"] = above_20.mean(axis=1)

    df["rsp_spy"] = df["RSP"] / df["SPY"]
    df["rsp_spy_sma200"] = df["rsp_spy"].rolling(200).mean()

    # --- Sentiment raw features (AAII + VIX/VIX3M + CNN Fear & Greed) ---
    df["vix_ratio"] = df["VIX"] / df["VIX3M"]
    if len(aaii) > 0:
        for col in ("aaii_bull", "aaii_bear", "aaii_spread"):
            aligned = aaii[col].reindex(idx.union(aaii.index)).sort_index().ffill().reindex(idx)
            df[col] = aligned.shift(1)
    else:
        df["aaii_bull"] = np.nan
        df["aaii_bear"] = np.nan
        df["aaii_spread"] = np.nan

    if cnn_fg is not None and len(cnn_fg) > 0:
        fg_aligned = cnn_fg.reindex(idx.union(cnn_fg.index)).sort_index().ffill().reindex(idx)
        df["cnn_fg"] = fg_aligned.shift(1)
    else:
        df["cnn_fg"] = np.nan

    # --- Monetary raw features (FRED shifted +2 trading days for T+1 lag) ---
    dgs10_aligned = dgs10.reindex(idx.union(dgs10.index)).sort_index().ffill().reindex(idx)
    hy_aligned = hy_oas.reindex(idx.union(hy_oas.index)).sort_index().ffill().reindex(idx)
    df["DGS10"] = dgs10_aligned.shift(2)
    df["HY_OAS"] = hy_aligned.shift(2)
    df["DGS10_sma200"] = df["DGS10"].rolling(200).mean()
    df["HY_sma200"] = df["HY_OAS"].rolling(200).mean()
    df["HY_sma20"] = df["HY_OAS"].rolling(20).mean()

    if sofr is not None and iorb is not None and len(sofr) > 0 and len(iorb) > 0:
        sofr_aligned = sofr.reindex(idx.union(sofr.index)).sort_index().ffill().reindex(idx)
        iorb_aligned = iorb.reindex(idx.union(iorb.index)).sort_index().ffill().reindex(idx)
        df["SOFR"] = sofr_aligned.shift(2)
        df["IORB"] = iorb_aligned.shift(2)
        df["sofr_iorb_bps"] = (df["SOFR"] - df["IORB"]) * 100.0
    else:
        df["SOFR"] = df["IORB"] = df["sofr_iorb_bps"] = np.nan

    # --- Combo raw features ---
    df["spy_sma10m"] = df["SPY"].rolling(210).mean()
    df["spy_12m_ret"] = df["SPY"].pct_change(252)
    df["tbill_ann"] = df["IRX"].clip(lower=0.0) / 100.0

    # Mark last trading day of each week (Friday, or Thursday before Good Friday)
    iso = df.index.isocalendar()
    week_id = iso.year.astype(str) + "-" + iso.week.astype(str).str.zfill(2)
    df["is_week_end"] = (week_id != week_id.shift(-1)).values

    return df


# ---------------------------------------------------------------------------
# Fab Five Scoring + Bottom-Picking State Machine
# ---------------------------------------------------------------------------

def compute_signals(df: pd.DataFrame, params: ModelParams) -> pd.DataFrame:
    out = df.copy()

    # 1. Tape (40%, -2 to +2) = Trend (-1, 0, +1) + Breadth (-1, 0, +1)
    trend_bull = (out["SPY"] > out["spy_sma200"]) & (out["spy_sma50"] > out["spy_sma200"])
    trend_bear = (out["SPY"] < out["spy_sma200"]) & (out["spy_sma50"] < out["spy_sma200"])
    tape_trend = np.where(trend_bull, 1.0, np.where(trend_bear, -1.0, 0.0))

    breadth_bull = (out["sec_pct_200"] >= params.breadth_bull) | (
        (out["sec_pct_200"] >= 0.50) & (out["rsp_spy"] > out["rsp_spy_sma200"])
    )
    breadth_bear = (out["sec_pct_200"] <= params.breadth_bear) | (
        (out["sec_pct_200"] < 0.50) & (out["rsp_spy"] < out["rsp_spy_sma200"])
    )
    tape_breadth = np.where(breadth_bull, 1.0, np.where(breadth_bear, -1.0, 0.0))
    out["score_tape"] = tape_trend + tape_breadth

    # 2. Sentiment (20%, -1 to +1, contrarian): AAII + VIX/VIX3M + CNN Fear & Greed
    has_vix3m = out["vix_ratio"].notna()
    has_aaii = out["aaii_spread"].notna()
    has_cnn = out["cnn_fg"].notna() if params.use_cnn_fg else pd.Series(False, index=out.index)

    vix_fear = np.where(has_vix3m, out["vix_ratio"] > params.vix_ratio_fear, out["VIX"] > params.vix_fallback_fear)
    aaii_fear = np.where(has_aaii, out["aaii_spread"] < params.aaii_spread_fear, False)
    cnn_fear = np.where(has_cnn, out["cnn_fg"] <= params.cnn_fg_fear, False)
    sent_bull = vix_fear | aaii_fear | cnn_fear

    vix_greed = np.where(has_vix3m, out["vix_ratio"] < params.vix_ratio_greed, out["VIX"] < 13.0)
    aaii_greed = np.where(has_aaii, out["aaii_spread"] > params.aaii_spread_greed, True)
    cnn_greed = np.where(has_cnn, out["cnn_fg"] >= params.cnn_fg_greed, False)
    greed_votes = vix_greed.astype(int) + aaii_greed.astype(int) + cnn_greed.astype(int)
    sent_bear = greed_votes >= 2

    out["score_sentiment"] = np.where(sent_bull, 1.0, np.where(sent_bear, -1.0, 0.0))

    # 3. Monetary (20%, -1 to +1): Credit + 10Y Yield + SOFR-IORB funding stress
    hy_tight = out["HY_OAS"] < out["HY_sma200"]
    hy_stress = out["HY_OAS"] > (out["HY_sma200"] * params.hy_stress_mult)
    hy_above = out["HY_OAS"] > out["HY_sma200"]
    rate_friendly = out["DGS10"] <= out["DGS10_sma200"]

    if params.use_sofr_iorb:
        sofr_sma = out["sofr_iorb_bps"].rolling(params.sofr_iorb_sma_days).mean()
        funding_stress = sofr_sma.notna() & (sofr_sma > params.sofr_iorb_stress_bps)
        funding_ok = sofr_sma.isna() | (sofr_sma <= params.sofr_iorb_stress_bps)
    else:
        funding_stress = pd.Series(False, index=out.index)
        funding_ok = pd.Series(True, index=out.index)

    mon_bull = hy_tight & rate_friendly & funding_ok
    mon_bear = hy_stress | funding_stress | (hy_above & (~rate_friendly))
    out["score_monetary"] = np.where(mon_bear, -1.0, np.where(mon_bull, 1.0, 0.0))

    # 4. Combo (20%, -1 to +1)
    combo_bull = (out["SPY"] > out["spy_sma10m"]) & (out["spy_12m_ret"] > out["tbill_ann"])
    combo_bear = (out["SPY"] < out["spy_sma10m"]) & (out["spy_12m_ret"] < out["tbill_ann"])
    out["score_combo"] = np.where(combo_bull, 1.0, np.where(combo_bear, -1.0, 0.0))

    # Total Composite Score (-5 to +5)
    out["fab5_daily"] = (
        out["score_tape"]
        + out["score_sentiment"]
        + out["score_monetary"]
        + out["score_combo"]
    )

    if params.eval_weekly_friday:
        weekly_score = out["fab5_daily"].where(out["is_week_end"]).ffill()
        out["fab5_score"] = weekly_score.fillna(out["fab5_daily"])
    else:
        out["fab5_score"] = out["fab5_daily"]

    # Bottom-picking raw conditions
    hy_sma_peak = out["HY_OAS"].rolling(params.hy_peak_sma).mean()
    spy_sma_reclaim = out["SPY"].rolling(params.thrust_sma).mean()
    rsp_rel = out["RSP"].pct_change(params.thrust_lookback) > out["SPY"].pct_change(params.thrust_lookback)

    cap_setup = (
        (out["fab5_score"] < params.bear_threshold)
        & (out["score_sentiment"] >= 1.0)
        & (out["HY_OAS"] > out["HY_sma200"] * params.cap_hy_mult)
    )
    credit_peak = out["HY_OAS"] < hy_sma_peak
    breadth_thrust = (rsp_rel & (out["SPY"] > spy_sma_reclaim)) | (
        out["sec_pct_20"] >= params.thrust_sector_pct
    )

    out["cap_setup"] = cap_setup
    out["credit_peak"] = credit_peak
    out["breadth_thrust"] = breadth_thrust

    n = len(out)
    w_a = np.zeros(n)
    w_b = np.zeros(n)
    w_c = np.zeros(n)
    bp_state = np.empty(n, dtype=object)

    scores = out["fab5_score"].values
    cap_arr = cap_setup.values
    cp_arr = credit_peak.values
    bt_arr = breadth_thrust.values
    week_end_arr = out["is_week_end"].values

    watch_ttl = 0
    early_active = False

    for i in range(n):
        sc = scores[i]
        if np.isnan(sc):
            w_a[i] = w_b[i] = w_c[i] = 1.0
            bp_state[i] = "INACTIVE"
            continue

        w_a[i] = 1.0 if sc >= params.bear_threshold else 0.0

        if sc >= params.bull_threshold:
            w_b[i] = 1.0
        elif sc >= params.bear_threshold:
            w_b[i] = 0.5
        else:
            w_b[i] = 0.0

        if sc >= params.confirm_threshold:
            w_c[i] = 1.0
            watch_ttl = 0
            early_active = False
            bp_state[i] = "INACTIVE"
        else:
            if sc < params.bear_threshold:
                if cap_arr[i]:
                    watch_ttl = params.cap_watch_days
                elif watch_ttl > 0:
                    watch_ttl -= 1

                can_check = params.overlay_daily or week_end_arr[i]
                if not early_active and watch_ttl > 0 and can_check and cp_arr[i] and bt_arr[i]:
                    early_active = True

                if early_active:
                    w_c[i] = params.early_weight
                    bp_state[i] = "RE-ENTRY TRIGGERED"
                elif watch_ttl > 0:
                    w_c[i] = 0.0
                    bp_state[i] = "CAPITULATION WATCH"
                else:
                    w_c[i] = 0.0
                    bp_state[i] = "INACTIVE"
            else:
                w_c[i] = params.early_weight if early_active else 1.0
                bp_state[i] = "RE-ENTRY TRIGGERED" if early_active else "INACTIVE"

    out["w_bh"] = 1.0
    out["w_a"] = w_a
    out["w_b"] = w_b
    out["w_c"] = w_c
    out["bp_state"] = bp_state
    return out


# ---------------------------------------------------------------------------
# Performance Evaluation & Crash Re-entry Analysis
# ---------------------------------------------------------------------------

def evaluate_strategy(df: pd.DataFrame, weight_col: str, cost_bps: float = 5.0) -> Dict[str, float]:
    w = df[weight_col].shift(1).fillna(1.0)
    turnover = w.diff().abs().fillna(0.0)
    port_ret = w * df["spy_ret"] + (1.0 - w) * df["tbill_ret"] - turnover * (cost_bps / 10000.0)
    equity = (1.0 + port_ret).cumprod()

    years = len(port_ret) / 252.0
    cagr = equity.iloc[-1] ** (1.0 / years) - 1.0

    peak = equity.cummax()
    max_dd = (equity / peak - 1.0).min()

    excess = port_ret - df["tbill_ret"]
    vol = port_ret.std() * math.sqrt(252.0)
    sharpe = (excess.mean() / port_ret.std() * math.sqrt(252.0)) if port_ret.std() > 0 else 0.0
    calmar = (cagr / abs(max_dd)) if max_dd < 0 else 0.0

    return {
        "cagr": cagr * 100.0,
        "vol": vol * 100.0,
        "max_dd": max_dd * 100.0,
        "sharpe": sharpe,
        "calmar": calmar,
        "pct_in_mkt": w.mean() * 100.0,
        "round_trips": turnover.sum() / 2.0,
        "final_val": equity.iloc[-1],
    }


def analyze_crash_reentry(df: pd.DataFrame, weight_col: str) -> Dict[str, str]:
    crashes = {
        "2008-09": ("2008-01-01", "2009-12-31"),
        "2011":    ("2011-05-01", "2012-06-30"),
        "2018":    ("2018-09-01", "2019-06-30"),
        "2020":    ("2020-02-01", "2020-10-31"),
        "2022":    ("2022-01-01", "2023-08-31"),
    }
    results = {}
    for label, (s, e) in crashes.items():
        sub = df.loc[s:e]
        if sub.empty:
            results[label] = "N/A"
            continue
        low_date = sub["SPY"].idxmin()
        low_price = sub.loc[low_date, "SPY"]

        pre_low = sub.loc[:low_date]
        if pre_low[weight_col].tail(20).min() >= 0.99:
            results[label] = "Stayed 100%"
            continue

        post_low = sub.loc[low_date:]
        early_dates = post_low.index[post_low[weight_col] >= 0.49]
        full_dates = post_low.index[post_low[weight_col] >= 0.99]

        parts = []
        if len(early_dates) > 0:
            d50 = early_dates[0]
            lag50 = (sub.loc[d50, "SPY"] / low_price - 1.0) * 100.0
            parts.append(f"50%@+{lag50:.1f}%({d50.strftime('%Y-%m-%d')})")
        if len(full_dates) > 0:
            d100 = full_dates[0]
            lag100 = (sub.loc[d100, "SPY"] / low_price - 1.0) * 100.0
            if not parts or d100 != early_dates[0]:
                parts.append(f"100%@+{lag100:.1f}%({d100.strftime('%Y-%m-%d')})")
            else:
                parts = [f"100%@+{lag100:.1f}%({d100.strftime('%Y-%m-%d')})"]
        results[label] = " -> ".join(parts) if parts else "Did not re-enter"
    return results


def run_sensitivity_sweep(df_raw: pd.DataFrame, start: str) -> pd.DataFrame:
    base = ModelParams()
    configs = [
        ("New Baseline (CNN<=25, SOFR>5bp)", base),
        ("Orig Variant C (no CNN/SOFR)", replace(base, use_cnn_fg=False, use_sofr_iorb=False)),
        ("CNN F&G only (no SOFR)", replace(base, use_sofr_iorb=False)),
        ("SOFR-IORB only (no CNN)", replace(base, use_cnn_fg=False)),
        ("CNN F&G Fear <= 20", replace(base, cnn_fg_fear=20.0)),
        ("CNN F&G Fear <= 30", replace(base, cnn_fg_fear=30.0)),
        ("SOFR-IORB 5d > +8bp", replace(base, sofr_iorb_stress_bps=8.0)),
        ("SOFR-IORB 5d > +10bp", replace(base, sofr_iorb_stress_bps=10.0)),
        ("AAII Fear < -15", replace(base, aaii_spread_fear=-15.0)),
        ("AAII Fear < -25", replace(base, aaii_spread_fear=-25.0)),
        ("Breadth 55%/45%", replace(base, breadth_bull=0.55, breadth_bear=0.45)),
        ("Breadth 65%/35%", replace(base, breadth_bull=0.65, breadth_bear=0.35)),
        ("VIX/VIX3M > 1.00", replace(base, vix_ratio_fear=1.00)),
        ("VIX/VIX3M > 1.10", replace(base, vix_ratio_fear=1.10)),
        ("HY Spike 1.10x", replace(base, cap_hy_mult=1.10, hy_stress_mult=1.10)),
        ("HY Spike 1.20x", replace(base, cap_hy_mult=1.20, hy_stress_mult=1.20)),
        ("Confirm @ +1.5 (NDR)", replace(base, confirm_threshold=1.5)),
    ]
    rows = []
    for name, p in configs:
        sig = compute_signals(df_raw, p).loc[start:]
        m_a = evaluate_strategy(sig, "w_a")
        m_c = evaluate_strategy(sig, "w_c")
        rows.append({
            "Config": name,
            "VarA_CAGR": m_a["cagr"],
            "VarC_CAGR": m_c["cagr"],
            "Delta_CAGR": m_c["cagr"] - m_a["cagr"],
            "VarC_MaxDD": m_c["max_dd"],
            "VarC_Sharpe": m_c["sharpe"],
            "VarC_Calmar": m_c["calmar"],
            "VarC_RT": m_c["round_trips"],
        })
    return pd.DataFrame(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="Fab Five Proxy (AAII + CNN F&G + SOFR-IORB) + Bottom-Picking Backtest")
    parser.add_argument("--start", default="2006-07-01", help="Backtest start date (YYYY-MM-DD)")
    parser.add_argument("--aaii-file", default=None, help="Optional local AAII sentiment.xls")
    parser.add_argument("--no-cache", action="store_true", help="Force fresh download of all data")
    parser.add_argument("--sensitivity", action="store_true", help="Run parameter sensitivity sweep")
    parser.add_argument("--cost-bps", type=float, default=5.0, help="One-way transaction cost in bps")
    args = parser.parse_args()

    use_cache = not args.no_cache
    print("Fetching market data (yfinance, FRED, AAII, CNN F&G)...")
    prices = fetch_yf_prices(start="2003-01-01", use_cache=use_cache)
    dgs10 = fetch_fred_series("DGS10", FRED_SERIES["DGS10"], use_cache=use_cache)
    hy_oas = fetch_fred_series("HY_OAS", FRED_SERIES["HY_OAS"], use_cache=use_cache)
    aaii, aaii_note = fetch_aaii(args.aaii_file, use_cache=use_cache)
    cnn_fg = fetch_cnn_fg(use_cache=use_cache)
    try:
        sofr = fetch_fred_series("SOFR", FRED_SERIES["SOFR"], use_cache=use_cache)
        iorb = fetch_fred_series("IORB", FRED_SERIES["IORB"], use_cache=use_cache)
    except Exception:
        import json as _json
        rdata = _json.loads((Path(__file__).resolve().parent.parent / "data" / "rates.json").read_text(encoding="utf-8"))
        sofr = pd.Series(
            [p["value"] for p in rdata["series"]["fredSofr"]["points"]],
            index=pd.to_datetime([p["date"] for p in rdata["series"]["fredSofr"]["points"]]),
            name="SOFR",
        )
        iorb = pd.Series(
            [p["value"] for p in rdata["series"]["fredIorb"]["points"]],
            index=pd.to_datetime([p["date"] for p in rdata["series"]["fredIorb"]["points"]]),
            name="IORB",
        )

    df_raw = build_dataset(prices, dgs10, hy_oas, aaii, cnn_fg=cnn_fg, sofr=sofr, iorb=iorb)
    params = ModelParams()
    sig_full = compute_signals(df_raw, params)
    sig = sig_full.loc[args.start:].dropna(subset=["SPY", "fab5_score"])

    print(f"\nBacktest Window: {sig.index.min().date()} to {sig.index.max().date()} ({len(sig)} trading days)")
    print(f"AAII Source:     {aaii_note}")
    print(f"CNN F&G Start:   {sig['cnn_fg'].first_valid_index().date() if sig['cnn_fg'].notna().any() else 'N/A'}")
    print(f"SOFR-IORB Start: {sig['sofr_iorb_bps'].first_valid_index().date() if sig['sofr_iorb_bps'].notna().any() else 'N/A'}")
    print(f"VIX3M Start:     {sig['VIX3M'].first_valid_index().date() if sig['VIX3M'].notna().any() else 'N/A'}")
    print(f"FRED Lag:        +2 trading days | AAII/CNN Lag: +1 trading day | Execution: Next-day close ({args.cost_bps:.0f} bps cost)")

    variants = [
        ("Baseline: B&H SPY", "w_bh"),
        ("Variant A: Pure Fab Five (>=-1.5)", "w_a"),
        ("Variant B: Tiered (100/50/0%)", "w_b"),
        ("Variant C: Fab5 + Bottom-Picker", "w_c"),
    ]
    print("\n" + "=" * 96)
    print(f"{'Strategy':<35} {'CAGR':>7} {'Vol':>7} {'MaxDD':>8} {'Sharpe':>7} {'Calmar':>7} {'InMkt':>7} {'Trades':>7}")
    print("-" * 96)
    for name, col in variants:
        m = evaluate_strategy(sig, col, cost_bps=args.cost_bps)
        print(
            f"{name:<35} {m['cagr']:>6.2f}% {m['vol']:>6.2f}% {m['max_dd']:>7.2f}% "
            f"{m['sharpe']:>7.2f} {m['calmar']:>7.2f} {m['pct_in_mkt']:>6.1f}% {m['round_trips']:>7.1f}"
        )
    print("=" * 96)

    print("\nMajor Crash Re-entry Lag (% off exact SPY closing low):")
    print("-" * 96)
    for name, col in variants[1:]:
        re_map = analyze_crash_reentry(sig, col)
        print(f"\n  {name}")
        for crash, desc in re_map.items():
            print(f"    {crash:<8}: {desc}")

    triggers = sig[(sig["bp_state"] == "RE-ENTRY TRIGGERED") & (sig["bp_state"].shift(1) != "RE-ENTRY TRIGGERED")]
    print(f"\nVariant C Early Re-entry Triggers ({len(triggers)} total):")
    for dt, row in triggers.iterrows():
        print(
            f"  {dt.date()} | SPY={row['SPY']:.2f} | Fab5={row['fab5_score']:+.0f} "
            f"| AAII_Sprd={row['aaii_spread']:+.1f}pp | Credit={row['HY_OAS']:.2f}% (20d={row['HY_sma20']:.2f}%) "
            f"| Sec>20d={row['sec_pct_20']*100:.0f}% | VIX/VIX3M={row['vix_ratio']:.2f}"
        )

    last = sig.iloc[-1]
    print(f"\nLatest Reading ({sig.index[-1].date()}):")
    print(
        f"  Fab5 Score: {last['fab5_score']:+.0f}/+5 "
        f"(Tape={last['score_tape']:+.0f}, Sent={last['score_sentiment']:+.0f}, "
        f"Mon={last['score_monetary']:+.0f}, Combo={last['score_combo']:+.0f}) | "
        f"AAII Spread={last['aaii_spread']:+.1f}pp | Overlay={last['bp_state']}"
    )

    if args.sensitivity:
        print("\n" + "=" * 96)
        print("Parameter Sensitivity Sweep (Variant C vs Variant A):")
        print("-" * 96)
        sens = run_sensitivity_sweep(df_raw, args.start)
        print(sens.to_string(index=False, float_format=lambda x: f"{x:.2f}"))


if __name__ == "__main__":
    main()
