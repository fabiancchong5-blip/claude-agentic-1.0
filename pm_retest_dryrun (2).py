"""Premarket high/low break-and-retest scanner for OPTIONS. DRY RUN: places no orders.
pip install yfinance pandas      Test data only: Yahoo can be delayed or incomplete.
"""
import csv, datetime as dt, os, time
from zoneinfo import ZoneInfo
import pandas as pd

ET = ZoneInfo("America/New_York")
UNIVERSE = ("SPY QQQ IWM AAPL MSFT NVDA AMD TSLA AMZN META GOOGL NFLX AVGO MU "
            "PLTR COIN SMCI HOOD INTC BAC").split()
ACCOUNT, MAX_DD = 5000, 0.20       # uses 100% of equity; halt 20% below the peak
TOL, RR = 0.001, 2.0                # retest tolerance, reward:risk
MAX_TRADES, MAX_LOSSES = 3, 2
MAX_SPREAD = 0.05                   # skip options with spread > 5% of mid
LOG = os.path.join(os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "."), "paper_trades.csv")
FIELDS = "date time symbol side level entry stop target contract qty ask status exit_bid".split()
T = dt.time

def find_signal(bars):
    """bars: completed 5-min bars for one day, ET index. Returns first signal or None."""
    pre = bars.between_time("04:00", "09:25")
    if pre.empty:
        return None
    levels = {"call": pre.High.max(), "put": pre.Low.min()}
    broken = {"call": False, "put": False}
    for ts, b in bars.between_time("09:30", "10:55").iterrows():
        close_at = (ts + pd.Timedelta(minutes=5)).time()
        for side, lvl in levels.items():
            d = 1 if side == "call" else -1
            beyond = (b.Close - lvl) * d > 0
            if not broken[side]:
                broken[side] = beyond
                continue                       # break candle can't be the retest
            touch = b.Low <= lvl * (1 + TOL) if d == 1 else b.High >= lvl * (1 - TOL)
            if (lvl - b.Close) * d > lvl * TOL:
                broken[side] = False           # failed break
            elif touch and beyond and close_at >= T(9, 35):
                stop = b.Low if d == 1 else b.High
                return dict(ts=ts, side=side, level=lvl, entry=b.Close, stop=stop,
                            target=b.Close + RR * (b.Close - stop))
    return None

def get_bars(sym, now):
    import yfinance as yf
    df = yf.Ticker(sym).history(period="1d", interval="5m", prepost=True)
    if df.empty:
        return df
    df = df.tz_convert(ET)
    df = df[df.index.date == now.date()]
    return df[df.index + pd.Timedelta(minutes=5) <= now]   # completed bars only

def pick_option(sym, side, price, today):
    """Nearest expiry at least 2 days out, strike closest to the stock price."""
    import yfinance as yf
    tk = yf.Ticker(sym)
    exp = next((e for e in tk.options if (dt.date.fromisoformat(e) - today).days >= 2), None)
    if exp is None:
        return None
    chain = tk.option_chain(exp)
    tbl = chain.calls if side == "call" else chain.puts
    return tbl.loc[(tbl.strike - price).abs().idxmin()]

def quote(sym, contract):
    import yfinance as yf
    exp = dt.datetime.strptime(contract[-15:-9], "%y%m%d").date().isoformat()
    chain = yf.Ticker(sym).option_chain(exp)
    tbl = chain.calls if contract[-9] == "C" else chain.puts
    return float(tbl[tbl.contractSymbol == contract].bid.iloc[0])

def load():
    if not os.path.exists(LOG):
        return []
    with open(LOG) as f:
        return list(csv.DictReader(f))

