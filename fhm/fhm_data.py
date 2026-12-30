"""FHM data layer: yfinance 5-min prepost + daily, UTC->ET, pinned auto_adjust=False."""
import json, os, time
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cache")
os.makedirs(CACHE, exist_ok=True)

def load_params(path=None):
    with open(path or os.path.join(HERE, "fhm_params_v9.json")) as f:
        return json.load(f)

def to_et(df):
    """Assert/convert timestamps to America/New_York. yfinance may return UTC or ET."""
    if df is None or len(df) == 0:
        return df
    idx = df.index
    assert idx.tz is not None, "FATAL: naive timestamps - cannot verify UTC->ET conversion"
    if str(idx.tz) != "America/New_York":
        df = df.tz_convert("America/New_York")
    assert str(df.index.tz) == "America/New_York", "FATAL: ET conversion failed"
    return df

def _fetch(ticker, start, end, interval, prepost, cache_name):
    import yfinance as yf
    path = os.path.join(CACHE, cache_name.replace(".parquet", ".csv"))
    if os.path.exists(path):
        df = pd.read_csv(path, index_col=0, parse_dates=True)
        df.index = pd.to_datetime(df.index, utc=True)
        return to_et(df) if interval == "5m" else df
    last = None
    for attempt in range(4):
        try:
            df = yf.Ticker(ticker).history(start=start, end=end, interval=interval,
                                           prepost=prepost, auto_adjust=False)
            assert df is not None and len(df) > 0, f"empty download for {ticker}"
            if interval == "5m":
                df = to_et(df)
            df.to_csv(path)
            return df
        except Exception as e:
            last = e; time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"yfinance failed for {ticker} {interval}: {last!r}")

def fetch_intraday(ticker, start, end):
    """5-min prepost. end is exclusive (yfinance semantics)."""
    return _fetch(ticker, start, end, "5m", True,
                  f"{ticker}_5m_{start}_{end}.parquet")

def fetch_daily(ticker, start, end):
    df = _fetch(ticker, start, end, "1d", False,
                f"{ticker}_1d_{start}_{end}.parquet")
    if getattr(df.index, "tz", None) is not None:
        df.index = df.index.tz_convert("America/New_York").tz_localize(None)
    return df

def bar_at(df_et, date, hhmm):
    """Return row stamped date hhmm ET, or None."""
    ts = pd.Timestamp(f"{date} {hhmm}", tz="America/New_York")
    try:
        return df_et.loc[ts]
    except KeyError:
        return None

def prev_close_from_intraday(df_et, prior_date):
    """Close of last regular-session 5-min bar on prior_date (09:30-15:55). None if absent."""
    day = df_et[df_et.index.normalize() == pd.Timestamp(prior_date, tz="America/New_York")]
    reg = day[(day.index.time >= pd.Timestamp("09:30").time()) &
              (day.index.time <= pd.Timestamp("15:55").time())]
    if len(reg) == 0:
        return None
    return float(reg.iloc[-1]["Close"])

def d_minus_1_daily(daily, date):
    """Daily row strictly before date (prior trading day present in daily data)."""
    prior = daily[daily.index < pd.Timestamp(date)]
    if len(prior) == 0:
        return None, None
    return prior.index[-1].date(), prior.iloc[-1]
