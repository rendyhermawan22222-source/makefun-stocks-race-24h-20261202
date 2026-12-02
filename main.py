#!/usr/bin/env python3
"""Meridian Rider - one-ride trend bot for the make.fun xStocks 24h race.

Strategy (original design, written for this competition):
  One dominant trend ride per asset, executed as many small slice fills.
  The bot waits for a confirmed uptrend (fast EMA above slow EMA, fresh
  cross, price above the fast EMA and a positive 10-bar momentum), then
  scales IN in up to eight small tranches, each added only while the trend
  keeps confirming (price above the last tranche's fill; dip-started rides
  pyramid slowly, trend-started rides fast). It scales OUT in thirds into
  strength (+2.0% / +3.0% take-profit slices) and lets a 1.0% trailing stop,
  a hard stop-loss and a time exit close the rest. A second entry shape
  starts a ride at a bounce-confirmed dip (oversold RSI, 5-bar-high
  breakout, still below the fast EMA) so the bot can catch the day's
  trough as well as its trend. Total exposure stays concentrated (at most
  three rides at once, biggest budget on the strongest trend), fills land
  around 20-40 per window, and a late-window rule flattens everything
  before the forced final sale.

  Long only, no leverage, no shorts. Deterministic: fixed symbol order,
  fixed arithmetic, no wall clock, no randomness, no network, no files.
  All money math is integer micro-USDC; only the EMA/momentum indicators
  use floats (IEEE, same ops in the same order every run).
"""

import json
import sys

# ---------------------------------------------------------------- parameters
EMA_FAST = 30          # fast EMA span, minutes
EMA_SLOW = 120         # slow EMA span, minutes
MOM_BARS = 30          # momentum lookback, minutes
MOM_MIN_BPS = 40       # 30-bar return must beat +0.40% to confirm a ride
MOM60_BARS = 60        # longer momentum lookback, minutes
MOM60_MIN_BPS = {      # 60-bar return must beat this to confirm a ride
    "NVDAX": 60, "TSLAX": 50, "QQQX": 40, "SPYX": 30,
}
MOM_MAX_BPS = 200      # never chase a 30-bar move already over +2.00%
GAP_MIN_BPS = {        # EMA gap must exceed this to enter (per asset)
    "NVDAX": 15, "TSLAX": 15, "QQQX": 10, "SPYX": 10,
}
CROSS_FRESH_BARS = 120  # entry only within 120 bars of the EMA cross up
MAX_TRANCHES = 8       # buy slices per ride
MIN_TRANCHE_GAP = 1    # bars between tranche adds (fast pyramid)
TP1_BPS = 200          # sell 1/3 at +2.00% over cost
TP2_BPS = 300          # sell another 1/3 at +3.00% over cost
TRAIL_BPS = 100        # trailing stop: 1.00% below the ride's peak close
TRAIL_ARM_BPS = 50     # trail arms once the ride is +0.50% over cost
STOP_BPS = 150         # hard stop: -1.50% under average cost
DIP_TRANCHE_GAP = 3    # dip rides pyramid slowly (bars between adds)
DIP_STOP_BPS = 100     # dip rides stop tighter: -1.00% under average cost
MAX_RIDE_BARS = 600    # time exit: close a ride older than 10 hours
RIDE_COOLDOWN = 120    # bars before the same asset may ride again
MAX_RIDES_PER_ASSET = 1  # one ride per asset: the single trend ride
MAX_RIDES = 3          # concurrent rides
NO_NEW_AFTER = 1200    # no new rides after this bar
FLATTEN_AFTER = 1400   # sell everything still held after this bar
GLOBAL_DD_BPS = 400    # equity drawdown guard: 4.00% from peak
DD_PAUSE_BARS = 120    # pause new rides this long after the DD guard fires
MAX_SLIPPAGE_BPS = 200  # 2% slippage cap on every order
RSI_BARS = 14          # Wilder RSI length for the dip entry
DIP_MIN_BPS = {        # dip entry: close this far below the 120-bar high
    "NVDAX": 80, "TSLAX": 60, "QQQX": 40, "SPYX": 30,
}
DIP_RSI_MAX = 45       # dip entry only while RSI(14) is oversold-ish
DIP_MOM60_FLOOR_BPS = -100  # veto a dip entry while the 60-bar return is worse
WEIGHT_CAP_BPS = 4800  # internal cap, under the 5000 bps protocol cap

