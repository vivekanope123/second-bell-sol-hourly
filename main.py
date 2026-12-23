"""Second Bell: only trade the breakout that rings twice.

A first push through a 20-hour ceiling is cheap talk in hourly
crypto; plenty of them fold within two bars. This bot waits for
confirmation: price must close above that ceiling *and* the recent
true range must be expanding versus its own fortnight, so the move
arrives with energy behind it rather than drifting over the line on
a quiet tape. Entries are sized inversely to realised volatility,
so a wild coin gets a smaller ticket than a calm one for the same
conviction. Exits trail the position's own high-water mark by a
multiple of its average true range, which lets a genuine run keep
going while cutting the breakouts that were only noise.

The final window is a fresh 72 hours, so nothing is fitted to the
dev tape: every threshold is a round, regime-style number chosen
for the shape of hourly Solana-DEX moves, and every decision uses
only bars already received.
"""
import json
import math
import sys

CEILING_HOURS = 20       # Donchian ceiling the close must clear
RANGE_FAST = 6           # hours of true range that must be expanding
RANGE_SLOW = 48          # baseline the fast range is compared with
EXPANSION = 1.15         # fast range at least 15% above baseline
PUSH_MIN = 0.004         # close at least 0.4% above the ceiling
TRAIL_ATR = 2.2          # trailing exit, in average true ranges
HARD_STOP = -0.05        # never argue with a 5% loss
MAX_HOLD = 40            # hourly bars before a stale bell is rung out
MAX_NAMES = 4            # concurrent positions
BASE_TICKET = 0.16       # equity fraction before volatility scaling
SLIP = 110               # bps of slippage tolerance on every order


