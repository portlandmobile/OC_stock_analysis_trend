"""Backtest runner: 60-day plumbing run. Writes date-stamped report to Screeners/."""
import argparse, json, os, statistics
from datetime import datetime, timedelta, timezone
import pandas as pd
from fhm_data import load_params, fetch_intraday, fetch_daily, d_minus_1_daily
from fhm_scoring import features_for_day, score_episode, label_episode, regime_for_day, regime_pinned_hash

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.expanduser("~/MyVault/Projects/Trading/Screeners")
REGIME_TICKERS = ["^VIX", "^GSPC", "^IXIC", "XLK", "XLY", "XLP", "XLV", "XLE", "XLF", "XLB", "XLI", "XLRE", "XLU", "XLC"]

def load_universe(path):
    return [r["ticker"] for r in pd.read_csv(path).to_dict("records")]

def adv_check(daily, date, params):
    """D-1 price >= $1 and 20-day dollar ADV >= $1M as of D-1. Returns (ok, reason, adv, price)."""
    g = params["gates"]
    prior_date, row = d_minus_1_daily(daily, date)
    if prior_date is None: return False, "no_prior_daily", None, None
    price = float(row["Close"])
    prior = daily[daily.index < pd.Timestamp(date)].tail(g["adv_lookback_days"])
    if len(prior) < g["adv_min_prior_days"]: return False, "adv_warmup", None, price
    adv = float((prior["Close"] * prior["Volume"]).mean())
    if price < g["min_price_d_minus_1"]: return False, "price_lt_1", adv, price
    if adv < g["min_adv_dollars"]: return False, "adv_lt_1m", adv, price
    return True, None, adv, price

