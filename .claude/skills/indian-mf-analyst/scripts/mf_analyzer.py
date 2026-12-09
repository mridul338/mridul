#!/usr/bin/env python3
"""Indian mutual fund analyzer (stdlib only).

Data: daily NAV history from https://api.mfapi.in (AMFI data).

Commands
  search  <query>                              find scheme codes
  analyze <code> [--benchmark CODE]            full metrics for one scheme
  compare <code> <code> ... [--benchmark CODE] side-by-side ranking
  review  <portfolio.csv>                      Keep / Watch / Stop SIP / Exit verdicts

portfolio.csv columns (header required):
  scheme_code,benchmark_code,invested,current_value,plan
  (plan = direct|regular; invested/current_value/plan optional)

Set MF_CACHE=/some/dir to read/write <code>.json NAV files there (offline use).
Not investment advice.
"""
import argparse
import csv
import json
import math
import os
import statistics
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

API = "https://api.mfapi.in/mf"
RISK_FREE = 0.065  # approx. Indian T-bill / liquid yield; override with --rf
DAYS_PER_YEAR = 365.25


# ---------------------------------------------------------------- data ----
def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "mf-analyzer/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def load_scheme(code):
    """Return (meta, [(date, nav), ...] oldest first)."""
    cache = os.environ.get("MF_CACHE")
    path = os.path.join(cache, f"{code}.json") if cache else None
    if path and os.path.exists(path):
        with open(path) as f:
            raw = json.load(f)
    else:
        raw = _get(f"{API}/{code}")
        if path:
            os.makedirs(cache, exist_ok=True)
            with open(path, "w") as f:
                json.dump(raw, f)
    series = []
    for row in raw.get("data", []):
        try:
            nav = float(row["nav"])
        except (ValueError, KeyError):
            continue
        if nav > 0:
            series.append((datetime.strptime(row["date"], "%d-%m-%Y").date(), nav))
    series.sort()
    if not series:
        raise SystemExit(f"No NAV data for scheme {code}")
    return raw.get("meta", {}), series


def nav_on_or_before(series, d):
    lo, hi = 0, len(series) - 1
    if d < series[0][0]:
        return None
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if series[mid][0] <= d:
            lo = mid
        else:
            hi = mid - 1
    return series[lo]


# ------------------------------------------------------------- metrics ----
def cagr(series, years, end=None):
    end_d, end_nav = end or series[-1]
    start = nav_on_or_before(series, end_d - timedelta(days=round(years * DAYS_PER_YEAR)))
    if not start or (end_d - start[0]).days < years * DAYS_PER_YEAR - 10:
        return None
    t = (end_d - start[0]).days / DAYS_PER_YEAR
    return (end_nav / start[1]) ** (1 / t) - 1


def rolling_returns(series, years=3, step_days=7):
    """{end_date: CAGR} for each rolling window, sampled weekly."""
    out = {}
    first_end = series[0][0] + timedelta(days=round(years * DAYS_PER_YEAR))
    # Align sample dates to a fixed weekly grid so different funds share dates.
    anchor = date(2000, 1, 3)
    d = first_end + timedelta(days=(anchor - first_end).days % step_days)
    last = series[-1][0]
    while d <= last:
        pt = nav_on_or_before(series, d)
        r = cagr(series, years, end=pt)
        if r is not None:
            out[d] = r
        d += timedelta(days=step_days)
    return out


def daily_returns(series, years=3):
    cutoff = series[-1][0] - timedelta(days=round(years * DAYS_PER_YEAR))
    pts = [p for p in series if p[0] >= cutoff]
    return [(pts[i][0], pts[i][1] / pts[i - 1][1] - 1) for i in range(1, len(pts))]


