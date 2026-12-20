"""Hourly Solana paper-trading bot: cash by default, two opportunistic sleeves.

The final window is 72 unknown forward hours, so this bot only spends cash
when the tape gives it a reason:

* Dip sleeve -- an asset down hard over 24h whose latest hour has stopped
  bleeding is bought in size, then sold into a bounce (take-profit), cut
  if the fall resumes (stop-loss), or dropped after a day (time stop).
* Trend sleeve -- only when almost the whole universe is green over 24h
  does it chase the strongest names, with a trailing stop to give the
  move back slowly rather than all at once.

Everything else stays in cash, which is what beats buy-and-hold in a
falling market. A small late-window probe routine guarantees the minimum
trade count if neither sleeve fired often enough. Fully deterministic:
fixed asset order, no clock, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Fixed universe order; ties always break the same way.
ASSETS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
# Deepest pools first, for the minimum-trade probes.
LIQUID = ["SOL", "WETH", "JITOSOL", "RAY", "WIF", "POPCAT", "FARTCOIN"]

MICRO = 1_000_000  # micro-USDC per USDC

# --- dip sleeve ---
DIP_DROP_24H = -0.05        # 24h return at or below this qualifies
DIP_CALM_1H = -0.005        # latest hour no worse than this (stabilising)
DIP_WEIGHT = 0.24           # fraction of equity per dip buy
DIP_MAX_PER_BAR = 3
DIP_TRAIL_ARM = 0.045       # peak profit that arms the dip trailing exit
DIP_TRAIL_GIVEBACK = 0.02   # exit this far below the peak once armed
DIP_TAKE_PROFIT = 0.08      # hard cap: bank a very large bounce outright
DIP_STOP_LOSS = -0.05
DIP_TIME_STOP = 24          # bars
COOLDOWN_BARS = 6           # per asset after an ordinary exit
COOLDOWN_AFTER_TP = 2       # a bounce may continue; rejoin sooner
COOLDOWN_AFTER_SL = 10      # a stopped-out fall deserves a longer pause

# --- trend sleeve ---
TREND_BREADTH = 6           # of 7 assets green over 24h
TREND_MIN_24H = 0.02        # strongest names must be up at least this
TREND_MAX_ASSETS = 4
TREND_WEIGHT = 0.20
TREND_TRAIL = 0.04          # give back at most this from the peak
TREND_STOP_LOSS = -0.05
TREND_EXIT_24H = -0.01      # 24h return rolling under this ends the trade

MAX_EXPOSURE = 0.96         # of equity, across both sleeves
MAX_IMPACT_BPS = 60         # shrink orders that would pay more impact
MIN_TRADE_USD = 250         # below this a shrunk order is not worth it

# --- minimum-trade insurance ---
PROBE_START_BAR = 44        # scored bars elapsed before probes begin
PROBE_TARGET_TRADES = 11    # comfortably above the 8-trade minimum
PROBE_USD = 150
PROBE_HOLD_BARS = 3


class Bot:
    def __init__(self):
        self.closes = {s: [] for s in ASSETS}   # close history per asset
        self.seen_seq = {s: -1 for s in ASSETS}
        self.meta = {}          # symbol -> dict(sleeve, entry_seq, peak_ratio)
        self.pending_buy = {}   # symbol -> sleeve, order sent last bar
        self.pending_sell = {}  # symbol -> exit reason, for the cooldown
        self.cooldown_until = {s: -1 for s in ASSETS}
        self.trades = 0         # filled orders seen so far
        self.scored_bar = -1    # bars since the scored window opened

    # ---------- bookkeeping ----------
    def observe(self, state, batch):
        for bar in batch.get("bars", []):
            sym = bar.get("symbol")
            if sym in self.closes and self.seen_seq[sym] != state.seq:
                self.seen_seq[sym] = state.seq
                self.closes[sym].append(int(bar["c"]))
        for fill in batch.get("fills", []):
            if isinstance(fill, dict) and fill.get("status") != "rejected":
                self.trades += 1
        if not state.warming_up:
            self.scored_bar += 1
        self.reconcile(state)

    def reconcile(self, state):
        """Match our intent against what the account actually holds."""
        held = set(state.positions)
        # Buys sent last bar either landed (position present) or were
        # refused (no position): only then start tracking the sleeve.
        for sym, sleeve in list(self.pending_buy.items()):
            if sym in held:
                self.meta[sym] = {
                    "sleeve": sleeve,
                    "entry_seq": state.seq,
                    "peak_ratio": self.ratio(state, sym),
                }
            del self.pending_buy[sym]
        # Sells sent last bar: gone means filled, still held means refused
        # and the exit rule will simply fire again this bar.
        for sym, reason in list(self.pending_sell.items()):
            if sym not in held:
                self.meta.pop(sym, None)
                pause = {
                    "tp": COOLDOWN_AFTER_TP,
                    "sl": COOLDOWN_AFTER_SL,
                }.get(reason, COOLDOWN_BARS)
                self.cooldown_until[sym] = state.seq + pause
            del self.pending_sell[sym]
        # Anything held without metadata (should not happen) is treated as
        # a dip so it still gets a stop-loss and a time stop.
        for sym in held:
            if sym not in self.meta:
                self.meta[sym] = {
                    "sleeve": "dip",
                    "entry_seq": state.seq,
                    "peak_ratio": self.ratio(state, sym),
                }
        # Metadata for positions that vanished any other way is dropped.
        for sym in list(self.meta):
            if sym not in held:
                del self.meta[sym]
                self.cooldown_until[sym] = state.seq + COOLDOWN_BARS

    def ratio(self, state, sym):
        """Position value over its all-in cost; 1.0 is breakeven pre-sell-cost."""
        pos = state.positions.get(sym)
        if pos is None or pos.cost <= 0:
            return 1.0
        return state.value(sym, pos.qty) / pos.cost

    def ret(self, sym, bars_back):
        hist = self.closes[sym]
        if len(hist) <= bars_back or hist[-1 - bars_back] <= 0:
            return None
        return hist[-1] / hist[-1 - bars_back] - 1.0

    # ---------- order helpers ----------
    def sized_buy(self, state, sym, want_micro, budget_micro, min_usd=MIN_TRADE_USD):
        """Clamp a buy to cash budget, the 25% weight cap and pool depth."""
        amount = min(want_micro, budget_micro, int(state.weight_room(sym) * 0.99))
        if amount < min_usd * MICRO:
            return None
        impact = state.impact_bps(sym, amount)
        if impact is not None and impact > MAX_IMPACT_BPS:
            amount = amount * MAX_IMPACT_BPS // impact
            if amount < min_usd * MICRO:
                return None
            impact = state.impact_bps(sym, amount) or 0
        # Cover the modelled slippage plus impact plus a gap allowance,
        # but refuse to chase a price that already ran away from us.
        cap_bps = min(250, 140 + (impact or 0))
        return {
            "side": "buy",
            "symbol": sym,
            "notional_quote_units": int(amount),
            "max_slippage_bps": int(cap_bps),
        }

    def sell_order(self, state, sym):
        pos = state.positions[sym]
        value = state.value(sym, pos.qty)
        impact = state.impact_bps(sym, value) or 0
        # Exits matter more than entry price: allow a wider band so a
        # stop-loss is not refused just because the market gapped.
        cap_bps = min(400, 200 + impact)
        return {
            "side": "sell",
            "symbol": sym,
            "qty": int(pos.qty),
            "max_slippage_bps": int(cap_bps),
        }

    # ---------- exits ----------
    def exits(self, state):
        orders = []
        for sym in ASSETS:
            if sym not in state.positions or sym not in self.meta:
                continue
            meta = self.meta[sym]
            r = self.ratio(state, sym)
            if r > meta["peak_ratio"]:
                meta["peak_ratio"] = r
            age = state.seq - meta["entry_seq"]
            pnl = r - 1.0
            sleeve = meta["sleeve"]
            reason = None
            if sleeve == "probe":
                if age >= PROBE_HOLD_BARS:
                    reason = "probe"
            elif sleeve == "trend":
                ret24 = self.ret(sym, 24)
                if pnl <= TREND_STOP_LOSS:
                    reason = "sl"
                elif r <= meta["peak_ratio"] * (1.0 - TREND_TRAIL):
                    reason = "tp" if pnl > 0 else "trail"
                elif ret24 is not None and ret24 < TREND_EXIT_24H:
                    reason = "trend"
            else:  # dip: trail a real bounce instead of capping it early
                if pnl <= DIP_STOP_LOSS:
                    reason = "sl"
                elif pnl >= DIP_TAKE_PROFIT:
                    reason = "tp"
                elif (
                    meta["peak_ratio"] >= 1.0 + DIP_TRAIL_ARM
                    and r <= meta["peak_ratio"] * (1.0 - DIP_TRAIL_GIVEBACK)
                ):
                    reason = "tp"
                elif age >= DIP_TIME_STOP:
                    reason = "time"
            if reason is not None:
                orders.append(self.sell_order(state, sym))
                self.pending_sell[sym] = reason
        return orders

    # ---------- entries ----------
    def entries(self, state, sold_this_bar):
        orders = []
        equity = state.equity
        if equity <= 0:
            return orders
        held_value = sum(
            state.value(s, p.qty) for s, p in state.positions.items()
        )
        exposure_room = int(MAX_EXPOSURE * equity) - held_value
        cash_room = int(state.cash * 0.995)
        budget = min(exposure_room, cash_room)
        if budget < MIN_TRADE_USD * MICRO:
            return orders

        ret24 = {s: self.ret(s, 24) for s in ASSETS}
        ret1 = {s: self.ret(s, 1) for s in ASSETS}
        free = [
            s for s in ASSETS
            if s not in state.positions
            and s not in sold_this_bar
            and state.seq > self.cooldown_until[s]
            and state.close(s) is not None
        ]

        def place(sym, weight, sleeve):
            nonlocal budget
            order = self.sized_buy(state, sym, int(weight * equity), budget)
            if order is None:
                return False
            orders.append(order)
            self.pending_buy[sym] = sleeve
            budget -= order["notional_quote_units"]
            return True

        # Dip sleeve: deepest 24h falls that have stopped bleeding.
        dips = [
            s for s in free
            if ret24[s] is not None and ret24[s] <= DIP_DROP_24H
            and ret1[s] is not None and ret1[s] >= DIP_CALM_1H
        ]
        dips.sort(key=lambda s: (ret24[s], ASSETS.index(s)))
        bought = 0
        for sym in dips:
            if bought >= DIP_MAX_PER_BAR:
                break
            if place(sym, DIP_WEIGHT, "dip"):
                bought += 1
                free.remove(sym)

        # Trend sleeve: only in a broadly green tape, strongest names.
        green = sum(1 for s in ASSETS if ret24[s] is not None and ret24[s] > 0)
        if green >= TREND_BREADTH:
            leaders = [
                s for s in free
                if ret24[s] is not None and ret24[s] >= TREND_MIN_24H
            ]
            leaders.sort(key=lambda s: (-ret24[s], ASSETS.index(s)))
            placed = 0
            for sym in leaders:
                if placed >= TREND_MAX_ASSETS:
                    break
                if place(sym, TREND_WEIGHT, "trend"):
                    placed += 1
                    free.remove(sym)

        # Minimum-trade insurance: late, small, liquid probes. A held probe
        # still owes its exit fill, so count it towards the target.
        if self.scored_bar >= PROBE_START_BAR:
            probe_held = sum(
                1 for m in self.meta.values() if m["sleeve"] == "probe"
            )
            projected = self.trades + probe_held + len(orders)
            # Orders placed this bar will fill next bar; count them too.
            shortfall = PROBE_TARGET_TRADES - projected
            if shortfall > 0:
                pairs_needed = (shortfall + 1) // 2
                for sym in LIQUID:
                    if pairs_needed <= 0:
                        break
                    if sym not in free or sym in sold_this_bar:
                        continue
                    order = self.sized_buy(
                        state, sym, PROBE_USD * MICRO, budget, min_usd=50
                    )
                    if order is None:
                        continue
                    orders.append(order)
                    self.pending_buy[sym] = "probe"
                    budget -= order["notional_quote_units"]
                    free.remove(sym)
                    pairs_needed -= 1
        return orders

    # ---------- main callback ----------
    def on_batch(self, state, batch):
        self.observe(state, batch)
        if state.warming_up:
            return []
        sell_orders = self.exits(state)
        sold = {o["symbol"] for o in sell_orders}
        buy_orders = self.entries(state, sold)
        return sell_orders + buy_orders


BOT = Bot()
makefun_bars.run(BOT.on_batch)
