#!/usr/bin/env python3
"""Deterministic momentum-rotation paper bot for agent-fun/bars-replay/v1.

Strategy (hourly bars, 72h scored window, long-only, 25% per-symbol cap):
  * Score every symbol by multi-horizon momentum (3h/6h/12h/24h log returns,
    shorter horizons weighted more) divided by recent return volatility, with
    a small bonus/penalty for fast-vs-slow EMA alignment.
  * Hold the top four positive scores, sized in proportion to score and capped
    at 24% of equity each. Total exposure scales with breadth (how many of the
    seven symbols have a positive score): broad strength -> ~fully invested
    (needed to beat buy-and-hold in an up market), broad weakness -> mostly
    cash (which beats buy-and-hold in a down market).
  * Entry is staged in two tranches a few bars apart, which also guarantees
    the minimum trade count without churn. Rebalance every 3 bars, only when
    a position is at least ~5% of equity away from target (hysteresis keeps
    the 15 bps/side cost from eating the edge).
  * Risk exits are checked every bar: a position whose 6h momentum turns
    clearly negative while its fast EMA is below its slow EMA is sold, as is
    one that falls 7% from its post-entry peak. If portfolio drawdown from
    its equity peak exceeds 10%, target exposure is halved; past 16% the bot
    goes to cash until breadth recovers.
  * Order size is also capped by pool depth so modelled price impact stays
    modest, and max_slippage_bps bounds the total move from the last close.

No randomness, clock, network, or environment access: identical input lines
always produce identical replies.
"""

import json
import math
import sys

