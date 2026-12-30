"""Universe builder: NasdaqTrader/NYSE directory, spec §6 filtering."""
import csv, io, re, urllib.request

BAD_NAME = ["ETF", "Trust", "Warrant", "Unit", "Right", "Preferred", "ADR", "Closed-End"]
_BAD_PATTERNS = [re.compile(r"\b" + re.escape(k) + r"s?\b", re.IGNORECASE) for k in BAD_NAME if k != "Closed-End"]
_BAD_PATTERNS.append(re.compile(r"\bClosed[- ]End\b", re.IGNORECASE))

def _bad_name(name):
    return any(p.search(name) for p in _BAD_PATTERNS)

def _fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    return urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")

def build_universe(out_path):
    rows = []
    nasdaq = _fetch("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt")
    for line in nasdaq.splitlines():
        if line.startswith("File Creation Time") or not line.strip() or "|" not in line: continue
        p = line.split("|")
        if len(p) < 7: continue
        sym, name, test, etf = p[0].strip(), p[1].strip(), p[3].strip(), p[6].strip()
        if test == "Y" or etf == "Y": continue
        if sym.endswith((".U", ".W", ".R")): continue
        if _bad_name(name): continue
        rows.append((sym, name, "NASDAQ"))
    other = _fetch("https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt")
    for line in other.splitlines():
        if line.startswith("File Creation Time") or not line.strip() or "|" not in line: continue
        p = line.split("|")
        if len(p) < 7: continue
        sym, name, exch, etf, test = p[0].strip(), p[1].strip(), p[2].strip(), p[4].strip(), p[6].strip()
        if test == "Y" or etf == "Y": continue
        if sym.endswith((".U", ".W", ".R")): continue
        if _bad_name(name): continue
        rows.append((sym, name, exch))
    seen, uniq = set(), []
    for r in rows:
        if r[0] not in seen: seen.add(r[0]); uniq.append(r)
    uniq.sort()
    with open(out_path, "w", newline="") as f:
        w = csv.writer(f); w.writerow(["ticker", "name", "exchange"])
        w.writerows(uniq)
    return uniq

if __name__ == "__main__":
    import os, sys
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "fhm_universe_2026-12-29.csv")
    u = build_universe(out)
    print(f"Wrote {len(u)} tickers to {out}")
