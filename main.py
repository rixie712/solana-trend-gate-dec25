"""Solana trend-gate bot (paper trading, stdin/stdout JSON lines).

Hold at most one symbol, and only while its trend is unambiguously
up: price above a rising 24-bar average, that above the 72-bar
average, momentum positive but not parabolic, daily moves calm.
Step aside on a trend break or a 4% giveback from the entry peak.
"""

import json
import sys

FAST, SLOW = 24, 72            # trend windows; SLOW = minimum history
SLOPE_LOOKBACK = 6             # fast average vs its value 6 bars ago
MIN_MOMENTUM, MAX_MOMENTUM = 0.01, 0.25
MIN_DAILY_MOVE, MAX_DAILY_MOVE = 0.001, 0.03
PEAK_GIVEBACK = 0.96           # exit 4% below post-entry peak close
COOLDOWN = 24                  # batches to wait after a buy
DEFAULT_MAX_WEIGHT_BPS = 5_000
SLIPPAGE_BPS = 300
HISTORY_KEEP = 240


def _avg(values):
    return sum(values) / len(values) if values else None


class TrendGate:
    """Price history, peak tracking, and order-id state."""

    def __init__(self):
        self.warmup_bars = 0
        self.max_weight_bps = DEFAULT_MAX_WEIGHT_BPS
        self.closes = {}           # symbol -> recent closes
        self.peak = {}             # symbol -> peak close since entry
        self.pending_exit = set()  # sells sent, position not yet gone
        self.last_buy_seq = None
        self.order_counter = 0

    def handle_hello(self, message):
        self.warmup_bars = int(message.get("warmup_bars", 0) or 0)
        caps = message.get("caps") or {}
        self.max_weight_bps = int(
            caps.get("max_weight_bps", DEFAULT_MAX_WEIGHT_BPS)
            or DEFAULT_MAX_WEIGHT_BPS)

    def handle_batch(self, message):
        seq = message.get("seq", 0)
        latest = self._record(message.get("bars") or [])
        account = message.get("account") or {}
        positions = [p for p in (account.get("positions") or [])
                     if int(p.get("qty", 0)) > 0]
        self._forget_settled(positions)
        orders = []
        if seq >= self.warmup_bars:  # warmup: learn prices, never trade
            orders = (self._maybe_exit(latest, positions) if positions
                      else self._maybe_enter(seq, latest, account))
        return {"type": "reply", "seq": seq, "orders": orders}

    def _record(self, bars):
        """Append closes to history; return {symbol: latest close}."""
        latest = {}
        for bar in bars:
            symbol, close = bar.get("symbol"), bar.get("c")
            if symbol is None or close is None or int(close) <= 0:
                continue  # a zero/negative print would poison averages
            history = self.closes.setdefault(symbol, [])
            history.append(int(close))
            del history[:-HISTORY_KEEP]
            latest[symbol] = int(close)
        return latest

    def _forget_settled(self, positions):
        held = {p.get("symbol") for p in positions}
        self.pending_exit &= held
        for symbol in list(self.peak):
            if symbol not in held:
                del self.peak[symbol]

    def _order(self, side, symbol, **fields):
        self.order_counter += 1
        return {"side": side, "symbol": symbol, **fields,
                "client_id": "o%d" % self.order_counter,
                "max_slippage_bps": SLIPPAGE_BPS}

    def _maybe_exit(self, latest, positions):
        """Exit whole position on trend break or peak giveback."""
        orders = []
        for position in positions:
            symbol = position.get("symbol")
            close = latest.get(symbol)
            if close is None or symbol in self.pending_exit:
                continue
            self.peak[symbol] = max(self.peak.get(symbol, close), close)
            fast_avg = _avg(self.closes.get(symbol, [])[-FAST:])
            trend_broken = fast_avg is not None and close < fast_avg
            if trend_broken or close < PEAK_GIVEBACK * self.peak[symbol]:
                orders.append(self._order(
                    "sell", symbol, qty=str(position.get("qty"))))
                self.pending_exit.add(symbol)
        return orders

    def _maybe_enter(self, seq, latest, account):
        """Buy the strongest qualifying uptrend; one position only."""
        if self.pending_exit:
            return []
        if (self.last_buy_seq is not None
                and seq - self.last_buy_seq < COOLDOWN):
            return []
        scored = [(self._momentum(s), s) for s in latest]
        scored = [(m, s) for m, s in scored if m is not None]
        if not scored:
            return []
        _best_momentum, symbol = max(scored)
        cash = int(account.get("cash_quote_units", 0) or 0)
        equity = int(account.get("equity_quote_units", 0) or 0)
        spend = min(cash * 9 // 10,
                    equity * self.max_weight_bps // 10_000)
        if spend <= 0:
            return []
        self.last_buy_seq = seq
        self.peak[symbol] = latest[symbol]
        return [self._order("buy", symbol,
                            notional_quote_units=str(spend))]

    def _momentum(self, symbol):
        """24-bar momentum if the symbol passes every trend gate."""
        history = self.closes.get(symbol, [])
        if len(history) < SLOW:
            return None
        close = history[-1]
        fast_avg = _avg(history[-FAST:])
        slow_avg = _avg(history[-SLOW:])
        fast_then = _avg(history[-FAST - SLOPE_LOOKBACK:-SLOPE_LOOKBACK])
        if not (close > fast_avg > slow_avg and fast_avg > fast_then):
            return None
        reference = history[-FAST - 1]  # close 24 bars ago
        if reference <= 0:
            return None
        momentum = close / reference - 1.0
        if not MIN_MOMENTUM <= momentum <= MAX_MOMENTUM:
            return None
        window = history[-FAST - 1:]
        moves = [abs(window[i] - window[i - 1]) / window[i - 1]
                 for i in range(1, len(window)) if window[i - 1] > 0]
        if len(moves) < FAST:
            return None
        if not MIN_DAILY_MOVE <= sum(moves) / len(moves) <= MAX_DAILY_MOVE:
            return None
        return momentum


def main():
    bot = TrendGate()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "hello":
            bot.handle_hello(message)
        elif kind == "batch":
            sys.stdout.write(json.dumps(bot.handle_batch(message)) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