def save(rows):
    with open(LOG, "w", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        w.writerows(rows)

def equity_peak(rows):
    """Closed-trade equity and its high-water mark, from the paper log."""
    eq = peak = ACCOUNT
    for r in rows:
        if r["status"] != "open":
            eq += (float(r["exit_bid"]) - float(r["ask"])) * 100 * int(r["qty"])
            peak = max(peak, eq)
    return eq, peak

def manage(row, bars, now, eq, peak):
    d = 1 if row["side"] == "call" else -1
    after = bars[bars.index.strftime("%H:%M") > row["time"]]
    result = None
    for _, b in after.iterrows():
        if ((b.Low if d == 1 else b.High) - float(row["stop"])) * d <= 0:
            result = "stop"                    # if both hit in one bar, assume stop
        elif ((b.High if d == 1 else b.Low) - float(row["target"])) * d >= 0:
            result = "target"
        if result:
            break
    if not result and now.time() >= T(15, 50):
        result = "time"
    bid = quote(row["symbol"], row["contract"])
    if eq + (bid - float(row["ask"])) * 100 * int(row["qty"]) <= peak * (1 - MAX_DD):
        result = "drawdown"
    if result:
        row["status"], row["exit_bid"] = result, bid
        print("EXIT", row["symbol"], result, "bid", row["exit_bid"])

def cycle(now):
    rows = load()
    today = [r for r in rows if r["date"] == str(now.date())]
    for r in today:
        if r["status"] == "open":
            try:
                manage(r, get_bars(r["symbol"], now), now, *equity_peak(rows))
            except Exception as e:
                print(r["symbol"], "exit check failed:", e)
    for sym in UNIVERSE:
        eq, peak = equity_peak(rows)
        if eq <= peak * (1 - MAX_DD):
            print("HALTED: 20% drawdown reached. Review before restarting.")
            break
        if any(r["status"] == "open" for r in rows):
            break                              # all cash is already in one trade
        lost = sum(r["status"] != "open" and float(r["exit_bid"]) < float(r["ask"]) for r in today)
        if len(today) >= MAX_TRADES or lost >= MAX_LOSSES:
            break
        if not T(9, 35) <= now.time() <= T(11, 2) or any(r["symbol"] == sym for r in today):
            continue
        try:
            bars = get_bars(sym, now)
            s = find_signal(bars) if not bars.empty else None
            if not s or s["ts"] != bars.index[-1] or now - s["ts"] > pd.Timedelta(minutes=7):
                continue                       # none, or stale: don't chase
            o = pick_option(sym, s["side"], s["entry"], now.date())
            if o is None or not (o.ask > 0 and o.bid > 0):
                continue
            if (o.ask - o.bid) / ((o.ask + o.bid) / 2) > MAX_SPREAD:
                print(sym, "skipped: wide spread")
                continue
            qty = int(eq // (o.ask * 100))
            if qty < 1:
                print(sym, f"skipped: one contract costs ${o.ask * 100:.0f}, more than account equity")
                continue
            row = dict(date=str(now.date()), time=s["ts"].strftime("%H:%M"), symbol=sym,
                       side=s["side"], level=round(s["level"], 2), entry=round(s["entry"], 2),
                       stop=round(s["stop"], 2), target=round(s["target"], 2),
                       contract=o.contractSymbol, qty=qty, ask=float(o.ask),
                       status="open", exit_bid="")
            rows.append(row)
            today.append(row)
            print("PAPER BUY", row)
        except Exception as e:
            print(sym, "error:", e)
    save(rows)

def status(now):
    ok = signals = 0
    error = ""
    for sym in UNIVERSE:
        try:
            bars = get_bars(sym, now)
            if not bars.empty:
                ok += 1
                signals += find_signal(bars) is not None
        except Exception as e:
            error = f"{sym}: {e}"
    rows = load()
    eq, peak = equity_peak(rows)
    print(f"STATUS {now:%H:%M} ET | checked {len(UNIVERSE)}, {ok} returned data, "
          f"{signals} signals today | {sum(r['status'] == 'open' for r in rows)} open | "
          f"paper equity ${eq:.0f}" + (" | HALTED" if eq <= peak * (1 - MAX_DD) else "")
          + (f" | last error {error}" if error else ""))

if __name__ == "__main__":
    print("Dry run. Ctrl+C to stop.")
    status(dt.datetime.now(ET))              # data check on every start
    last = time.monotonic()
    while True:
        now = dt.datetime.now(ET)
        if now.weekday() < 5 and T(9, 35) <= now.time() <= T(16, 0):
            cycle(now)
            if time.monotonic() - last >= 300:
                status(now)
                last = time.monotonic()
        time.sleep(60)
