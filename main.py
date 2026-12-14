#!/usr/bin/env python3
"""Paper-only pump.fun replay bot (agent-fun/replay/v2).

Reads hello/batch/done NDJSON on stdin, replies one {"type":"reply","seq":...,
"orders":[...]} line per batch. No network, no clock, no randomness: the same
tape always produces the same orders. All trading is simulated by the harness;
this program never touches real funds or a wallet.

Strategy in one paragraph: curve fees (~1.25% a side) plus a per-order tx fee
mean a round trip needs roughly a 3% favourable move just to break even, and
orders fill two slots after they are decided, so this bot trades rarely and
asymmetrically. A surge sleeve buys confirmed momentum (strong ~120-slot rise,
buy-dominated recent flow from several distinct buyers, not a vertical blowoff)
with a trailing take-profit to keep tail upside. A drift sleeve buys calm,
liquid coins approaching graduation. Tiny sampler tickets on calm liquid coins
run only until enough distinct coins have been round-tripped to satisfy the
competition guardrail. Every sleeve has a stop-loss and a time exit; sizes stay
under the 100bps-of-real-reserve order cap and at most five positions are open.
"""

import json
import sys
from bisect import bisect_left
from collections import deque

LAMPORTS = 1_000_000_000
HISTORY_SLOTS = 1600          # price/flow memory per coin
SURGE_SIZE = 0.22             # SOL, before the reserve cap
DRIFT_SIZE = 0.35
SAMPLE_SIZE = 0.018
SAMPLE_TARGET = 24            # distinct coins bought via the sampler
MAX_ENTRIES_PER_MINT = 2
COOLDOWN_SLOTS = 900
STOP_BUYING_AFTER = 50_000    # elapsed slots (~5.5h of a 6h window)
FORCE_EXIT_AFTER = 53_800


class Coin:
    __slots__ = ("mint", "real", "price", "complete", "last_slot",
                 "hist_slots", "hist_prices", "flow")

    def __init__(self, mint):
        self.mint = mint
        self.real = 0.0               # real quote reserves, SOL
        self.price = 0.0              # SOL per token (virtual reserves ratio)
        self.complete = False
        self.last_slot = -1
        self.hist_slots = []
        self.hist_prices = []
        self.flow = deque()           # (slot, is_buy, sol, user)

    def observe(self, slot, v_quote, v_token, real_quote):
        if v_token > 0 and v_quote > 0:
            self.price = v_quote / v_token
        self.real = real_quote / LAMPORTS
        self.last_slot = slot
        if self.price > 0 and (not self.hist_slots or self.hist_slots[-1] != slot):
            self.hist_slots.append(slot)
            self.hist_prices.append(self.price)
        cutoff = slot - HISTORY_SLOTS
        drop = bisect_left(self.hist_slots, cutoff)
        if drop:
            del self.hist_slots[:drop]
            del self.hist_prices[:drop]
        while self.flow and self.flow[0][0] < cutoff:
            self.flow.popleft()

    def momentum(self, slot, span):
        """Fractional price change over roughly `span` slots, or None."""
        if not self.hist_slots or self.price <= 0:
            return None
        idx = bisect_left(self.hist_slots, slot - span)
        if idx >= len(self.hist_slots):
            return None
        # The reference point must actually be old enough to mean `span`.
        if self.hist_slots[idx] > slot - span // 2:
            return None
        ref = self.hist_prices[idx]
        if ref <= 0:
            return None
        return self.price / ref - 1.0

    def flow_stats(self, slot, span):
        buy_sol = sell_sol = biggest_buy = 0.0
        buyers = set()
        for f_slot, is_buy, sol, user in self.flow:
            if f_slot < slot - span:
                continue
            if is_buy:
                buy_sol += sol
                buyers.add(user)
                if sol > biggest_buy:
                    biggest_buy = sol
            else:
                sell_sol += sol
        total = buy_sol + sell_sol
        share = buy_sol / total if total > 0 else 0.0
        # Fraction of buy flow from the single largest buy: a move one wallet
        # made alone is one wallet away from reversing.
        concentration = biggest_buy / buy_sol if buy_sol > 0 else 1.0
        return buy_sol, sell_sol, share, len(buyers), concentration


class Position:
    __slots__ = ("mint", "sleeve", "entry_slot", "entry_price", "peak_price",
                 "cost_sol")

    def __init__(self, mint, sleeve, entry_slot, entry_price, cost_sol):
        self.mint = mint
        self.sleeve = sleeve
        self.entry_slot = entry_slot
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.cost_sol = cost_sol


