"""FHM scoring, features, first-hit label. All coefficients from fhm_params_v9.json."""
import hashlib, math, os
import pandas as pd
from fhm_data import load_params, bar_at, prev_close_from_intraday, d_minus_1_daily

PRE_MKT_STAMPS = ["08:30", "08:35", "08:40", "08:45", "08:50", "08:55", "09:00", "09:05"]
WALK_STAMPS = [f"09:{s:02d}" for s in (10, 15, 20, 25, 30, 35, 40, 45, 50, 55)] + ["10:00", "10:05"]

def _bucket(buckets, x):
    for b in buckets:
        if b.get("min_inclusive") is not None and x < b["min_inclusive"]: continue
        if b.get("min_exclusive") is not None and x <= b["min_exclusive"]: continue
        if b.get("max_inclusive") is not None and x > b["max_inclusive"]: continue
        if b.get("max_exclusive") is not None and x >= b["max_exclusive"]: continue
        return b["value"]
    return None

def sigmoid(z): return 1.0 / (1.0 + math.exp(-z))

def regime_pinned_hash():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "market_regime_filter.py")
    return hashlib.sha256(open(p, "rb").read()).hexdigest(), p

def regime_for_day(daily_series, d_minus_1):
    """daily_series: {symbol: Series Close indexed by date}. Uses Model 1 classify().
    Returns (regime, missing_flag, detail). Missing if <3 of 4 input groups available."""
    import importlib.util
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location("market_regime_filter", os.path.join(base, "market_regime_filter.py"))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    params = load_params()
    def last2(sym):
        s = daily_series.get(sym)
        if s is None or len(s) < 2: return None, None
        prior = s[s.index <= pd.Timestamp(d_minus_1)]
        if len(prior) < 2: return None, None
        return float(prior.iloc[-1]), float(prior.iloc[-2])
    def pct(a, b): return (a / b - 1) * 100 if a is not None and b else None
    vix, vix_prev = last2("^VIX"); spx, spx_prev = last2("^GSPC"); ndx, ndx_prev = last2("^IXIC")
    vix_grp = (vix is not None and vix_prev is not None)
    spx_chg, ndx_chg = pct(spx, spx_prev), pct(ndx, ndx_prev)
    up = 0; avail = 0
    for e in params["regime"]["sector_etfs"]:
        c, p = last2(e)
        if c is not None and p is not None:
            avail += 1; up += int(c > p)
    breadth = up if avail >= params["regime"]["min_sector_etfs_for_breadth"] else None
    groups = sum([vix_grp, spx_chg is not None, ndx_chg is not None, breadth is not None])
    if groups < params["regime"]["min_input_groups"]:
        return "MISSING", True, {"groups": groups, "breadth_avail": avail}
    regime, red, yellow = mod.classify(vix, pct(vix, vix_prev), spx_chg, ndx_chg,
                                       breadth, len(params["regime"]["sector_etfs"]))
    return regime, False, {"groups": groups, "breadth": f"{up}/{avail}", "red": red, "yellow": yellow}

def features_for_day(df_et, date, prior_date, params=None):
    """Compute features. Returns dict; unscorable_reason set when unscorable."""
    params = params or load_params()
    out = {"ticker_date": str(date), "n_pre_mkt_bars": 0, "unscorable_reason": None,
           "halted": False, "regime_missing": False}
    bars = {t: bar_at(df_et, date, t) for t in PRE_MKT_STAMPS}
    out["n_pre_mkt_bars"] = sum(b is not None for b in bars.values())
    pc = prev_close_from_intraday(df_et, prior_date)
    out["prev_close"] = pc
    if bars["08:30"] is None: out["unscorable_reason"] = "missing_8:30"
    elif bars["09:05"] is None: out["unscorable_reason"] = "missing_9:05"
    elif pc is None: out["unscorable_reason"] = "stale_prev_close"
    elif bar_at(df_et, date, "09:10") is None: out["unscorable_reason"] = "missing_9:10"
    elif bar_at(df_et, date, "09:30") is None: out["unscorable_reason"] = "missing_9:30"
    if out["unscorable_reason"]:
        return out
    avail = [bars[t] for t in PRE_MKT_STAMPS if bars[t] is not None]
    out["slope_pct"] = (float(bars["09:05"]["Close"]) - float(bars["08:30"]["Close"])) / float(bars["08:30"]["Close"]) * 100
    out["range_pct"] = (max(float(b["High"]) for b in avail) - min(float(b["Low"]) for b in avail)) / min(float(b["Low"]) for b in avail) * 100
    out["gap_pct"] = (float(bars["09:05"]["Close"]) - pc) / pc * 100
    out["validity_penalty"] = params["scoring"]["validity_penalty"] if out["n_pre_mkt_bars"] < params["scoring"]["min_pre_mkt_bars"] else 0.0
    return out