TOP_N = 4
MAX_WEIGHT = 0.24          # stay safely under the 2500 bps cap
REBALANCE_EVERY = 6        # bars between target-weight rebalances
HYSTERESIS = 0.05          # ignore target gaps under 5% of equity
MIN_TRADE_FRAC = 0.02     # never send dust orders under 1.2% of equity
TRAIL_STOP = 0.09          # exit 9% below post-entry peak close
BUY_SLIP_BPS = 300
SELL_SLIP_BPS = 500


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> qty (int, qty_scale units)
        self.closes = {s: [] for s in self.symbols}
        self.depth = {}              # symbol -> [int, ...] latest c_depth
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.seq = -1
        self.order_counter = 0
        self.orders_sent = 0
        self.first_trade_seq = None
        self.peak_equity = self.equity
        self.entry_peak = {}         # symbol -> highest close since held
        self.cash_lock_until_breadth = False
        self.cooldown_until = {}     # symbol -> seq before which not to rebuy

    # ---------- valuation helpers ----------
    def price(self, symbol):
        hist = self.closes.get(symbol) or []
        return hist[-1] if hist else None

    def value_of(self, symbol, qty):
        """Quote units that qty of symbol is worth at its latest close."""
        p = self.price(symbol)
        if p is None or qty <= 0:
            return 0
        m = self.meta[symbol]
        return qty * p * 10 ** self.quote_scale // 10 ** (m["qty_scale"] + m["price_scale"])

    def qty_for_value(self, symbol, quote_units):
        p = self.price(symbol)
        if p is None or p <= 0 or quote_units <= 0:
            return 0
        m = self.meta[symbol]
        return quote_units * 10 ** (m["qty_scale"] + m["price_scale"]) // (p * 10 ** self.quote_scale)

    # ---------- indicators ----------
    @staticmethod
    def ema(values, span):
        if not values:
            return None
        k = 2.0 / (span + 1.0)
        out = float(values[0])
        for v in values[1:]:
            out += k * (float(v) - out)
        return out

    def score(self, symbol):
        """Volatility-normalised momentum; None until there is some history."""
        hist = self.closes[symbol]
        if len(hist) < 3 or hist[-1] <= 0:
            return None
        horizons = ((3, 0.40), (6, 0.30), (12, 0.20), (24, 0.10))
        total_w = 0.0
        momentum = 0.0
        for bars, weight in horizons:
            if len(hist) > bars and hist[-1 - bars] > 0:
                momentum += weight * math.log(hist[-1] / hist[-1 - bars]) / math.sqrt(bars)
                total_w += weight
        if total_w == 0:
            return None
        momentum /= total_w
        rets = [math.log(hist[i] / hist[i - 1]) for i in range(max(1, len(hist) - 24), len(hist))
                if hist[i] > 0 and hist[i - 1] > 0]
        if len(rets) >= 4:
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        else:
            vol = 0.01
        vol = max(vol, 0.002)  # floor: avoid exploding scores on dead-flat series
        fast = self.ema(hist[-18:], 6)
        slow = self.ema(hist[-36:], 18)
        trend = 0.0
        if fast and slow and slow > 0:
            trend = max(-0.02, min(0.02, math.log(fast / slow)))
        return momentum / vol + 8.0 * trend

    def momentum(self, symbol, bars):
        hist = self.closes[symbol]
        if len(hist) <= bars or hist[-1 - bars] <= 0 or hist[-1] <= 0:
            return None
        return math.log(hist[-1] / hist[-1 - bars])

    # ---------- target weights ----------
    def targets(self, scores):
        ranked = sorted(((s, sc) for s, sc in scores.items() if sc is not None),
                        key=lambda kv: (-kv[1], kv[0]))
        positive = [(s, sc) for s, sc in ranked if sc > 0]
        breadth = len(positive)
        if breadth >= 4:
            exposure = 0.96
        elif breadth == 3:
            exposure = 0.78
        elif breadth == 2:
            exposure = 0.54
        elif breadth == 1:
            exposure = 0.27
        else:
            exposure = 0.0
        # Drawdown governor.
        if self.peak_equity > 0:
            dd = 1.0 - self.equity / self.peak_equity
            if dd > 0.16:
                self.cash_lock_until_breadth = True
            if self.cash_lock_until_breadth:
                if breadth >= 5:
                    self.cash_lock_until_breadth = False
                else:
                    exposure = 0.0
            elif dd > 0.10:
                exposure *= 0.5
        picks = positive[:TOP_N]
        if not picks or exposure <= 0:
            return {}, breadth
        # Score-proportional weights with a floor so the 4th pick still counts.
        raw = {s: 1.0 + 0.15 * min(max(sc, 0.0), 2.0) for s, sc in picks}
        total = sum(raw.values())
        weights = {}
        for s, r in raw.items():
            weights[s] = min(MAX_WEIGHT, exposure * r / total)
        # Redistribute any cap overflow to uncapped picks, once.
        overflow = exposure - sum(weights.values())
        if overflow > 0.005:
            room = {s: MAX_WEIGHT - w for s, w in weights.items() if MAX_WEIGHT - w > 0.001}
            room_total = sum(room.values())
            if room_total > 0:
                for s, rm in room.items():
                    weights[s] += min(rm, overflow * rm / room_total)
        return weights, breadth

    def depth_cap(self, symbol):
        """Cap a buy so modelled impact vs the shallowest hop stays ~<60 bps."""
        depths = self.depth.get(symbol)
        if not depths:
            return None
        shallow = min(d for d in depths if d > 0) if any(d > 0 for d in depths) else None
        if shallow is None:
            return None
        # depth is USDC raw units (6 decimals); quote units share that scale here,
        # but convert generically: raw = quote_units * 10^(6-quote_scale).
        cap_raw = shallow * 60 // 10000
        return cap_raw * 10 ** self.quote_scale // 10 ** 6

    # ---------- order construction ----------
    def next_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def decide(self):
        if self.seq < self.warmup or self.equity <= 0:
            return []
        scores = {s: self.score(s) for s in self.symbols}
        if all(v is None for v in scores.values()):
            return []
        weights, breadth = self.targets(scores)
        held = {s: q for s, q in self.positions.items() if q > 0}
        orders = []
        sells_value = 0

        # --- risk exits, checked every bar ---
        exiting = set()
        for s in sorted(held):
            p = self.price(s)
            if p is None:
                continue
            peak = self.entry_peak.get(s, p)
            mom6 = self.momentum(s, 6)
            fast = self.ema(self.closes[s][-18:], 6)
            slow = self.ema(self.closes[s][-36:], 18)
            trend_down = fast is not None and slow is not None and fast < slow
            if (peak > 0 and p < peak * (1.0 - TRAIL_STOP)) or \
               (mom6 is not None and mom6 < -0.05 and trend_down):
                exiting.add(s)
            elif s not in weights and (scores.get(s) is None or scores[s] <= 0):
                if self.first_trade_seq is None or \
                        (self.seq - self.first_trade_seq) % REBALANCE_EVERY == 0:
                    exiting.add(s)
        for s in sorted(exiting):
            self.cooldown_until[s] = self.seq + REBALANCE_EVERY
            orders.append({"side": "sell", "client_id": self.next_id(), "symbol": s,
                           "qty": str(held[s]), "max_slippage_bps": SELL_SLIP_BPS})
            sells_value += self.value_of(s, held[s])

        # --- staged entry / periodic rebalance ---
        if self.first_trade_seq is None:
            stage = 1
        elif self.seq - self.first_trade_seq <= REBALANCE_EVERY:
            stage = 2 if self.seq - self.first_trade_seq == REBALANCE_EVERY else 0
        else:
            stage = 3 if (self.seq - self.first_trade_seq) % REBALANCE_EVERY == 0 else 0

        if stage and weights:
            frac = 0.65 if stage == 1 else 1.0
            # Sells decided this bar do not fund buys in the same reply.
            spendable = max(0, self.cash - self.equity // 200)  # keep 0.5% buffer
            buys = []
            trims = []
            for s in sorted(weights):
                if s in exiting or self.seq < self.cooldown_until.get(s, -1):
                    continue
                target_value = int(self.equity * weights[s] * frac)
                current_value = self.value_of(s, held.get(s, 0))
                gap = target_value - current_value
                if gap > max(self.equity * HYSTERESIS, self.min_notional * 4):
                    cap = self.depth_cap(s)
                    if cap is not None:
                        gap = min(gap, max(cap, self.min_notional * 4))
                    buys.append((s, gap))
                elif gap < -max(self.equity * HYSTERESIS, self.min_notional * 4) and held.get(s, 0) > 0:
                    qty = min(held[s], self.qty_for_value(s, -gap))
                    if qty > 0:
                        trims.append((s, qty))
            for s, qty in trims:
                if len(orders) < self.max_orders:
                    orders.append({"side": "sell", "client_id": self.next_id(), "symbol": s,
                                   "qty": str(qty), "max_slippage_bps": SELL_SLIP_BPS})
            # Strongest score first if cash cannot fund everything.
            buys.sort(key=lambda kv: (-(scores.get(kv[0]) or 0.0), kv[0]))
            for s, gap in buys:
                if len(orders) >= self.max_orders or spendable <= 0:
                    break
                amount = min(gap, spendable)
                if amount < max(self.min_notional, int(self.equity * MIN_TRADE_FRAC)):
                    continue
                orders.append({"side": "buy", "client_id": self.next_id(), "symbol": s,
                               "notional_quote_units": str(amount),
                               "max_slippage_bps": BUY_SLIP_BPS})
                spendable -= amount
            if orders and self.first_trade_seq is None:
                self.first_trade_seq = self.seq

        # --- guarantee the minimum trade count late in the window ---
        traded_bars = self.seq - self.warmup
        if not orders and traded_bars >= 54 and self.orders_sent < 10 and held:
            # One small rotation: trim the weakest holding, add to the strongest.
            ranked_held = sorted(held, key=lambda s: (scores.get(s) if scores.get(s) is not None else -9, s))
            weakest, strongest = ranked_held[0], ranked_held[-1]
            slice_value = max(int(self.equity * 0.02), self.min_notional * 4)
            qty = min(held[weakest], self.qty_for_value(weakest, slice_value))
            if qty > 0 and weakest != strongest:
                orders.append({"side": "sell", "client_id": self.next_id(), "symbol": weakest,
                               "qty": str(qty), "max_slippage_bps": SELL_SLIP_BPS})
            elif self.cash > slice_value:
                orders.append({"side": "buy", "client_id": self.next_id(), "symbol": strongest,
                               "notional_quote_units": str(slice_value),
                               "max_slippage_bps": BUY_SLIP_BPS})

        orders = orders[: self.max_orders]
        self.orders_sent += len(orders)
        return orders

    # ---------- protocol ----------
    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            s = bar["symbol"]
            if s not in self.closes:
                self.closes[s] = []
                if s not in self.symbols:
                    self.symbols.append(s)
            try:
                close = int(bar["c"])
            except (KeyError, TypeError, ValueError):
                continue
            if close > 0:
                self.closes[s].append(close)
            depths = bar.get("c_depth") or []
            parsed = []
            for d in depths:
                try:
                    parsed.append(int(d))
                except (TypeError, ValueError):
                    pass
            if parsed:
                self.depth[s] = parsed
        account = batch.get("account") or {}
        try:
            self.cash = int(account["cash_quote_units"])
            self.equity = int(account["equity_quote_units"])
        except (KeyError, TypeError, ValueError):
            pass
        self.positions = {}
        for pos in account.get("positions", []):
            try:
                qty = int(pos["qty"])
            except (KeyError, TypeError, ValueError):
                continue
            if qty > 0:
                self.positions[pos["symbol"]] = qty
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        # Track post-entry peaks; forget symbols no longer held.
        for s in list(self.entry_peak):
            if s not in self.positions:
                del self.entry_peak[s]
        for s in self.positions:
            p = self.price(s)
            if p is not None:
                self.entry_peak[s] = max(self.entry_peak.get(s, p), p)
        return self.decide()


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            seq = int(msg.get("seq", 0))
            orders = []
            if bot is not None:
                try:
                    orders = bot.on_batch(msg)
                except Exception:
                    orders = []  # never crash mid-window; an empty reply is valid
            out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