def risk_stats(series, years=3, rf=RISK_FREE):
    rets = [r for _, r in daily_returns(series, years)]
    if len(rets) < 100:
        return {}
    n = 252  # trading days
    vol = statistics.pstdev(rets) * math.sqrt(n)
    ann = cagr(series, years)
    if ann is None:
        span = (series[-1][0] - series[0][0]).days / DAYS_PER_YEAR
        ann = (series[-1][1] / series[0][1]) ** (1 / span) - 1
    rf_d = (1 + rf) ** (1 / n) - 1
    downside = [min(0.0, r - rf_d) for r in rets]
    dd = math.sqrt(sum(x * x for x in downside) / len(downside)) * math.sqrt(n)
    return {
        "volatility": vol,
        "sharpe": (ann - rf) / vol if vol else None,
        "sortino": (ann - rf) / dd if dd else None,
    }


def max_drawdown(series, years=None):
    pts = series
    if years:
        cutoff = series[-1][0] - timedelta(days=round(years * DAYS_PER_YEAR))
        pts = [p for p in series if p[0] >= cutoff]
    peak, mdd = pts[0][1], 0.0
    for _, nav in pts:
        peak = max(peak, nav)
        mdd = min(mdd, nav / peak - 1)
    return mdd


def monthly_returns(series, years=5):
    cutoff = series[-1][0] - timedelta(days=round(years * DAYS_PER_YEAR))
    month_end = {}
    for d, nav in series:
        if d >= cutoff:
            month_end[(d.year, d.month)] = nav
    keys = sorted(month_end)
    return {keys[i]: month_end[keys[i]] / month_end[keys[i - 1]] - 1 for i in range(1, len(keys))}


def capture_ratios(fund, bench, years=5):
    f, b = monthly_returns(fund, years), monthly_returns(bench, years)
    common = [k for k in f if k in b]
    up = [k for k in common if b[k] > 0]
    down = [k for k in common if b[k] < 0]

    def ratio(keys):
        if not keys:
            return None
        bm = statistics.mean(b[k] for k in keys)
        return statistics.mean(f[k] for k in keys) / bm if bm else None

    return ratio(up), ratio(down)


def analyze(code, bench_series=None, rf=RISK_FREE):
    meta, s = load_scheme(code)
    roll = rolling_returns(s, 3)
    res = {
        "code": code,
        "name": meta.get("scheme_name", str(code)),
        "category": meta.get("scheme_category", ""),
        "fund_house": meta.get("fund_house", ""),
        "latest_nav": s[-1][1],
        "nav_date": s[-1][0].isoformat(),
        "age_years": (s[-1][0] - s[0][0]).days / DAYS_PER_YEAR,
        "cagr_1y": cagr(s, 1),
        "cagr_3y": cagr(s, 3),
        "cagr_5y": cagr(s, 5),
        "cagr_10y": cagr(s, 10),
        "roll3_median": statistics.median(roll.values()) if roll else None,
        "roll3_min": min(roll.values()) if roll else None,
        "roll3_pct_above_10": (sum(v > 0.10 for v in roll.values()) / len(roll)) if roll else None,
        "max_dd_all": max_drawdown(s),
        "max_dd_5y": max_drawdown(s, 5),
        **risk_stats(s, 3, rf),
    }
    if bench_series:
        broll = rolling_returns(bench_series, 3)
        common = [d for d in roll if d in broll]
        if common:
            res["roll3_beat_bench_pct"] = sum(roll[d] > broll[d] for d in common) / len(common)
            res["roll3_median_excess"] = statistics.median(roll[d] - broll[d] for d in common)
        for y in (1, 3, 5):
            fr, br = res[f"cagr_{y}y"], cagr(bench_series, y)
            res[f"alpha_{y}y"] = fr - br if fr is not None and br is not None else None
        res["upside_capture"], res["downside_capture"] = capture_ratios(s, bench_series)
        res["bench_max_dd_5y"] = max_drawdown(bench_series, 5)
    return res