def score_episode(feat, regime, regime_missing, params=None):
    params = params or load_params()
    s = params["scoring"]
    lo, hi = s["slope_clamp"]
    slope_w = max(lo, min(hi, feat["slope_pct"]))
    range_term = _bucket(s["range_buckets"], feat["range_pct"])
    gap_term = _bucket(s["gap_buckets"], feat["gap_pct"])
    if range_term is None or gap_term is None:
        return None  # outside universe gap buckets
    logit = (s["beta0"] + s["slope_coef_per_pct"] * slope_w + range_term + gap_term
             + s["regime_terms"]["MISSING" if regime_missing else regime] + feat.get("validity_penalty", 0.0))
    return sigmoid(logit)

def _is_halted(bar):
    return bar is not None and float(bar["High"]) == float(bar["Low"]) and float(bar.get("Volume", 1)) == 0

def label_episode(df_et, date, params=None):
    """First-hit walk 09:10..10:05. Returns dict with label, outcome, net, mae, mfe, fill."""
    params = params or load_params(); t = params["trading"]
    b910 = bar_at(df_et, date, "09:10")
    if b910 is None: return {"unscorable_reason": "missing_9:10"}
    fill = float(b910["Open"]) * (1 + t["entry_slippage"])
    tp, stop = fill * (1 + t["tp_pct"] / 100), fill * (1 + t["stop_pct"] / 100)
    gate_level = fill * (1 + t["gate_pct"] / 100)
    walk = [(s, bar_at(df_et, date, s)) for s in WALK_STAMPS]
    regular = [b for s, b in walk if b is not None and s >= "09:30"]
    if regular and all(_is_halted(b) for b in regular):
        return {"halted": True, "label": None, "fill": fill}
    lows, highs = [], []
    def finish(outcome, raw_exit, bars_seen):
        exit_p = raw_exit * (1 - t["exit_slippage"])
        mae = (min(lows) / fill - 1) * 100 if lows else None
        mfe = (max(highs) / fill - 1) * 100 if highs else None
        return {"label": 1 if outcome == "TP" else 0, "outcome": outcome,
                "fill": fill, "exit": exit_p, "net_pct": (exit_p / fill - 1) * 100,
                "mae_pct": mae, "mfe_pct": mfe}
    for stamp, bar in walk:
        if bar is None: continue
        lows.append(float(bar["Low"])); highs.append(float(bar["High"]))
        hit_tp = float(bar["High"]) >= tp; hit_stop = float(bar["Low"]) <= stop
        if hit_tp and hit_stop: return finish("STOP", stop, walk)
        if hit_tp: return finish("TP", tp, walk)
        if hit_stop: return finish("STOP", stop, walk)
        if stamp == "09:30" and float(bar["Close"]) < gate_level:
            return finish("GATE", float(bar["Close"]), walk)
    # timeout: close of 10:05, else last available <=10:05, else first non-halted after up to 10:30
    b = bar_at(df_et, date, "10:05")
    if b is None or _is_halted(b):
        avail = [(s, bb) for s, bb in walk if bb is not None]
        if b is not None and _is_halted(b):
            found = False
            for s in ["10:10", "10:15", "10:20", "10:25", "10:30"]:
                cand = bar_at(df_et, date, s)
                if cand is not None and not _is_halted(cand): b = cand; found = True; break
            if not found: return {"halted": True, "label": None, "fill": fill}
        if b is None and avail: b = avail[-1][1]
    if b is None: return {"halted": True, "label": None, "fill": fill}
    lows.append(float(b["Low"])); highs.append(float(b["High"]))
    return finish("TIMEOUT", float(b["Close"]), walk)