def run(tickers, start, end, universe_label="full"):
    params = load_params()
    # Trading calendar + regime series from ^GSPC daily
    # Buffered fetch start (same ~35d as per-ticker daily); scored days below
    # remain restricted to [start, end) — only the fetch is buffered.
    regime_start = (pd.Timestamp(start) - pd.Timedelta(days=35)).strftime("%Y-%m-%d")
    regime_series = {}
    for t in REGIME_TICKERS:
        try: regime_series[t] = fetch_daily(t, regime_start, end)["Close"]
        except Exception as e: print(f"regime fetch fail {t}: {e!r}")
    trading_days = sorted(set(d.date() for d in regime_series.get("^GSPC", pd.Series(dtype=float)).index))
    days = [d for d in trading_days if start <= str(d) < end]
    regime_by_day, regime_missing_days = {}, set()
    for i, d in enumerate(days):
        if i == 0: continue
        reg, miss, _ = regime_for_day(regime_series, days[i - 1])
        regime_by_day[d] = reg
        if miss: regime_missing_days.add(d)
    meta_hash, meta_path = regime_pinned_hash()
    episodes, counts = [], {"unscorable": 0, "halted": 0, "stale_prev_close": 0,
                            "regime_missing": 0, "missing_bar": 0, "gate_fail": 0, "adv_fail": 0}
    for ticker in tickers:
        try:
            intra = fetch_intraday(ticker, start, end)
            daily = fetch_daily(ticker, (pd.Timestamp(start) - pd.Timedelta(days=35)).strftime("%Y-%m-%d"), end)
        except Exception as e:
            print(f"SKIP {ticker}: {e!r}"); continue
        for i, d in enumerate(days):
            if i == 0: continue
            prior = days[i - 1]
            ok, reason, adv, price = adv_check(daily, str(d), params)
            if not ok:
                counts["adv_fail"] += 1
                if reason == "adv_warmup": counts["unscorable"] += 1
                continue
            feat = features_for_day(intra, str(d), str(prior), params)
            if feat.get("unscorable_reason"):
                counts["unscorable"] += 1
                if feat["unscorable_reason"] == "stale_prev_close": counts["stale_prev_close"] += 1
                else: counts["missing_bar"] += 1
                continue
            g = params["gates"]
            if not (g["gap_min"] <= feat["gap_pct"] < g["gap_max_exclusive"]):
                counts["gate_fail"] += 1; continue
            lab = label_episode(intra, str(d), params)
            if lab.get("halted"):
                counts["halted"] += 1; continue
            if lab.get("unscorable_reason"):
                counts["unscorable"] += 1; continue
            reg = regime_by_day.get(d, "MISSING"); miss = d in regime_missing_days
            if miss: counts["regime_missing"] += 1
            score = score_episode(feat, reg, miss, params)
            ep = {"ticker": ticker, "date": str(d), "score": score, "regime": reg,
                  "regime_missing": miss, "slope_pct": feat["slope_pct"], "range_pct": feat["range_pct"],
                  "gap_pct": feat["gap_pct"], "n_pre_mkt_bars": feat["n_pre_mkt_bars"],
                  "prev_close": feat["prev_close"], "adv": adv, "price_d1": price, **lab}
            ep["baseline_a"] = params["baselines"]["a_gap"][0] <= feat["gap_pct"] < params["baselines"]["a_gap"][1]
            ep["baseline_b"] = feat["slope_pct"] > params["baselines"]["b_slope_gt"]
            episodes.append(ep)
    # summaries
    def summ(rows):
        if not rows: return {"n": 0}
        return {"n": len(rows), "hit_rate": round(sum(r["label"] for r in rows) / len(rows), 4),
                "mean_net_pct": round(statistics.mean(r["net_pct"] for r in rows), 4),
                "stop_rate": round(sum(r["outcome"] == "STOP" for r in rows) / len(rows), 4),
                "gate_rate": round(sum(r["outcome"] == "GATE" for r in rows) / len(rows), 4),
                "timeout_rate": round(sum(r["outcome"] == "TIMEOUT" for r in rows) / len(rows), 4),
                "tp_rate": round(sum(r["outcome"] == "TP" for r in rows) / len(rows), 4)}
    hi = [e for e in episodes if e["score"] is not None and e["score"] >= params["scoring"]["thresholds"]["tradeable"]]
    primary = hi if len(hi) >= params["baselines"]["min_high_score_episodes"] else episodes
    summary = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "params_version": params["version"], "universe": universe_label,
        "window": [start, end], "trading_days": len(days),
        "regime_file": meta_path, "regime_sha256": meta_hash,
        "regime_hash_mismatch_note": "Compare with build-time hash; mismatch flags regime logic change.",
        "exclusion_counts": counts, "scored_episodes": len(episodes),
        "base_rate_all_scored": summ(episodes),
        "score_ge_0_55": summ(hi),
        "primary_subset": "score>=0.55" if len(hi) >= params["baselines"]["min_high_score_episodes"] else "all-scored (fallback: <10 high-score)",
        "primary": summ(primary),
        "baseline_a_gap_5_15": summ([e for e in episodes if e["baseline_a"]]),
        "baseline_b_slope_gt_0": summ([e for e in episodes if e["baseline_b"]]),
        "score_distribution": {str(k): sum(1 for e in episodes if e["score"] is not None and k <= e["score"] < k + 0.05)
                               for k in [round(0.3 + 0.05 * i, 2) for i in range(9)]},
    }
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S")
    report = os.path.join(OUT_DIR, f"fhm_backtest_{stamp}.json")
    with open(report, "w") as f: json.dump(summary, f, indent=2, default=str)
    ep_csv = os.path.join(OUT_DIR, f"fhm_episodes_{stamp}.csv")
    if episodes: pd.DataFrame(episodes).to_csv(ep_csv, index=False)
    print(json.dumps(summary, indent=2, default=str))
    print(f"REPORT: {report}\nEPISODES: {ep_csv}")
    return summary

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-10-28"); ap.add_argument("--end", default="2026-12-30")
    ap.add_argument("--universe", default=os.path.join(HERE, "fhm_universe_2026-12-29.csv"))
    ap.add_argument("--subset", default="", help="comma list; overrides universe file (documented subset)")
    a = ap.parse_args()
    tickers = a.subset.split(",") if a.subset else load_universe(a.universe)
    run(tickers, a.start, a.end, universe_label=f"subset:{a.subset}" if a.subset else "frozen_universe")