# ------------------------------------------------------------- verdict ----
def verdict(m, plan=""):
    """Rules from SKILL.md section 3. Returns (verdict, [reasons])."""
    reasons, red, amber = [], 0, 0
    beat = m.get("roll3_beat_bench_pct")
    if beat is not None:
        if beat < 0.40:
            red += 1
            reasons.append(f"beat benchmark in only {beat:.0%} of rolling 3Y windows")
        elif beat < 0.60:
            amber += 1
            reasons.append(f"beat benchmark in {beat:.0%} of rolling 3Y windows (mixed)")
        else:
            reasons.append(f"beat benchmark in {beat:.0%} of rolling 3Y windows")
    for y, w in ((3, "3Y"), (5, "5Y")):
        a = m.get(f"alpha_{y}y")
        if a is not None and a < -0.01:
            red += 1
            reasons.append(f"{w} CAGR trails benchmark by {-a:.1%} p.a.")
    a1 = m.get("alpha_1y")
    if a1 is not None and a1 < -0.03:
        amber += 1
        reasons.append(f"1Y return trails benchmark by {-a1:.1%}")
    dc = m.get("downside_capture")
    if dc is not None and dc > 1.10:
        amber += 1
        reasons.append(f"falls more than benchmark (downside capture {dc:.2f})")
    if (plan or "").lower().startswith("reg"):
        amber += 1
        reasons.append("regular plan: switch to direct to cut ~0.5-1.5% p.a. cost")
    if beat is None and m.get("alpha_3y") is None:
        reasons.append("no benchmark supplied: verdict based on absolute numbers only")
        if (m.get("cagr_3y") or 0) < RISK_FREE:
            amber += 1
            reasons.append("3Y CAGR below risk-free rate")

    if red >= 2:
        v = "EXIT / SWITCH"
    elif red == 1:
        v = "STOP SIP"
    elif amber >= 1:
        v = "WATCH"
    else:
        v = "KEEP"
    return v, reasons


# -------------------------------------------------------------- output ----
def pct(x):
    return "   n/a" if x is None else f"{x * 100:6.1f}%"


def num(x):
    return "  n/a" if x is None else f"{x:5.2f}"


def print_analysis(m):
    print(f"\n{m['name']}  [{m['code']}]")
    print(f"  {m['fund_house']} | {m['category']}")
    print(f"  NAV {m['latest_nav']:.4f} on {m['nav_date']} | history {m['age_years']:.1f} yrs")
    print(f"  CAGR      1Y {pct(m['cagr_1y'])}  3Y {pct(m['cagr_3y'])}  5Y {pct(m['cagr_5y'])}  10Y {pct(m['cagr_10y'])}")
    if "alpha_3y" in m:
        print(f"  vs bench  1Y {pct(m['alpha_1y'])}  3Y {pct(m['alpha_3y'])}  5Y {pct(m['alpha_5y'])}")
    print(f"  Rolling 3Y: median {pct(m['roll3_median'])}  worst {pct(m['roll3_min'])}  "
          f">10% in {pct(m['roll3_pct_above_10'])} of windows")
    if "roll3_beat_bench_pct" in m:
        print(f"  Rolling 3Y beat benchmark {pct(m['roll3_beat_bench_pct'])} of windows, "
              f"median excess {pct(m['roll3_median_excess'])}")
    print(f"  Risk (3Y): vol {pct(m.get('volatility'))}  Sharpe {num(m.get('sharpe'))}  Sortino {num(m.get('sortino'))}")
    print(f"  Max drawdown: all-time {pct(m['max_dd_all'])}  5Y {pct(m['max_dd_5y'])}"
          + (f"  (bench 5Y {pct(m['bench_max_dd_5y'])})" if "bench_max_dd_5y" in m else ""))
    if m.get("downside_capture") is not None:
        print(f"  Capture (5Y monthly): up {num(m['upside_capture'])}  down {num(m['downside_capture'])}")


def score(m):
    """Composite score for ranking within ONE category (higher = better)."""
    parts = [
        (m.get("roll3_beat_bench_pct"), 30),
        (m.get("roll3_median"), 15),
        (m.get("alpha_5y") if m.get("alpha_5y") is not None else m.get("cagr_5y"), 15),
        (m.get("sortino"), 20),
        (m.get("max_dd_5y"), 20),  # less negative = better
    ]
    return parts


