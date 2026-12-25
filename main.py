"""Hourly-bar trend follower speaking newline-delimited JSON.

Wire format: a hello line, then batch lines carrying one bar
per symbol, then a done line.  Every batch gets exactly one
reply line back.  The book holds at most one symbol, and only
while price, the short average, and the long average stay in
the right order with a day of upward drift behind them.
Otherwise the account sits in cash.
"""

import json
import sys
from statistics import fmean

# Window lengths, counted in hourly bars.
SHORT_SPAN = 24
LONG_SPAN = 72
LOOKBACK_FOR_RISE = 6
COOLDOWN_BARS = 24
SLIPPAGE_LIMIT_BPS = 300

# Entry acceptance band for the trailing-day move and for the
# typical absolute hourly step, both as plain fractions.
MOMENTUM_FLOOR = 0.01
MOMENTUM_CEILING = 0.25
STEP_FLOOR = 0.001
STEP_CEILING = 0.03
PEAK_GIVEBACK = 0.96        # sell once 4% below the best close seen


def tail_mean(series, span):
    """Mean of the final ``span`` values; None when history is short."""
    if len(series) < span:
        return None
    return fmean(series[-span:])


def typical_step(series):
    """Average absolute fractional move across the last day of bars."""
    window = series[-25:]
    steps = [
        abs(later / earlier - 1.0)
        for earlier, later in zip(window, window[1:])
        if earlier > 0
    ]
    return fmean(steps) if steps else 0.0


class TrendGate:
    """All cross-batch memory for the strategy in one object."""

    def __init__(self):
        self.closes = {}        # symbol -> list of closes, oldest first
        self.high_water = {}    # symbol -> highest close while held
        self.hello = {}
        self.counter = 0
        self.last_purchase_seq = -100

    # -- helpers ---------------------------------------------------
    def mint_client_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def remember_bars(self, bars):
        for bar in bars:
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]))

    # -- exit rule -------------------------------------------------
    def exit_orders(self, holdings):
        orders = []
        for symbol, qty in holdings.items():
            series = self.closes.get(symbol, [])
            if qty <= 0 or len(series) < SHORT_SPAN:
                continue
            best = max(self.high_water.get(symbol, series[-1]), series[-1])
            self.high_water[symbol] = best
            trend_broken = series[-1] < tail_mean(series, SHORT_SPAN)
            faded_from_peak = series[-1] < best * PEAK_GIVEBACK
            if trend_broken or faded_from_peak:
                orders.append(
                    {
                        "side": "sell",
                        "client_id": self.mint_client_id(),
                        "symbol": symbol,
                        "qty": str(qty),
                        "max_slippage_bps": SLIPPAGE_LIMIT_BPS,
                    }
                )
                self.high_water.pop(symbol, None)
        return orders

    # -- entry rule ------------------------------------------------
    def strongest_candidate(self):
        """Symbol with the largest qualifying day move, or None."""
        champion = None  # (momentum, symbol)
        for symbol, series in self.closes.items():
            if len(series) < LONG_SPAN:
                continue
            short_avg = tail_mean(series, SHORT_SPAN)
            long_avg = tail_mean(series, LONG_SPAN)
            day_move = series[-1] / series[-25] - 1.0
            # The short average also has to be climbing compared
            # with where it stood six bars back; level alone can
            # describe a trend that has already stalled.
            short_avg_earlier = tail_mean(series[:-LOOKBACK_FOR_RISE], SHORT_SPAN)
            gates = (
                series[-1] > short_avg > long_avg
                and short_avg > short_avg_earlier
                and MOMENTUM_FLOOR < day_move < MOMENTUM_CEILING
                and STEP_FLOOR < typical_step(series) < STEP_CEILING
            )
            if gates and (champion is None or day_move > champion[0]):
                champion = (day_move, symbol)
        return champion[1] if champion else None

    def entry_order(self, account, seq):
        cash = int(account["cash_quote_units"])
        if cash <= 0:
            return []
        symbol = self.strongest_candidate()
        if symbol is None:
            return []
        equity = int(account["equity_quote_units"])
        weight_bps = self.hello.get("caps", {}).get("max_weight_bps", 5000)
        budget = min(int(cash * 0.9), equity * weight_bps // 10000)
        if budget <= 0:
            return []
        self.high_water[symbol] = self.closes[symbol][-1]
        self.last_purchase_seq = seq
        return [
            {
                "side": "buy",
                "client_id": self.mint_client_id(),
                "symbol": symbol,
                "notional_quote_units": str(budget),
                "max_slippage_bps": SLIPPAGE_LIMIT_BPS,
            }
        ]

    # -- per-batch decision ----------------------------------------
    def decide(self, account, seq):
        warmup = self.hello.get("warmup_bars", 0)
        if warmup and seq < warmup:
            return []
        holdings = {
            position["symbol"]: int(position["qty"])
            for position in account["positions"]
        }
        exits = self.exit_orders(holdings)
        # One position at a time, and a full day must pass after
        # a purchase before the next entry is even considered.
        if exits or holdings or seq - self.last_purchase_seq < COOLDOWN_BARS:
            return exits
        return self.entry_order(account, seq)


def serve(stream_in, stream_out):
    gate = TrendGate()
    for raw in stream_in:
        line = raw.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            gate.hello.update(message)
        elif kind == "batch":
            gate.remember_bars(message["bars"])
            reply = {
                "type": "reply",
                "seq": message["seq"],
                "orders": gate.decide(message["account"], message["seq"]),
            }
            stream_out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            stream_out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    serve(sys.stdin, sys.stdout)