# Ride budget per asset, micro-USDC ($1 = 1_000_000). Concentrated: the
# most volatile / strongest-trending names get the biggest budgets.
BUDGET = {
    "NVDAX": 400_000_000,
    "TSLAX": 320_000_000,
    "QQQX": 240_000_000,
    "SPYX": 200_000_000,
}
SYMBOL_ORDER = ["NVDAX", "TSLAX", "QQQX", "SPYX"]


class Series:
    """Per-asset price history and trend state."""

    def __init__(self):
        self.closes = []          # int closes, price units (scale 7)
        self.ema_f = None         # float EMA(12)
        self.ema_s = None         # float EMA(48)
        self.prev_f = None
        self.prev_s = None
        self.cross_bar = -10 ** 9  # seq of the latest EMA cross up
        self.rsi_gain = None
        self.rsi_loss = None
        self.rsi_first = []
        self.ride = None          # active ride dict, or None
        self.cooldown_until = -1
        self.rides_taken = 0
        self.last_close = None

    def push(self, close, seq):
        c = float(close)
        if self.closes:
            ch = c - float(self.closes[-1])
            if self.rsi_gain is None:
                self.rsi_first.append(ch)
                if len(self.rsi_first) >= RSI_BARS:
                    self.rsi_gain = sum(x for x in self.rsi_first if x > 0) / RSI_BARS
                    self.rsi_loss = sum(-x for x in self.rsi_first if x < 0) / RSI_BARS
            else:
                self.rsi_gain = (self.rsi_gain * (RSI_BARS - 1) + (ch if ch > 0 else 0)) / RSI_BARS
                self.rsi_loss = (self.rsi_loss * (RSI_BARS - 1) + (-ch if ch < 0 else 0)) / RSI_BARS
        self.closes.append(close)
        self.last_close = close
        if self.ema_f is None:
            self.ema_f = c
            self.ema_s = c
            self.prev_f = c
            self.prev_s = c
            return
        self.prev_f = self.ema_f
        self.prev_s = self.ema_s
        af = 2.0 / (EMA_FAST + 1)
        as_ = 2.0 / (EMA_SLOW + 1)
        self.ema_f = c * af + self.ema_f * (1.0 - af)
        self.ema_s = c * as_ + self.ema_s * (1.0 - as_)
        if self.prev_f <= self.prev_s and self.ema_f > self.ema_s:
            self.cross_bar = seq

    def trend_gap_bps(self):
        """(EMA fast - EMA slow) / EMA slow, in bps."""
        if self.ema_f is None or self.ema_s == 0:
            return -10 ** 9
        return int((self.ema_f - self.ema_s) * 10000 / self.ema_s)

    def mom60_bps(self):
        """Return over the last MOM60_BARS closes, in bps."""
        if len(self.closes) <= MOM60_BARS:
            return -10 ** 9
        old = self.closes[-MOM60_BARS - 1]
        new = self.closes[-1]
        if old == 0:
            return -10 ** 9
        return int((new - old) * 10000 / old)

    def rsi(self):
        if self.rsi_gain is None:
            return None
        tot = self.rsi_gain + self.rsi_loss
        return 50.0 if tot == 0 else 100.0 * self.rsi_gain / tot

    def dip_bps(self):
        """How far the close sits below the 120-bar high, in bps."""
        if len(self.closes) < 30:
            return -10 ** 9
        hi = max(self.closes[-120:])
        if hi == 0:
            return -10 ** 9
        return int((hi - self.closes[-1]) * 10000 / hi)

    def mom_bps(self):
        """Return over the last MOM_BARS closes, in bps."""
        if len(self.closes) <= MOM_BARS:
            return -10 ** 9
        old = self.closes[-MOM_BARS - 1]
        new = self.closes[-1]
        if old == 0:
            return -10 ** 9
        return int((new - old) * 10000 / old)