def rank(results):
    # Normalize each metric to 0..1 across the compared funds, then weight.
    n_parts = len(score(results[0]))
    totals = [0.0] * len(results)
    for i in range(n_parts):
        vals = [score(m)[i][0] for m in results]
        w = score(results[0])[i][1]
        good = [v for v in vals if v is not None]
        if len(good) < 2:
            continue
        lo, hi = min(good), max(good)
        for j, v in enumerate(vals):
            if v is not None and hi > lo:
                totals[j] += w * (v - lo) / (hi - lo)
    return sorted(zip(totals, results), key=lambda t: -t[0])


# ---------------------------------------------------------------- main ----
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rf", type=float, default=RISK_FREE, help="risk-free rate (default 0.065)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search"); s.add_argument("query", nargs="+")
    a = sub.add_parser("analyze"); a.add_argument("code"); a.add_argument("--benchmark")
    c = sub.add_parser("compare"); c.add_argument("codes", nargs="+"); c.add_argument("--benchmark")
    r = sub.add_parser("review"); r.add_argument("csv")
    args = p.parse_args()

    if args.cmd == "search":
        q = urllib.parse.quote(" ".join(args.query))
        for row in _get(f"{API}/search?q={q}"):
            print(f"{row['schemeCode']:>8}  {row['schemeName']}")
        return

    if args.cmd == "analyze":
        bench = load_scheme(args.benchmark)[1] if args.benchmark else None
        m = analyze(args.code, bench, args.rf)
        print_analysis(m)
        v, why = verdict(m)
        print(f"  Verdict: {v}")
        for w in why:
            print(f"    - {w}")

    elif args.cmd == "compare":
        bench = load_scheme(args.benchmark)[1] if args.benchmark else None
        results = [analyze(code, bench, args.rf) for code in args.codes]
        for m in results:
            print_analysis(m)
        print("\nRanking (only meaningful within the same SEBI category):")
        for i, (sc, m) in enumerate(rank(results), 1):
            print(f"  {i}. {m['name'][:70]:70s} score {sc:5.1f}/100")

    elif args.cmd == "review":
        with open(args.csv, newline="") as f:
            rows = list(csv.DictReader(f))
        total_inv = total_cur = 0.0
        print(f"{'Fund':45s} {'3Y':>7s} {'5Y':>7s} {'Beat%':>7s} {'MaxDD':>7s}  Verdict")
        details = []
        for row in rows:
            bcode = (row.get("benchmark_code") or "").strip()
            bench = load_scheme(bcode)[1] if bcode else None
            m = analyze(row["scheme_code"].strip(), bench, args.rf)
            v, why = verdict(m, row.get("plan", ""))
            print(f"{m['name'][:45]:45s} {pct(m['cagr_3y'])} {pct(m['cagr_5y'])} "
                  f"{pct(m.get('roll3_beat_bench_pct'))} {pct(m['max_dd_5y'])}  {v}")
            inv, cur = row.get("invested"), row.get("current_value")
            if inv and cur:
                total_inv += float(inv); total_cur += float(cur)
            details.append((m["name"], v, why))
        print()
        for name, v, why in details:
            print(f"{name}: {v}")
            for w in why:
                print(f"   - {w}")
        if total_inv:
            print(f"\nPortfolio: invested ₹{total_inv:,.0f}, current ₹{total_cur:,.0f}, "
                  f"gain ₹{total_cur - total_inv:,.0f} ({total_cur / total_inv - 1:.1%})")
        print("\nBefore exiting: check exit load and capital-gains tax (see SKILL.md §4).")
    print("\nAnalysis only, not investment advice.")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.URLError as e:
        sys.exit(f"Network error reaching {API}: {e}. Is api.mfapi.in reachable?")