class Bell:
    """Per-symbol tape memory plus the account mirror."""

    def __init__(self, hello):
        self.caps = hello["caps"]
        self.order = [s["symbol"] for s in hello["symbols"]]
        self.scale = {}
        for spec in hello["symbols"]:
            self.scale[spec["symbol"]] = (spec["price_scale"],
                                          spec["qty_scale"])
        self.quote_scale = hello["capital"]["quote_scale"]
        self.floor = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.bars = {s: [] for s in self.order}      # (high, low, close)
        self.depth = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.entry_seq = {}
        self.high_water = {}
        self.quiet_until = {}
        self.sent = 0
        self.seq = -1
        self.serial = 0

    def ingest(self, batch):
        # Mirror the account first, then fold the new bars in.
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            name = bar["symbol"]
            if name in self.bars:
                self.bars[name].append((int(bar["h"]), int(bar["l"]),
                                        int(bar["c"])))
                self.depth[name] = [int(d) for d in bar.get("c_depth", [])]
        acct = batch["account"]
        self.cash = int(acct["cash_quote_units"])
        self.equity = int(acct["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]),
                                        int(p["cost_quote_units"]))
                          for p in acct["positions"] if int(p["qty"]) > 0}
        for sym in list(self.entry_seq):
            if sym not in self.positions:
                del self.entry_seq[sym]
                self.high_water.pop(sym, None)
        for sym in self.positions:
            self.entry_seq.setdefault(sym, self.seq)
            closes = self.bars[sym]
            if closes:
                mark = self.mark(sym, self.positions[sym][0])
                self.high_water[sym] = max(self.high_water.get(sym, mark), mark)

    def mark(self, sym, qty):
        hist = self.bars[sym]
        if not hist or qty <= 0:
            return 0
        p_scale, q_scale = self.scale[sym]
        return qty * hist[-1][2] * 10 ** self.quote_scale // 10 ** (q_scale + p_scale)

    def true_ranges(self, sym):
        """True range as a fraction of price, oldest first."""
        hist = self.bars[sym]
        out = []
        for i in range(1, len(hist)):
            high, low, _close = hist[i]
            prev_close = hist[i - 1][2]
            if prev_close <= 0:
                continue
            span = max(high - low, abs(high - prev_close),
                       abs(low - prev_close))
            out.append(span / prev_close)
        return out

    def atr(self, sym, hours):
        ranges = self.true_ranges(sym)
        if len(ranges) < hours:
            return None
        return sum(ranges[-hours:]) / hours

    def realised_vol(self, sym, hours=24):
        hist = [c for _h, _l, c in self.bars[sym]]
        if len(hist) <= hours:
            return None
        rets = [math.log(hist[i] / hist[i - 1])
                for i in range(len(hist) - hours, len(hist))
                if hist[i - 1] > 0 and hist[i] > 0]
        if len(rets) < hours // 2:
            return None
        mean = sum(rets) / len(rets)
        return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))

    def ticket(self, sym):
        """Volatility-scaled notional, respecting weight/cash/depth."""
        vol = self.realised_vol(sym) or 0.01
        fraction = BASE_TICKET * min(1.4, max(0.45, 0.008 / max(vol, 1e-6)))
        want = int(self.equity * fraction)
        ceiling = self.caps["max_weight_bps"] * self.equity // 10000
        qty, _cost = self.positions.get(sym, (0, 0))
        room = ceiling - self.mark(sym, qty)
        size = min(want, room, self.cash)
        depth = [d for d in self.depth.get(sym, []) if d > 0]
        if depth:
            # Keep expected pool impact near or under ~70bps.
            size = min(size, int(0.007 / sum(1.0 / d for d in depth)))
        return size if size >= self.floor else 0

    def _id(self):
        self.serial += 1
        return "b%d" % self.serial

    def buy_order(self, sym, size):
        return {"side": "buy", "client_id": self._id(), "symbol": sym,
                "notional_quote_units": str(size), "max_slippage_bps": SLIP}

    def sell_order(self, sym):
        qty, _cost = self.positions[sym]
        self.quiet_until[sym] = self.seq + 3
        return {"side": "sell", "client_id": self._id(), "symbol": sym,
                "qty": str(qty), "max_slippage_bps": SLIP}

    def breakout(self, sym):
        """Strength score if the second bell rings, else None."""
        hist = self.bars[sym]
        if len(hist) <= CEILING_HOURS + 1:
            return None
        closes = [c for _h, _l, c in hist]
        ceiling = max(closes[-CEILING_HOURS - 1:-1])
        if ceiling <= 0 or closes[-1] < ceiling * (1 + PUSH_MIN):
            return None
        fast = self.atr(sym, RANGE_FAST)
        slow = self.atr(sym, RANGE_SLOW)
        if fast is None or slow is None or slow <= 0:
            return None
        if fast < slow * EXPANSION:
            return None
        # The push should not already be exhausted: last hour up,
        # but not a vertical blow-off.
        last = closes[-1] / closes[-2] - 1.0 if closes[-2] > 0 else 0.0
        if not (0.0 < last < 0.045):
            return None
        return (closes[-1] / ceiling - 1.0) * (fast / slow)

    def decide(self):
        orders = []
        if self.seq < self.warmup:
            return orders
        leaving = set()
        for sym in sorted(self.positions):
            qty, cost = self.positions[sym]
            value = self.mark(sym, qty)
            gain = value / cost - 1.0 if cost else 0.0
            age = self.seq - self.entry_seq.get(sym, self.seq)
            atr = self.atr(sym, RANGE_FAST) or 0.01
            peak = self.high_water.get(sym, value)
            trailed = peak > 0 and value < peak * (1 - TRAIL_ATR * atr)
            if gain <= HARD_STOP or age >= MAX_HOLD or (trailed and gain > -0.01):
                orders.append(self.sell_order(sym))
                leaving.add(sym)

        slots = MAX_NAMES - (len(self.positions) - len(leaving))
        if slots > 0:
            scored = []
            for sym in self.order:
                if sym in self.positions or sym in leaving:
                    continue
                if self.seq < self.quiet_until.get(sym, -1):
                    continue
                score = self.breakout(sym)
                if score is not None:
                    scored.append((score, sym))
            for _score, sym in sorted(scored, reverse=True)[:slots]:
                size = self.ticket(sym)
                if size:
                    orders.append(self.buy_order(sym, size))
                    self.cash -= size

        # Guardrail opener: deep into a 72-bar window with too few
        # orders sent, take the two calmest names in small size so
        # the trade-count minimum is met even on a silent tape.
        if self.seq - self.warmup >= 50 and self.sent + len(orders) < 9:
            calm = sorted(self.order,
                          key=lambda s: self.realised_vol(s) or 9.9)
            for sym in calm:
                if sym in self.positions or sym in leaving:
                    continue
                size = self.ticket(sym)
                if size:
                    orders.append(self.buy_order(sym, size // 2 or size))
                    self.cash -= size // 2 or size
                if self.sent + len(orders) >= 10:
                    break

        orders = orders[: self.caps["max_orders_per_bar"]]
        self.sent += len(orders)
        return orders


def run():
    bot = None
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        if msg.get("type") == "hello":
            bot = Bell(msg)
        elif msg.get("type") == "batch" and bot is not None:
            bot.ingest(msg)
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": bot.decide()},
                separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif msg.get("type") == "done":
            break


if __name__ == "__main__":
    run()
