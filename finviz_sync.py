"""
Fetch stocks from a FinViz screener URL and store them in SQLite.
Skips fetch if screener data is already fresh (1-day TTL).

Usage:
  - With params: --screener "name" --url "https://finviz.com/screener.ashx?..."
  - Without params: reads finviz_config.json (array of {screener, url})
  - URL value parameters only supports the following table types:
    - 111 Overview
    - 121 (Valuation)
    - 131 (Ownership)
    - 141 (Performance)
    - 152 (Custom)
    - 161 (Financial)
    - 171 (Technical)
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime
from finviz_db import ScreenerCache
from finviz.screener import Screener
import finviz
import yfinance as yf

CONFIG_FILE = "finviz_config.json"


def _should_skip_row(row, clean):
    """If clean is True, return True for rows to exclude (Asset Management, Funds, REITs, China)."""
    if not clean:
        return False
    industry = (row.get("Industry") or "").strip()
    country = (row.get("Country") or "").strip()
    # Exclude Asset Management
    if "Asset Management" in industry:
        return True
    # Exclude Funds (Closed-End Fund, etc.)
    if "Fund" in industry:
        return True
    # Exclude ALL REITs
    if "REIT" in industry:
        return True
    # Exclude China as per default skill behavior
    if country == "China":
        return True
    return False


def _sync_one(cache, screener_name, url, force_refresh, clean=True):
    """Sync one screener. Returns 0 on success, 1 on error."""
    if not force_refresh and cache.is_fresh(screener_name):
        tickers = cache.get_tickers(screener_name)
        if tickers is not None:
            print(f"Screener '{screener_name}' is current ({len(tickers)} tickers). Use --force-refresh to update.")
            return 0

    try:
        stock_list = Screener.init_from_url(url)
    except Exception as e:
        print(f"Error loading FinViz screener '{screener_name}': {e}", file=sys.stderr)
        return 1

    tickers = []
    for row in stock_list.data:
        # FinViz returns single-letter aliases in "Ticker"; use "Company" for actual tickers
        t = row.get("Company") if isinstance(row, dict) else None
        if t and str(t).strip():
            tickers.append(str(t).strip())

    if not tickers:
        print(f"No tickers returned from FinViz for '{screener_name}'.", file=sys.stderr)
        return 1

    # Enrich each ticker with get_stock(): Company, Sector, Industry, Country, P/E, Market Cap
    rows = []
    for t in tickers:
        try:
            info = finviz.get_stock(t)
            if info is None:
                info = {}
            pe_val = info.get("P/E") or info.get("PE")
            cap_val = info.get("Market Cap") or info.get("MarketCap")
            # Fetch P/S ratio
            ps_val = None
            try:
                ps_val = info.get("P/S") or info.get("PS")
            except Exception:
                pass
            ps_str = str(ps_val) if ps_val is not None else None

            # Fetch quarterly revenue from yfinance
            q1_rev, q2_rev, q3_rev = None, None, None
            try:
                t_yf = yf.Ticker(t)
                income = t_yf.income_stmt
                if income is not None and not income.empty:
                    rev_row = income.loc['Total Revenue']
                    rev_vals = [v for v in rev_row.values if v is not None and v > 0]
                    if len(rev_vals) >= 3:
                        q3_rev = str(round(rev_vals[-3], 2))  # oldest of 3
                        q2_rev = str(round(rev_vals[-2], 2))
                        q1_rev = str(round(rev_vals[-1], 2))  # most recent
            except Exception:
                pass

            rows.append({
                "ticker": t,
                "Company": info.get("Company"),
                "Sector": info.get("Sector"),
                "Industry": info.get("Industry"),
                "Country": info.get("Country"),
                "PE": str(pe_val) if pe_val is not None else None,
                "MarketCap": str(cap_val) if cap_val is not None else None,
                "PS": ps_str,
                "Q1_Revenue": q1_rev,
                "Q2_Revenue": q2_rev,
                "Q3_Revenue": q3_rev,
            })
        except Exception as e:
            print(f"Warning: get_stock({t}) failed: {e}", file=sys.stderr)
            rows.append({
                "ticker": t,
                "Company": None,
                "Sector": None,
                "Industry": None,
                "Country": None,
                "PE": None,
                "MarketCap": None,
                "PS": None,
                "Q1_Revenue": None,
                "Q2_Revenue": None,
                "Q3_Revenue": None,
            })
        time.sleep(0.15)

    if clean:
        before = len(rows)
        rows = [r for r in rows if not _should_skip_row(r, clean)]
        skipped = before - len(rows)
        if skipped:
            print(f"Clean filter excluded {skipped} stocks (Asset Management, Closed-End Fund, REIT - Office, China).")

    # Deduplicate rows by ticker
    seen_tickers = set()
    deduped_rows = []
    for r in rows:
        t = r.get("ticker")
        if t not in seen_tickers:
            deduped_rows.append(r)
            seen_tickers.add(t)
    rows = deduped_rows

    cache.store(screener_name, rows)
    print(f"Stored {len(rows)} tickers for screener '{screener_name}'.")
    return 0


def _load_config():
    """Load screener list from finviz_config.json. Returns list of (screener, url) or None."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), CONFIG_FILE)
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            data = json.load(f)
    except (json.JSONDecodeError, IOError) as e:
        print(f"Error reading {CONFIG_FILE}: {e}", file=sys.stderr)
        return None
    if not isinstance(data, list) or not data:
        return None
    result = []
    for node in data:
        name = node.get("screener")
        url = node.get("url")
        if name and url:
            result.append((name, url))
    return result if result else None


def main():
    parser = argparse.ArgumentParser(
        description="Sync FinViz screener results to local DB (1-day TTL)."
    )
    parser.add_argument("--screener", type=str, help="Screener label (e.g. 'refined 50D drop')")
    parser.add_argument("--url", type=str, help="FinViz screener URL (e.g. from finviz.com)")
    parser.add_argument("--force-refresh", action="store_true", help="Fetch from FinViz even if cache is fresh")
    parser.add_argument(
        "--clean",
        type=str,
        default="true",
        choices=("true", "false"),
        help="Exclude Asset Management, Closed-End Fund, REIT - Office, China (default: true). Use --clean true to enable.",
    )
    args = parser.parse_args()
    clean = args.clean.lower() == "true"

    screeners = []
    if args.screener and args.url:
        screeners = [(args.screener, args.url)]
    else:
        config = _load_config()
        if config:
            screeners = config
        else:
            print(
                "No screener specified. Either pass --screener and --url, "
                f"or create {CONFIG_FILE} with an array of {{'screener': 'name', 'url': 'https://...'}} nodes.",
                file=sys.stderr,
            )
            return 1

    cache = ScreenerCache()
    failed = 0
    for screener_name, url in screeners:
        if _sync_one(cache, screener_name, url, args.force_refresh, clean=clean) != 0:
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
