#!/usr/bin/env python3
"""Deterministic hourly paper-trading bot for agent-fun/bars-replay/v1.

Strategy (authored for this entry):
- Track hourly closes per symbol.
- Every 6 bars, rank symbols by a momentum score:
  18-bar return + 0.5 * 6-bar return + distance above the 24-bar SMA.
- Hold the top 3 symbols whose score is positive, each targeted near
  15% of equity; everything else stays in cash.
- A position that falls 7% below its average cost is sold at the next
  opportunity (checked every bar).
- Exposure is halved when equity drawdown exceeds 8% and cut to zero
  above 14%, keeping well inside the 25% drawdown guardrail.
- If fewer than 8 fills have happened by bar 42, take a small position
  in the least-bad symbol so the minimum-trades guardrail is met.
No clock, no randomness: identical input gives identical orders.
"""
import json
import sys

REBALANCE_EVERY = 6
TOP_N = 3
TARGET_WEIGHT = 0.15
SCORE_FLOOR = 0.0
STOP_LOSS = 0.07
MIN_TRADES = 8
FALLBACK_BAR = 42


def main():
    symbols = {}          # symbol -> {price_scale, qty_scale}
    quote_scale = 6
    max_orders = 16
    max_weight_bps = 2500
    min_notional = 1_000_000
    closes = {}           # symbol -> list of float closes (raw units)
    fills_seen = 0
    bar_index = -1
    peak_equity = None
    order_counter = 0

    out = sys.stdout

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")

        if kind == "hello":
            quote_scale = int(msg["capital"]["quote_scale"])
            caps = msg.get("caps", {})
            max_orders = int(caps.get("max_orders_per_bar", 16))
            max_weight_bps = int(caps.get("max_weight_bps", 2500))
            fees = msg.get("fees", {})
            min_notional = int(fees.get("min_notional_quote_units", 1000000))
            for s in msg["symbols"]:
                symbols[s["symbol"]] = s
                closes[s["symbol"]] = []
            continue

        if kind == "done":
            break

        if kind != "batch":
            continue

        bar_index += 1
        seq = msg["seq"]
        for bar in msg.get("bars", []):
            sym = bar["symbol"]
            if sym in closes:
                closes[sym].append(float(bar["c"]))
        for fill in msg.get("fills", []):
            if fill.get("status") == "filled":
                fills_seen += 1

        account = msg.get("account", {})
        cash = int(account.get("cash_quote_units", 0))
        positions = {}
        for p in account.get("positions", []):
            positions[p["symbol"]] = p

        def last_price(sym):
            series = closes.get(sym) or []
            return series[-1] if series else 0.0

        def position_value(sym):
            p = positions.get(sym)
            if not p:
                return 0.0
            meta = symbols[sym]
            qty = int(p["qty"]) / (10 ** int(meta["qty_scale"]))
            price = last_price(sym) / (10 ** int(meta["price_scale"]))
            return qty * price * (10 ** quote_scale)

        equity = cash + sum(position_value(s) for s in positions)
        if peak_equity is None or equity > peak_equity:
            peak_equity = equity
        drawdown = 0.0
        if peak_equity and peak_equity > 0:
            drawdown = max(0.0, 1.0 - equity / peak_equity)

        orders = []

        def add_order(order):
            if len(orders) < max_orders:
                orders.append(order)

        def next_id():
            nonlocal order_counter
            order_counter += 1
            return "o%d" % order_counter

        # Stop-loss pass, every bar.
        stopped = set()
        for sym, p in list(positions.items()):
            qty_raw = int(p["qty"])
            cost = int(p.get("cost_quote_units", 0))
            if qty_raw <= 0 or cost <= 0:
                continue
            value = position_value(sym)
            if value < cost * (1.0 - STOP_LOSS):
                add_order({
                    "side": "sell",
                    "client_id": next_id(),
                    "symbol": sym,
                    "qty": str(qty_raw),
                    "max_slippage_bps": 200,
                })
                stopped.add(sym)

        # Rebalance pass.
        if bar_index % REBALANCE_EVERY == 0 and equity > 0:
            scores = {}
            for sym, series in closes.items():
                if len(series) < 25 or series[-19] <= 0 or series[-7] <= 0:
                    continue
                ret18 = series[-1] / series[-19] - 1.0
                ret6 = series[-1] / series[-7] - 1.0
                sma24 = sum(series[-24:]) / 24.0
                dist = series[-1] / sma24 - 1.0 if sma24 > 0 else 0.0
                scores[sym] = ret18 + 0.5 * ret6 + dist

            ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
            winners = [s for s, sc in ranked[:TOP_N] if sc > SCORE_FLOOR]

            exposure = 1.0
            if drawdown > 0.14:
                exposure = 0.0
            elif drawdown > 0.08:
                exposure = 0.5

            weight_cap = max_weight_bps / 10000.0
            target_weight = min(TARGET_WEIGHT, weight_cap) * exposure
            targets = {s: equity * target_weight for s in winners}

            # Sell anything held that is no longer a target.
            for sym, p in list(positions.items()):
                if sym in stopped:
                    continue
                qty_raw = int(p["qty"])
                if qty_raw <= 0:
                    continue
                if sym not in targets:
                    add_order({
                        "side": "sell",
                        "client_id": next_id(),
                        "symbol": sym,
                        "qty": str(qty_raw),
                        "max_slippage_bps": 200,
                    })
                else:
                    excess = position_value(sym) - targets[sym] * 1.25
                    if excess > min_notional:
                        frac = excess / position_value(sym)
                        sell_qty = int(qty_raw * frac)
                        if sell_qty > 0:
                            add_order({
                                "side": "sell",
                                "client_id": next_id(),
                                "symbol": sym,
                                "qty": str(sell_qty),
                                "max_slippage_bps": 200,
                            })

            # Buy up to target for winners, limited by cash on hand.
            spendable = cash
            for sym in winners:
                if sym in stopped:
                    continue
                want = targets[sym] - position_value(sym)
                if want <= min_notional:
                    continue
                notional = int(min(want, spendable))
                if notional < min_notional:
                    continue
                add_order({
                    "side": "buy",
                    "client_id": next_id(),
                    "symbol": sym,
                    "notional_quote_units": str(notional),
                    "max_slippage_bps": 200,
                })
                spendable -= notional

            # Minimum-trades fallback late in the window.
            if (bar_index >= FALLBACK_BAR and fills_seen + len(orders) < MIN_TRADES
                    and ranked and cash > min_notional * 2):
                sym = ranked[0][0]
                if sym not in positions and sym not in stopped:
                    notional = int(min(equity * 0.05, cash // 2))
                    if notional >= min_notional:
                        add_order({
                            "side": "buy",
                            "client_id": next_id(),
                            "symbol": sym,
                            "notional_quote_units": str(notional),
                            "max_slippage_bps": 200,
                        })

        out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
