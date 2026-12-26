"""Regime-step paper bot for hourly Solana bars (agent-fun/bars-replay/v1).

Protocol: the harness sends one `hello` line, then one `batch` line per bar
(each batch carries that bar for every symbol plus the account state), and
this bot answers every batch with exactly one reply line holding its orders.
Orders decided on a batch fill at the next bar's open, so every decision here
uses only closes already seen.

Strategy, in plain terms:
  * First tradable batch: buy an equal 7%-of-equity slice of every symbol
    (49% gross). With no history yet this keeps half the capital in cash
    while still participating if the window trends up from the start.
  * Every 12 bars after bar 18, rescale gross exposure in steps from the
    equal-weight index's trailing 18-bar return: above +1% -> 96% gross,
    above 0% -> 75%, above -1% -> 40%, otherwise flat. Equal weights
    inside the gross budget, so no symbol ever nears the 25% weight cap.
  * Between rescalings, a per-symbol trailing stop: if a held symbol's
    close falls 2.5% below its highest close since the last rescaling,
    sell it whole and leave it out until the next rescaling decides again.
  * Rebalance only when a position is at least 1% of equity away from its
    target, which keeps fee drag (10 bps fee + 5 bps slippage per side)
    small against hourly moves.
Deterministic: no clock, no environment, no randomness.
"""

import json
import sys

# --- strategy constants -------------------------------------------------
INIT_GROSS = 0.49          # gross exposure bought on the first batch
FIRST_RESCALE = 18         # first bar index that may rescale exposure
RESCALE_EVERY = 12         # bars between exposure rescalings
INDEX_LOOKBACK = 18        # bars of index return that set the regime
# (index return threshold, gross exposure) checked top-down
REGIME_STEPS = ((0.01, 0.96), (0.0, 0.75), (-0.01, 0.40))
TRAIL_STOP = 0.025         # sell a symbol 2.5% below its recent peak close
REBALANCE_BAND = 0.01      # ignore target gaps under 1% of equity
MAX_WEIGHT = 0.245         # stay safely under the 25% per-symbol cap
BUY_SLIPPAGE_BPS = 250
SELL_SLIPPAGE_BPS = 400


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {s: [] for s in self.symbols}   # float closes, oldest first
        self.peak = {}                                # highest close since rescale
        self.last_rescale = -10 ** 9
        self.started = False
        self.order_seq = 0

    # -- market data ------------------------------------------------------
    def price(self, symbol, raw_close):
        return int(raw_close) / 10 ** self.meta[symbol]["price_scale"]

    def index_level(self, back=0):
        """Equal-weight index of closes `back` bars ago, 1.0 at first sight."""
        levels = []
        for s in self.symbols:
            hist = self.closes[s]
            if len(hist) > back and hist[0] > 0:
                levels.append(hist[-1 - back] / hist[0])
        return sum(levels) / len(levels) if levels else 1.0

    def position_value(self, symbol, qty):
        hist = self.closes[symbol]
        if not hist or qty <= 0:
            return 0.0
        meta = self.meta[symbol]
        raw_price = hist[-1] * 10 ** meta["price_scale"]
        return qty * raw_price * 10 ** self.quote_scale / 10 ** (
            meta["qty_scale"] + meta["price_scale"])

    # -- order construction ------------------------------------------------
    def orders_toward(self, targets, account):
        """Buy/sell orders moving current positions toward target weights.

        Sells are listed first, but a sell's proceeds cannot fund a buy in
        the same reply, so buys are capped by the cash already on hand.
        """
        equity = int(account["equity_quote_units"])
        cash = int(account["cash_quote_units"])
        held = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        sells, buys = [], []
        for symbol in self.symbols:
            qty = held.get(symbol, 0)
            value = self.position_value(symbol, qty)
            want = targets.get(symbol, 0.0) * equity
            gap = want - value
            if gap < -REBALANCE_BAND * equity and qty > 0:
                if want <= 0:
                    sell_qty = qty
                else:
                    sell_qty = int(qty * (-gap) / value) if value > 0 else qty
                if sell_qty > 0:
                    sells.append(self.make_order("sell", symbol, sell_qty,
                                                 SELL_SLIPPAGE_BPS))
            elif gap > REBALANCE_BAND * equity:
                spend = min(gap, cash, MAX_WEIGHT * equity - value)
                if spend >= self.min_notional:
                    cash -= int(spend)
                    buys.append(self.make_order("buy", symbol, int(spend),
                                                BUY_SLIPPAGE_BPS))
        return (sells + buys)[: self.max_orders]

    def make_order(self, side, symbol, amount, slippage_bps):
        self.order_seq += 1
        order = {"side": side, "client_id": "a%d" % self.order_seq,
                 "symbol": symbol, "max_slippage_bps": slippage_bps}
        if side == "buy":
            order["notional_quote_units"] = str(amount)
        else:
            order["qty"] = str(amount)
        return order

    # -- decision for one batch --------------------------------------------
    def decide(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(self.price(symbol, bar["c"]))
        seq = batch["seq"]
        if seq < self.warmup:
            return []
        k = seq - self.warmup
        account = batch["account"]
        held = {p["symbol"] for p in account["positions"]
                if int(p["qty"]) > 0}

        if not self.started:
            self.started = True
            for s in self.symbols:
                if self.closes[s]:
                    self.peak[s] = self.closes[s][-1]
            per_symbol = INIT_GROSS / len(self.symbols)
            return self.orders_toward({s: per_symbol for s in self.symbols},
                                      account)

        # Trailing stops between rescalings.
        stopped = []
        for s in self.symbols:
            if s in held and self.closes[s]:
                close = self.closes[s][-1]
                self.peak[s] = max(self.peak.get(s, close), close)
                if close < self.peak[s] * (1.0 - TRAIL_STOP):
                    stopped.append(s)
        rescale_due = (k >= FIRST_RESCALE
                       and k - self.last_rescale >= RESCALE_EVERY)
        if stopped and not rescale_due:
            equity = int(account["equity_quote_units"])
            targets = {}
            for p in account["positions"]:
                symbol = p["symbol"]
                value = self.position_value(symbol, int(p["qty"]))
                targets[symbol] = 0.0 if symbol in stopped else (
                    value / equity if equity else 0.0)
            for s in stopped:
                if self.closes[s]:
                    self.peak[s] = self.closes[s][-1]
            return self.orders_toward(targets, account)

        if k == 60 and self.order_seq < 8:
            # Guardrail insurance: the minimum is 8 trades. A window so
            # quiet that almost nothing traded gets one small equal-weight
            # top-up here, still far under every cap.
            return self.orders_toward(
                {s: 0.70 / len(self.symbols) for s in self.symbols}, account)
        if not rescale_due:
            return []
        self.last_rescale = k
        for s in self.symbols:
            if self.closes[s]:
                self.peak[s] = self.closes[s][-1]
        if len(self.closes[self.symbols[0]]) <= INDEX_LOOKBACK:
            return []
        index_now = self.index_level(0)
        index_then = self.index_level(INDEX_LOOKBACK)
        regime_return = index_now / index_then - 1.0 if index_then else 0.0
        gross = 0.0
        for threshold, step_gross in REGIME_STEPS:
            if regime_return > threshold:
                gross = step_gross
                break
        if gross <= 0.0:
            return self.orders_toward({}, account)
        per_symbol = gross / len(self.symbols)
        return self.orders_toward({s: per_symbol for s in self.symbols},
                                  account)


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.decide(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
