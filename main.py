import json
import sys

# Trend-gate paper bot for the solana-bars-1h replay, Dec 25 wave.
# Hello first, then one batch of hourly bars at a time, one reply
# per batch. The rule is fixed before the window opens: hold a
# symbol only while its close sits over its 24-bar average, that
# average sits over the 72-bar average, and a day of momentum
# backs it up. When nothing passes, cash wins; no slippage
# is paid for entertainment.

HISTORY = {}
PEAK = {}
HELLO = {}
ORDER_SEQ = [0]
LAST_BUY_SEQ = [-100]

FAST_WINDOW = 24   # bars for the fast average
SLOW_WINDOW = 72   # bars for the slow average
assert FAST_WINDOW < SLOW_WINDOW


def sma(values, window):
    if len(values) < window:
        return None
    return sum(values[-window:]) / window


def volatility(values):
    recent = values[-25:]
    moves = [abs(b / a - 1.0) for a, b in zip(recent, recent[1:]) if a > 0]
    return sum(moves) / len(moves) if moves else 0.0


def next_id():
    ORDER_SEQ[0] += 1
    return "o%d" % ORDER_SEQ[0]


def decide(state, batch):
    orders = []
    if HELLO.get("warmup_bars", 0) and batch["seq"] < HELLO["warmup_bars"]:
        return orders
    cash = int(state["cash_quote_units"])
    equity = int(state["equity_quote_units"])
    held = {p["symbol"]: int(p["qty"]) for p in state["positions"]}

    # Exits first: trend broken, or 4% off the peak close, sell whole.
    for symbol, qty in held.items():
        closes = HISTORY.get(symbol, [])
        if len(closes) < 24 or qty <= 0:
            continue
        peak = max(PEAK.get(symbol, closes[-1]), closes[-1])
        PEAK[symbol] = peak
        if closes[-1] < sma(closes, 24) or closes[-1] < peak * 0.96:
            orders.append({
                "side": "sell", "client_id": next_id(), "symbol": symbol,
                "qty": str(qty), "max_slippage_bps": 300,
            })
            PEAK.pop(symbol, None)
    if orders or held or batch["seq"] - LAST_BUY_SEQ[0] < 24:
        return orders

    # Entry: the single best momentum symbol that passes every gate.
    best = None
    for symbol, closes in HISTORY.items():
        if len(closes) < 72:
            continue
        fast, slow = sma(closes, 24), sma(closes, 72)
        momentum = closes[-1] / closes[-25] - 1.0
        vol = volatility(closes)
        # Momentum must be real but not a blowoff: past +25% in a
        # day the gate is chasing, not following, the trend. The
        # fast average must also be rising versus six bars ago,
        # so a flat, exhausted trend does not pass on level alone.
        fast_rising = fast > sma(closes[:-6], 24)
        if closes[-1] > fast > slow and fast_rising and 0.01 < momentum < 0.25 and 0.001 < vol < 0.03:
            if best is None or momentum > best[0]:
                best = (momentum, symbol)
    if best is None or cash <= 0:
        return orders
    symbol = best[1]
    cap_bps = HELLO.get("caps", {}).get("max_weight_bps", 5000)
    spend = min(int(cash * 0.9), equity * cap_bps // 10000)
    if spend > 0:
        orders.append({
            "side": "buy", "client_id": next_id(), "symbol": symbol,
            "notional_quote_units": str(spend), "max_slippage_bps": 300,
        })
        PEAK[symbol] = HISTORY[symbol][-1]
        LAST_BUY_SEQ[0] = batch["seq"]
    return orders


def main():
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            HELLO.update(msg)
        elif kind == "batch":
            for bar in msg["bars"]:
                HISTORY.setdefault(bar["symbol"], []).append(int(bar["c"]))
            reply = {"type": "reply", "seq": msg["seq"],
                     "orders": decide(msg["account"], msg)}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