# sleeve -> (take_profit, stop_loss, trail_arm, trail_giveback, max_hold_slots)
EXITS = {
    "surge": (0.38, -0.11, 0.14, 0.09, 600),
    "drift": (0.16, -0.065, 0.08, 0.05, 900),
    "sample": (0.055, -0.045, 9.9, 9.9, 240),
}


class Bot:
    def __init__(self, hello):
        caps = hello.get("caps", {})
        self.max_open = int(caps.get("max_open_positions", 5))
        self.max_order_bps = int(caps.get("max_order_bps_of_real_reserve", 100))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))
        fees = hello.get("fees", {})
        self.tx_fee = (int(fees.get("base_fee_lamports", 5000))
                       + int(fees.get("priority_fee_lamports", 100000)))
        self.cash = int(hello.get("capital", {}).get("lamports", 10 * LAMPORTS))
        self.coins = {}
        self.positions = {}       # mint -> Position (filled buys)
        self.holdings = {}        # mint -> token_amount from account
        self.pending = {}         # client_id -> order dict + sleeve
        self.pending_mints = set()
        self.entries = {}         # mint -> filled buy count
        self.cooldown_until = {}
        self.bought_distinct = set()
        self.sold_distinct = set()
        self.first_slot = None
        self.seq_orders = 0

    # -- tape intake -------------------------------------------------------
    def coin(self, mint):
        c = self.coins.get(mint)
        if c is None:
            c = self.coins[mint] = Coin(mint)
        return c

    def apply_batch(self, batch):
        slot = int(batch.get("slot", 0))
        if self.first_slot is None:
            self.first_slot = slot
        for fill in batch.get("fills", []):
            self.apply_fill(fill, slot)
        account = batch.get("account", {})
        if "cash_lamports" in account:
            self.cash = int(account["cash_lamports"])
        self.holdings = {}
        for pos in account.get("positions", []):
            amount = int(pos.get("token_amount", 0))
            if amount > 0:
                self.holdings[pos["mint"]] = amount
        # Drop position records the account no longer holds (flatten/complete).
        for mint in list(self.positions):
            if mint not in self.holdings and mint not in self.pending_mints:
                del self.positions[mint]
        # Any holding without an entry record still needs an exit plan.
        for mint in self.holdings:
            if mint not in self.positions and mint not in self.pending_mints:
                coin = self.coins.get(mint)
                if coin is not None and coin.price > 0:
                    self.positions[mint] = Position(
                        mint, "sample", slot, coin.price, SAMPLE_SIZE)
        for mark in batch.get("marks", []):
            c = self.coin(mark["mint"])
            c.observe(int(mark.get("slot", slot)),
                      int(mark.get("virtual_quote_reserves", 0)),
                      int(mark.get("virtual_token_reserves", 0)),
                      int(mark.get("real_quote_reserves", 0)))
        traded = []
        for event in batch.get("events", []):
            kind = event.get("event")
            mint = event.get("mint")
            if not mint:
                continue
            c = self.coin(mint)
            e_slot = int(event.get("slot", slot))
            if kind == "TradeEvent":
                c.observe(e_slot,
                          int(event.get("virtual_quote_reserves", 0)),
                          int(event.get("virtual_token_reserves", 0)),
                          int(event.get("real_quote_reserves", 0)))
                sol = int(event.get("quote_amount") or event.get("sol_amount") or 0)
                c.flow.append((e_slot, bool(event.get("is_buy")),
                               sol / LAMPORTS, event.get("user", "")))
                traded.append(mint)
            elif kind == "CreateEvent":
                c.observe(e_slot,
                          int(event.get("virtual_quote_reserves", 0)),
                          int(event.get("virtual_token_reserves", 0)), 0)
            elif kind == "CompleteEvent":
                c.complete = True
        return slot, traded

    def apply_fill(self, fill, slot):
        cid = fill.get("client_id", "")
        order = self.pending.pop(cid, None)
        mint = fill.get("mint", "")
        if order is not None:
            self.pending_mints.discard(mint)
        if fill.get("status") != "filled" or not mint:
            return
        quote = int(fill.get("quote_lamports", 0))
        if fill.get("side") == "buy":
            self.entries[mint] = self.entries.get(mint, 0) + 1
            if quote >= 10_000_000:            # 0.01 SOL guardrail ticket
                self.bought_distinct.add(mint)
            c = self.coins.get(mint)
            price = c.price if c else 0.0
            sleeve = order.get("sleeve", "surge") if order else "surge"
            self.positions[mint] = Position(
                mint, sleeve, int(fill.get("slot", slot)), price,
                quote / LAMPORTS)
        elif fill.get("side") == "sell":
            if mint in self.bought_distinct:
                self.sold_distinct.add(mint)
            self.positions.pop(mint, None)
            self.cooldown_until[mint] = slot + COOLDOWN_SLOTS

    # -- order helpers -----------------------------------------------------
    def next_id(self, sleeve):
        self.seq_orders += 1
        return "%s%d" % (sleeve[0], self.seq_orders)

    def buy_order(self, coin, size_sol, sleeve, slippage_bps):
        cap = coin.real * self.max_order_bps / 10_000.0 * 0.95
        size = min(size_sol, cap)
        lamports = int(size * LAMPORTS)
        if lamports < 10_000_000:              # below guardrail ticket size
            return None
        # The account cash does not deduct in-flight orders, so reserve them
        # here; otherwise two batches in a row could overcommit the balance.
        committed = sum(int(o["quote_lamports"]) + self.tx_fee
                        for o in self.pending.values() if o["side"] == "buy")
        if lamports + self.tx_fee + committed > self.cash:
            return None
        order = {"side": "buy", "client_id": self.next_id(sleeve),
                 "mint": coin.mint, "quote_lamports": str(lamports),
                 "max_slippage_bps": slippage_bps, "sleeve": sleeve}
        self.pending[order["client_id"]] = order
        self.pending_mints.add(coin.mint)
        return {k: v for k, v in order.items() if k != "sleeve"}

    def sell_order(self, mint):
        amount = self.holdings.get(mint, 0)
        if amount <= 0 or mint in self.pending_mints:
            return None
        order = {"side": "sell", "client_id": self.next_id("exit"),
                 "mint": mint, "token_amount": str(amount),
                 "max_slippage_bps": 900, "sleeve": "exit"}
        self.pending[order["client_id"]] = order
        self.pending_mints.add(mint)
        return {k: v for k, v in order.items() if k != "sleeve"}

    # -- decisions ---------------------------------------------------------
    def exit_orders(self, slot, elapsed):
        orders = []
        for mint in sorted(self.positions):
            pos = self.positions[mint]
            coin = self.coins.get(mint)
            if coin is None or coin.price <= 0 or pos.entry_price <= 0:
                continue
            if coin.price > pos.peak_price:
                pos.peak_price = coin.price
            gain = coin.price / pos.entry_price - 1.0
            peak_gain = pos.peak_price / pos.entry_price - 1.0
            tp, sl, arm, giveback, max_hold = EXITS[pos.sleeve]
            held = slot - pos.entry_slot
            # Momentum fade: the move we bought has stalled below fee
            # breakeven while sellers take over recent flow. Leaving early
            # for a small loss beats riding it to the stop.
            faded = False
            if pos.sleeve != "sample" and held >= 120 and gain < 0.03:
                _, _, share60, _, _ = coin.flow_stats(slot, 60)
                faded = share60 <= 0.35
            should_sell = (
                gain >= tp
                or gain <= sl
                or (peak_gain >= arm and gain <= peak_gain - giveback)
                or held >= max_hold
                or faded
                or coin.complete
                or elapsed >= FORCE_EXIT_AFTER
            )
            if should_sell:
                order = self.sell_order(mint)
                if order:
                    orders.append(order)
        return orders

    def equity_sol(self):
        """Cash plus holdings marked at latest curve prices, in SOL."""
        total = self.cash / LAMPORTS
        for mint, amount in self.holdings.items():
            coin = self.coins.get(mint)
            if coin is not None and coin.price > 0:
                total += amount * coin.price
        return total

    def size_scale(self):
        # Equity brake: after losses, the same signal earns a smaller ticket,
        # so a bad regime cannot compound into a deep drawdown.
        equity = self.equity_sol()
        if equity < 9.35:
            return 0.35
        if equity < 9.60:
            return 0.60
        return 1.0

    def entry_candidates(self, slot, traded, elapsed=0):
        """Score coins that traded this batch; return (score, coin, sleeve, size)."""
        found = []
        seen = set()
        for mint in traded:
            if mint in seen:
                continue
            seen.add(mint)
            coin = self.coins[mint]
            if (coin.complete or coin.price <= 0 or mint in self.positions
                    or mint in self.pending_mints or mint in self.holdings):
                continue
            if self.entries.get(mint, 0) >= MAX_ENTRIES_PER_MINT:
                continue
            if slot < self.cooldown_until.get(mint, -1):
                continue
            if coin.last_slot < slot - 5:
                continue
            mom120 = coin.momentum(slot, 120)
            mom30 = coin.momentum(slot, 30)
            # Surge: confirmed rise, still rising, not yet vertical.
            if (6.0 <= coin.real <= 70.0 and mom120 is not None
                    and 0.35 <= mom120 <= 1.6
                    and mom30 is not None and 0.08 <= mom30 <= 0.70):
                buy, sell, share, buyers, conc = coin.flow_stats(slot, 60)
                if share >= 0.72 and buy - sell >= 0.8 and buyers >= 6 and conc <= 0.45:
                    score = share * 2 + min(mom120, 1.0) + min(buyers, 20) / 40
                    found.append((score, coin, "surge", SURGE_SIZE, 600))
                    continue
            # Drift: liquid, near graduation, calm positive trend.
            mom600 = coin.momentum(slot, 600)
            if (55.0 <= coin.real <= 84.0 and mom600 is not None
                    and -0.02 <= mom600 <= 0.18):
                buy, sell, share, buyers, conc = coin.flow_stats(slot, 300)
                if share >= 0.58 and buy > sell and buyers >= 8 and conc <= 0.50:
                    score = 1.0 + share + min(buyers, 20) / 40
                    found.append((score, coin, "drift", DRIFT_SIZE, 500))
                    continue
            # Sampler: cheap guardrail tickets on calm liquid coins. If the
            # window is half gone and the guardrail is still unmet, accept a
            # wider calm band rather than miss the minimum bar entirely.
            calm_band = 0.20 if (elapsed > 25_000
                                 and len(self.sold_distinct) < 20) else 0.12
            if (len(self.bought_distinct) < SAMPLE_TARGET
                    and mint not in self.bought_distinct
                    and coin.real >= 15.0
                    and mom600 is not None and abs(mom600) <= calm_band):
                buy, sell, share, buyers, conc = coin.flow_stats(slot, 120)
                if share >= 0.50 and buyers >= 4:
                    found.append((0.1 + share / 10, coin, "sample",
                                  SAMPLE_SIZE, 400))
        found.sort(key=lambda item: (-item[0], item[1].mint))
        return found

    def decide(self, batch):
        slot, traded = self.apply_batch(batch)
        elapsed = slot - (self.first_slot or slot)
        orders = self.exit_orders(slot, elapsed)
        open_count = len(set(self.positions) | set(self.holdings)
                         | {o["mint"] for o in self.pending.values()
                            if o["side"] == "buy"})
        sampler_open = sum(1 for p in self.positions.values()
                           if p.sleeve == "sample")
        if elapsed < STOP_BUYING_AFTER or len(self.sold_distinct) < 20:
            scale = self.size_scale()
            for score, coin, sleeve, size, slip in \
                    self.entry_candidates(slot, traded, elapsed):
                if len(orders) >= min(self.max_orders, 6):
                    break
                if open_count >= self.max_open:
                    break
                if sleeve == "sample" and (sampler_open >= 2
                                           or open_count >= self.max_open - 2):
                    continue
                if elapsed >= STOP_BUYING_AFTER and sleeve != "sample":
                    continue
                if sleeve != "sample":
                    size *= scale
                order = self.buy_order(coin, size, sleeve, slip)
                if order:
                    orders.append(order)
                    open_count += 1
                    if sleeve == "sample":
                        sampler_open += 1
        # Forget long-dead coins so memory stays bounded on a 6h tape.
        if slot % 2000 == 0:
            for mint in list(self.coins):
                coin = self.coins[mint]
                if (slot - coin.last_slot > 2000 and mint not in self.positions
                        and mint not in self.holdings):
                    del self.coins[mint]
        return orders[:self.max_orders]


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
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                bot = Bot({})
            try:
                orders = bot.decide(msg)
            except Exception:
                orders = []          # never break the reply protocol
            out.write(json.dumps({"type": "reply", "seq": msg.get("seq", 0),
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
