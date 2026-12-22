"""Hourly bars bot: breadth-and-wick capitulation recycle with a trend core.

The final is seventy-two forward hourly bars, so this entry does not fit a
schedule to the practice window. It combines three causal flow events that
can recur in an unseen window:

1. A systemic washout: at least four of the seven assets are down three
   percent or more over twenty-four hours and a high-beta asset has either
   an eight-hour and twenty-four-hour dip or a six percent drawdown from
   its twenty-four-hour high.
2. A wick reclaim: the same dip with a lower wick of at least 0.6 percent,
   evidence that sellers pushed price down inside the bar and buyers took
   it back before the close.
3. A deep capitulation: more than ten percent under the twenty-four-hour
   high and already rising over three hours.

Dip positions use the full twenty-five percent weight cap, a six percent
hard stop, a five or seven percent take-profit depending on washout depth,
and a twenty-six hour time exit. A small fifteen percent majors core keeps
some exposure if the final window simply rises. When the equal-weight
basket confirms strength over twelve hours, checked every twelve bars,
the bot scales toward seventy percent gross; that sleeve has no fixed
take-profit and is cut if the basket rolls over. A ten percent equity
brake sits well inside the twenty-five percent drawdown guardrail.

Trade-count insurance is based on filled orders, not orders sent. Late in
the window it adds four small round trips if filled trades plus open
positions would otherwise risk missing the eight-trade minimum.

Protocol: agent-fun/bars-replay/v1 through the vendored shim. The hello
message names the symbols and caps, each batch carries new bars and fills,
and the reply is the orders decided on that bar, filling at the next bar's
open. Deterministic: no clock, no environment, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

HIGH_BETA = ("FARTCOIN", "POPCAT", "RAY", "SOL", "WIF")
CORE_SYMBOLS = ("SOL", "WETH", "JITOSOL", "RAY")
CORE_GROSS = 0.15
SLOT = 0.25
MAX_POS = 7
DIP_8H = -0.03
DIP_24H = -0.04
WASH_MIN = 0.06
DEEP_WASH = 0.10
WICK_MIN = 0.006
BREADTH_MIN = 4
BREADTH_DIP = -0.03
R1_FLOOR = -0.015
R3_FLOOR = -0.03
STOP = 0.06
TAKE = 0.05
DEEP_TAKE = 0.07
MAX_HOLD = 26
BRAKE = 0.10
UP_B12 = 0.01
UP_GROSS = 0.70
CHECK_EVERY = 12
BUY_SLIP_BPS = 300
SELL_SLIP_BPS = 500
INSURANCE_AGES = (54, 64)
INSURANCE_PROJECTED_MIN = 12


class Bot:
    def __init__(self):
        self.closes = {}
        self.highs = {}
        self.lows = {}
        self.entry_age = {}
        self.entry_wash = {}
        self.sleeve = set()
        self.insurance_held = {}
        self.filled_trades = 0
        self.peak_equity = None
        self.halted = False

    def record(self, batch):
        for bar in batch["bars"]:
            sym = bar["symbol"]
            self.closes.setdefault(sym, []).append(int(bar["c"]))
            self.highs.setdefault(sym, []).append(int(bar["h"]))
            self.lows.setdefault(sym, []).append(int(bar["l"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1

    def trailing(self, sym, bars):
        hist = self.closes.get(sym, [])
        if len(hist) <= bars or hist[-1 - bars] <= 0:
            return 0.0
        return hist[-1] / hist[-1 - bars] - 1.0

    def basket_ret(self, symbols, bars):
        vals = []
        for sym in symbols:
            if len(self.closes.get(sym, [])) > bars:
                vals.append(self.trailing(sym, bars))
        return sum(vals) / len(vals) if vals else 0.0

    def position_value(self, state, sym):
        held = state.positions.get(sym)
        return state.value(sym, held.qty) if held else 0

    def on_batch(self, state, batch):
        self.record(batch)
        if state.warming_up:
            return []
        symbols = [item["symbol"] for item in state.hello["symbols"]]
        age = state.seq - state.warmup_bars
        equity = state.equity
        if self.peak_equity is None:
            self.peak_equity = equity
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown > BRAKE:
            self.halted = True
        elif self.halted and drawdown < BRAKE * 0.35:
            self.halted = False

        orders = []
        if age == 0 and not self.halted:
            for sym in CORE_SYMBOLS:
                if sym in symbols and state.close(sym) is not None:
                    orders.append({
                        "side": "buy",
                        "symbol": sym,
                        "notional_quote_units": int(CORE_GROSS * 0.25 * equity),
                        "max_slippage_bps": BUY_SLIP_BPS,
                    })
                    self.sleeve.add(sym)
                    self.entry_age[sym] = age
            return orders

        b12 = self.basket_ret(symbols, 12)
        b24 = self.basket_ret(symbols, 24)
        selling = set()

        for sym in symbols:
            held = state.positions.get(sym)
            if held is None or held.qty <= 0:
                continue
            value = self.position_value(state, sym)
            ret = value / held.cost - 1.0 if held.cost else 0.0
            held_bars = age - self.entry_age.get(sym, age)
            reason = None
            if sym in self.insurance_held and age - self.insurance_held[sym] >= 3:
                reason = "insurance"
            elif self.halted:
                reason = "brake"
            elif ret < -STOP:
                reason = "stop"
            elif sym not in self.sleeve:
                target = DEEP_TAKE if self.entry_wash.get(sym, 0.0) >= DEEP_WASH else TAKE
                if ret >= target:
                    reason = "take"
                elif held_bars >= MAX_HOLD:
                    reason = "time"
            elif age >= CHECK_EVERY and age % CHECK_EVERY == 0 and b12 < -0.005:
                reason = "sleeve-cut"
            if reason and held_bars >= 2:
                orders.append({
                    "side": "sell",
                    "symbol": sym,
                    "qty": held.qty,
                    "max_slippage_bps": SELL_SLIP_BPS,
                })
                selling.add(sym)

        if not self.halted:
            breadth = sum(1 for sym in symbols if self.trailing(sym, 24) <= BREADTH_DIP)
            candidates = []
            if age >= 6:
                for sym in HIGH_BETA:
                    if sym not in symbols or sym in state.positions or sym in selling:
                        continue
                    hist = self.closes.get(sym, [])
                    if len(hist) < 7:
                        continue
                    high24 = max(self.highs[sym][-24:])
                    wash = 1.0 - hist[-1] / high24 if high24 else 0.0
                    r1 = self.trailing(sym, 1)
                    r3 = self.trailing(sym, 3)
                    r8 = self.trailing(sym, 8)
                    r24 = self.trailing(sym, 24)
                    dip_ok = r8 <= DIP_8H and r24 <= DIP_24H
                    wash_ok = wash >= WASH_MIN
                    lower_wick = (min(hist[-1], hist[-2]) - self.lows[sym][-1]) / hist[-1]
                    breadth_ok = breadth >= BREADTH_MIN and (dip_ok or wash_ok)
                    wick_ok = lower_wick >= WICK_MIN and (dip_ok or wash_ok)
                    deep_ok = wash >= DEEP_WASH and r3 > 0.0
                    if (breadth_ok or wick_ok or deep_ok) and r1 > R1_FLOOR and r3 > R3_FLOOR:
                        score = (b24 - r24) + 0.5 * wash + 0.25 * max(r3, 0.0)
                        candidates.append((score, sym, wash))
            candidates.sort(reverse=True)
            open_count = sum(1 for sym in symbols if sym in state.positions and sym not in selling)
            slots = MAX_POS - open_count
            spent = 0
            for _score, sym, wash in candidates:
                if slots <= 0:
                    break
                spend = int(min(SLOT * equity, state.cash - spent))
                room = int(0.25 * equity) - self.position_value(state, sym)
                spend = min(spend, max(room, 0))
                if spend > 200_000_000:
                    orders.append({
                        "side": "buy",
                        "symbol": sym,
                        "notional_quote_units": spend,
                        "max_slippage_bps": BUY_SLIP_BPS,
                    })
                    spent += spend
                    slots -= 1
                    self.entry_age[sym] = age
                    self.entry_wash[sym] = wash

            if age >= CHECK_EVERY and age % CHECK_EVERY == 0 and b12 > UP_B12:
                gross_now = sum(self.position_value(state, sym) for sym in symbols) / equity if equity else 0.0
                if gross_now < UP_GROSS:
                    spent = sum(order.get("notional_quote_units", 0) for order in orders)
                    for sym in symbols:
                        if sym in selling or state.close(sym) is None:
                            continue
                        current = self.position_value(state, sym) / equity if equity else 0.0
                        want = UP_GROSS / len(symbols)
                        if want > current + 0.03:
                            spend = int((want - current) * equity)
                            room = int(0.25 * equity) - self.position_value(state, sym)
                            spend = min(spend, max(room, 0), state.cash - spent)
                            if spend > 0:
                                orders.append({
                                    "side": "buy",
                                    "symbol": sym,
                                    "notional_quote_units": spend,
                                    "max_slippage_bps": BUY_SLIP_BPS,
                                })
                                spent += spend
                                self.sleeve.add(sym)
                                if sym not in self.entry_age:
                                    self.entry_age[sym] = age

            projected_trades = self.filled_trades + len(state.positions)
            if age in INSURANCE_AGES and projected_trades < INSURANCE_PROJECTED_MIN:
                bought = 0
                for sym in symbols:
                    if bought >= 4:
                        break
                    if sym not in state.positions and sym not in selling and state.cash > int(0.02 * equity):
                        orders.append({
                            "side": "buy",
                            "symbol": sym,
                            "notional_quote_units": int(0.02 * equity),
                            "max_slippage_bps": BUY_SLIP_BPS,
                        })
                        self.insurance_held[sym] = age
                        self.entry_age[sym] = age
                        bought += 1

        for order in orders:
            if order["side"] == "sell":
                self.sleeve.discard(order["symbol"])
                self.insurance_held.pop(order["symbol"], None)
                self.entry_wash.pop(order["symbol"], None)
        orders.sort(key=lambda order: 0 if order["side"] == "sell" else 1)
        cap = state.hello["caps"]["max_orders_per_bar"]
        return orders[:cap]


BOT = Bot()

if __name__ == "__main__":
    makefun_bars.run(BOT.on_batch)
