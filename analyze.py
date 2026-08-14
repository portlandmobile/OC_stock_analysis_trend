import argparse
from datetime import date
from sec_api import SECClient
from formulas import FormulaEngine

TAGS_MAP = {
    'cash': ['CashAndCashEquivalentsAtCarryingValue'],
    'investments': ['ShortTermInvestments'],
    'debt': ['LongTermDebt', 'LongTermDebtNoncurrent'],
    'liabilities': ['Liabilities'],
    'equity': ['StockholdersEquity'],
    'ocf': ['NetCashProvidedByUsedInOperatingActivities'],
    'capex': ['PaymentsToAcquirePropertyPlantAndEquipment'],
    'income': ['NetIncomeLoss'],
    'current_assets': ['AssetsCurrent'],
    'current_liabilities': ['LiabilitiesCurrent'],
    'oi': ['OperatingIncomeLoss'],
    'revenue': ['Revenues', 'RevenueFromContractWithCustomerExcludingAssessedTax', 'SalesRevenueNet'],
    'assets': ['Assets'],
    'interest': ['InterestExpense'],
}


def _fmt_meta(val):
    """Format metadata value for display; use N/A if missing."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return "N/A"
    return str(val).strip()


def run_analysis(client, ticker, args, metadata=None, ps=None, q_rev=None):
    """Run Buffett analysis for one ticker. metadata optional dict with Company, Industry, PE, MarketCap for display.
    ps: float, P/S ratio from FinViz
    q_rev: list of quarterly revenue values [q1, q2, q3] from yfinance
    """
    ticker = ticker.strip().upper()
    if not ticker:
        return False
    cik = client.resolve_ticker(ticker)
    if not cik:
        print(f"Error: Could not resolve ticker {ticker} to a CIK.")
        return False
    facts_data = client.get_companyfacts(cik, force_refresh=args.force_refresh)
    if not facts_data:
        print(f"Error: Could not retrieve SEC data for {ticker} (CIK: {cik}).")
        return False

    extracted = {}
    provenance = None
    provenance_periods = []
    for key, tags in TAGS_MAP.items():
        val, prov = client.extract_fact(facts_data, tags)
        extracted[key] = val
        if prov:
            provenance = prov
            period_end = prov.get("period_end")
            if period_end:
                provenance_periods.append(period_end)

    std_val, _ = client.extract_fact(facts_data, ['ShortTermBorrowings'])
    if std_val and extracted.get('debt'):
        extracted['debt'] += std_val
    elif std_val:
        extracted['debt'] = std_val

    history = {'NetIncomeLoss': client.extract_historical_facts(facts_data, 'NetIncomeLoss')}

    # Add PS and quarterly revenue to facts for scoring
    if ps is not None and ps != '-':
        try:
            extracted['ps'] = float(ps)
        except (ValueError, TypeError):
            pass
    if q_rev and len(q_rev) >= 3:
        extracted['revenue_q'] = [float(r) for r in q_rev if r is not None and r != '-']

    engine = FormulaEngine(extracted, history)
    results = engine.evaluate_all()

    pass_count = len([r for r in results if r['status'] == "PASS"])
    na_count = len([r for r in results if r['status'] == "NA"])
    total_valid = len(results) - na_count

    if args.format == "telegram":
        print(f"📊 {ticker} — Buffett Analysis")
        if metadata:
            print(
                f"{_fmt_meta(metadata.get('Company'))} | {_fmt_meta(metadata.get('Industry'))} | "
                f"P/E: {_fmt_meta(metadata.get('PE'))} | Market Cap: {_fmt_meta(metadata.get('MarketCap'))}"
            )
        print(f"Score: {pass_count}/{total_valid} Buffett Criteria\n")

        strengths = [r for r in results if r['status'] == "PASS"]
        if strengths:
            print("✅ Strengths")
            print(f"| {'Metric':<20} | {'Value':<10} | {'Target':<10} |")
            print(f"| {'-'*20} | {'-'*10} | {'-'*10} |")
            for r in strengths:
                print(f"| {r['name']:<20} | {str(r['value']):<10} | {r['target']:<10} |")
            print()

        concerns = [r for r in results if r['status'] == "FAIL"]
        if concerns:
            print("❌ Concerns")
            print(f"| {'Metric':<20} | {'Value':<10} | {'Target':<10} |")
            print(f"| {'-'*20} | {'-'*10} | {'-'*10} |")
            for r in concerns:
                print(f"| {r['name']:<20} | {str(r['value']):<10} | {r['target']:<10} |")
            print()

        missing = [r for r in results if r['status'] == "NA"]
        if missing:
            print(f"ℹ️ Missing Data: {', '.join([r['name'] for r in missing])}\n")

        if provenance:
            if provenance_periods:
                min_period = min(provenance_periods)
                max_period = max(provenance_periods)
                if min_period == max_period:
                    period_text = min_period
                else:
                    period_text = f"{min_period} -> {max_period}"
            else:
                period_text = provenance.get("period_end", "N/A")
            print(f"📎 Data: SEC EDGAR 10-K ({period_text})")
        print("⚠️ Not financial advice.")
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ticker", type=str, help="Single ticker to analyze (required if not using --finviz-screener)")
    parser.add_argument("--finviz-screener", type=str, help="FinViz screener name, or 'all' for all screeners")
    parser.add_argument("--date-range", type=str, help="Date for screener stocks (YYYY-MM-DD). Default: today.")
    parser.add_argument("--format", type=str, default="telegram")
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--ps", type=float, default=None, help="Price-to-Sales ratio")
    parser.add_argument("--q1-rev", type=float, default=None, help="Most recent quarterly revenue")
    parser.add_argument("--q2-rev", type=float, default=None, help="2nd most recent quarterly revenue")
    parser.add_argument("--q3-rev", type=float, default=None, help="3rd most recent quarterly revenue")
    args = parser.parse_args()

    if args.finviz_screener is not None:
        # Batch: get tickers from finviz_screeners.db for the given date
        on_date = args.date_range if args.date_range else date.today().isoformat()
        try:
            from finviz_db import ScreenerCache
        except ImportError:
            print("Error: finviz_db not available. Cannot use --finviz-screener.")
            return 1
        cache = ScreenerCache()
        rows = cache.get_tickers_with_metadata(args.finviz_screener.strip(), on_date)
        if not rows:
            print(f"No stocks found for screener '{args.finviz_screener}' with updated date {on_date}. Run finviz_sync first or use --date-range.")
            return 1
        client = SECClient()
        if args.format == "telegram":
            print(f"📋 Buffett Analysis — FinViz screener: {args.finviz_screener} (updated {on_date}, {len(rows)} stocks)\n")
        for row in rows:
            run_analysis(client, row["ticker"], args, metadata=row, ps=row.get("PS"), q_rev=[row.get("Q1_Revenue"), row.get("Q2_Revenue"), row.get("Q3_Revenue")])
        return 0

    # Single-ticker mode
    if not args.ticker:
        parser.error("Either --ticker or --finviz-screener is required.")
    client = SECClient()

    # Supplement with Yahoo Finance data for P/S and quarterly revenue
    ps_val = None
    q_rev = None
    try:
        import yfinance as yf
        ticker_obj = yf.Ticker(args.ticker)
        info = ticker_obj.info

        # P/S ratio
        ps = info.get('priceToSalesTrailing12Months')
        if ps and isinstance(ps, (int, float)) and ps > 0:
            ps_val = float(ps)

        # Quarterly revenue from quarterly income statement (last 3 quarters)
        try:
            qi = ticker_obj.quarterly_income_stmt
            if qi is not None and 'Total Revenue' in qi.index and len(qi.columns) >= 3:
                rev_row = qi.loc['Total Revenue']
                q_rev = [float(rev_row.iloc[i]) for i in range(min(3, len(rev_row)))]
        except Exception:
            pass
    except Exception:
        pass

    run_analysis(client, args.ticker, args, ps=ps_val, q_rev=q_rev)
    return 0


if __name__ == "__main__":
    exit(main() or 0)