class Rider:
    def __init__(self, hello):
        self.hello = hello
        self.capital = int(hello["capital"]["quote_units"])
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.series = {s: Series() for s in SYMBOL_ORDER}
        self.cash = self.capital
        self.equity = self.capital
        self.equity_peak = self.capital
        self.dd_pause_until = -1
        self.seq = 0
        self.order_no = 0
        self.positions = {}  # symbol -> (qty int, cost int micro-USDC)

    # ------------------------------------------------------------ helpers
    def value(self, symbol, qty, price):
        # micro-USDC value of qty at price (price scale 7, qty scale 8).
        return qty * price // 1_000_000_000

    def position_gain_bps(self, symbol):
        pos = self.positions.get(symbol)
        if not pos:
            return None
        qty, cost = pos
        s = self.series[symbol]
        if s.last_close is None or cost <= 0:
            return None
        val = self.value(symbol, qty, s.last_close)
        return (val - cost) * 10000 // cost

    def _cid(self, symbol, kind):
        self.order_no += 1
        return "%s-%s-%03d" % (kind, symbol, self.order_no)

    # ------------------------------------------------------------ decisions
    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        # Authoritative account first.
        acct = batch.get("account") or {}
        self.cash = int(acct.get("cash_quote_units", self.cash))
        self.equity = int(acct.get("equity_quote_units", self.equity))
        self.positions = {}
        for p in acct.get("positions", []):
            self.positions[p["symbol"]] = (int(p["qty"]), int(p["cost_quote_units"]))
        if self.equity > self.equity_peak:
            self.equity_peak = self.equity

        fresh = set()
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym not in self.series:
                continue
            self.series[sym].push(int(bar["c"]), self.seq)
            fresh.add(sym)
            ride = self.series[sym].ride
            if ride is not None and int(bar["c"]) > ride["peak"]:
                ride["peak"] = int(bar["c"])

        if self.seq < self.warmup:
            return []

        orders = []
        buys_spent = 0  # micro-USDC committed by buys in this reply

        # --- exits first: sells never fund this reply's buys. ---
        for sym in SYMBOL_ORDER:
            if sym not in fresh:
                continue
            s = self.series[sym]
            ride = s.ride
            if ride is None:
                continue
            pos = self.positions.get(sym)
            if pos is None:
                s.ride = None  # position already gone (filled exit)
                continue
            qty, cost = pos
            gain = self.position_gain_bps(sym)
            if gain is None:
                continue
            sell_all = False
            reason = None
            if self.seq >= FLATTEN_AFTER:
                sell_all, reason = True, "late"
            elif self.seq - ride["start"] >= MAX_RIDE_BARS:
                sell_all, reason = True, "time"
            elif gain <= -(DIP_STOP_BPS if ride.get("kind") == "dip" else STOP_BPS):
                sell_all, reason = True, "stop"
            elif gain >= TRAIL_ARM_BPS and s.last_close * 10000 < ride["peak"] * (10000 - TRAIL_BPS):
                sell_all, reason = True, "trail"
            if sell_all:
                orders.append({"side": "sell", "client_id": self._cid(sym, "X"),
                               "symbol": sym, "qty": str(qty),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                s.ride = None
                s.cooldown_until = self.seq + RIDE_COOLDOWN
                continue
            # Take-profit ladder: sell a third at TP1, another third at TP2.
            if gain >= TP1_BPS and ride["tp_stage"] == 0:
                q = qty // 3
                if q > 0 and self.value(sym, q, s.last_close) >= 1_000_000:
                    orders.append({"side": "sell", "client_id": self._cid(sym, "T"),
                                   "symbol": sym, "qty": str(q),
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    ride["tp_stage"] = 1
            elif gain >= TP2_BPS and ride["tp_stage"] == 1:
                q = qty // 3
                if q > 0 and self.value(sym, q, s.last_close) >= 1_000_000:
                    orders.append({"side": "sell", "client_id": self._cid(sym, "T"),
                                   "symbol": sym, "qty": str(q),
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    ride["tp_stage"] = 2

        # --- global drawdown guard: flatten everything, pause new rides. ---
        if self.equity_peak > 0:
            dd_bps = (self.equity_peak - self.equity) * 10000 // self.equity_peak
            if dd_bps >= GLOBAL_DD_BPS:
                self.dd_pause_until = self.seq + DD_PAUSE_BARS
                for sym in SYMBOL_ORDER:
                    if sym not in fresh:
                        continue
                    pos = self.positions.get(sym)
                    if pos is None:
                        continue
                    # Skip if an exit order for this symbol is already queued.
                    if any(o["symbol"] == sym and o["side"] == "sell" for o in orders):
                        continue
                    orders.append({"side": "sell", "client_id": self._cid(sym, "G"),
                                   "symbol": sym, "qty": str(pos[0]),
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    self.series[sym].ride = None
                    self.series[sym].cooldown_until = self.seq + RIDE_COOLDOWN

        # --- tranche adds on rides that are still confirming. ---
        for sym in SYMBOL_ORDER:
            if sym not in fresh:
                continue
            s = self.series[sym]
            ride = s.ride
            if ride is None or ride["tranches"] >= MAX_TRANCHES:
                continue
            gap = DIP_TRANCHE_GAP if ride.get("kind") == "dip" else MIN_TRANCHE_GAP
            if self.seq - ride["last_buy_seq"] < gap:
                continue
            if s.ema_f is None:
                continue
            if ride.get("kind") == "trend":
                if s.ema_f <= s.ema_s:
                    continue
                if s.trend_gap_bps() < GAP_MIN_BPS[sym] // 2:
                    continue
            if s.last_close <= ride["last_buy_close"]:
                continue  # only add while price confirms upward
            tranche = ride["tranche"]
            if tranche < 1_000_000:
                continue
            if tranche > self.cash - buys_spent:
                continue
            if not self._weight_ok(sym, tranche, buys_spent):
                continue
            orders.append({"side": "buy", "client_id": self._cid(sym, "B"),
                           "symbol": sym, "notional_quote_units": str(tranche),
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            buys_spent += tranche
            ride["tranches"] += 1
            ride["last_buy_seq"] = self.seq
            ride["last_buy_close"] = s.last_close

        # --- new rides: strongest fresh trend first. ---
        active = sum(1 for s in self.series.values() if s.ride is not None)
        if (self.seq <= NO_NEW_AFTER and self.seq >= self.dd_pause_until
                and active < MAX_RIDES):
            cands = []
            for sym in SYMBOL_ORDER:
                if sym not in fresh:
                    continue
                s = self.series[sym]
                if s.ride is not None or self.seq < s.cooldown_until:
                    continue
                if s.ema_f is None or len(s.closes) < EMA_SLOW + 2:
                    continue
                if s.rides_taken >= MAX_RIDES_PER_ASSET:
                    continue
                trend_ok = False
                dip_ok = False
                if (s.ema_f > s.ema_s and s.last_close > s.ema_f
                        and self.seq - s.cross_bar <= CROSS_FRESH_BARS
                        and s.trend_gap_bps() >= GAP_MIN_BPS[sym]):
                    mom = s.mom_bps()
                    if (MOM_MIN_BPS <= mom <= MOM_MAX_BPS
                            and s.mom60_bps() >= MOM60_MIN_BPS[sym]):
                        trend_ok = True
                if (not trend_ok and len(s.closes) >= 6
                        and s.dip_bps() >= DIP_MIN_BPS[sym]
                        and s.last_close > max(s.closes[-6:-1])  # breaks the 5-bar high
                        and s.last_close < s.ema_f       # still in the dip
                        and s.rsi() is not None and s.rsi() < DIP_RSI_MAX
                        and s.mom60_bps() >= DIP_MOM60_FLOOR_BPS):
                    dip_ok = True
                if trend_ok:
                    cands.append((s.trend_gap_bps(), sym, "trend"))
                elif dip_ok:
                    cands.append((s.dip_bps(), sym, "dip"))
            cands.sort(reverse=True)
            for _gap, sym, kind in cands:
                if active >= MAX_RIDES:
                    break
                s = self.series[sym]
                tranche = BUDGET[sym] // MAX_TRANCHES
                if tranche < 1_000_000:
                    continue
                if tranche > self.cash - buys_spent:
                    continue
                if not self._weight_ok(sym, tranche, buys_spent):
                    continue
                orders.append({"side": "buy", "client_id": self._cid(sym, "B"),
                               "symbol": sym, "notional_quote_units": str(tranche),
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                buys_spent += tranche
                active += 1
                s.rides_taken += 1
                s.ride = {"start": self.seq, "tranches": 1, "kind": kind,
                          "last_buy_seq": self.seq,
                          "last_buy_close": s.last_close,
                          "peak": s.last_close, "tp_stage": 0,
                          "tranche": tranche}

        return orders[: self.caps.get("max_orders_per_bar", 16)]

    def _weight_ok(self, symbol, notional, buys_spent):
        """Position after this buy must stay under the internal weight cap."""
        held = 0
        pos = self.positions.get(symbol)
        if pos is not None:
            s = self.series[symbol]
            if s.last_close is not None:
                held = self.value(symbol, pos[0], s.last_close)
        # Buys already queued for this symbol in this reply also count.
        # (buy_spent is global; approximate per-symbol with held + notional.)
        return (held + notional) * 10000 <= WEIGHT_CAP_BPS * self.equity


def main():
    hello = None
    rider = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            hello = msg
            rider = Rider(hello)
        elif mtype == "batch":
            if rider is None:
                continue
            orders = rider.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}) + "\n")
            out.flush()
        elif mtype == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
