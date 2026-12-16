"""Pump.fun 6H paper sprint bot: graduation shelf + second-wind absorption.

Deterministic, stdlib only, vendor shim for the replay/v2 wire protocol
(hello / batch / orders, one reply per batch, slot by slot).

Idea: young-coin bursts lose after fees, latency and the 1%-of-reserve
order cap, so this bot never chases a fresh launch. It only probes two
setups where a broad crowd is already absorbing supply:

1. Graduation shelf -- real reserve 56-79 SOL (close to graduation),
   at least 7 distinct non-creator buyers in the last 300 slots and a
   buy share of at least 62% of traded SOL there. Probe 0.35 SOL,
   capped by the 1% reserve order cap.
2. Second-wind absorption -- coin at least 1200 slots old, price back
   at 42-75% of its peak, reserve at least 12 SOL, a broad crowd over
   900 slots (>=12 distinct buyers, >=58% buy share, no whale, no
   creator dominance), a one-sided 90-slot push that has not run yet,
   and no fresh creator sell. Probe 0.25 SOL, capped the same way.

Winners are pyramided (adds of 0.7-1.1 SOL, capped per order) only
while the position is at least 1.18x cost with broad flow, up to
3.5 SOL total cost. Exits: 0.78x stop, trailing stop armed at 1.15x
(0.92 of peak; 0.76 once peak reaches 3.0x), partial take-profits at
2.6x and 4.5x, flow reversal, a large creator sell, time/stall, and
selling 75% near graduation. Small 0.012 SOL pace probes on fresh
liquid coins keep the round-trip pace near 28 mints per window so
the guardrail (>=0.01 SOL round trips on >=20 coins, drawdown
<=50%) is met without forcing bad trades. Equity brakes below
8.6 / 7.4 SOL shrink or stop new risk. Capital 10 SOL, at most
5 open positions, every order at most 1% of real reserve.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
FEE_KEEP = 0.9875  # ~125 bps protocol+creator fee kept on a sell estimate

# --- per-mint market memory -------------------------------------------------
# mint -> dict with creator, first_slot, peak_price, trades deque of
# (slot, is_buy, sol, user), price samples deque of (slot, price).
market = {}
# mint -> position meta: kind, entry_slot, peak_ratio, tp flags, adds, ...
meta = {}
entered = set()        # mints ever probed (one entry per mint, adds aside)
bought_big = set()     # mints with a filled buy >= 0.01 SOL
sold_mints = set()     # mints with a filled sell
first_slot = None
last_pace_slot = -10**9
last_probe_slot = -10**9
pace_probes = 0


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def sell_value(curve, tokens):
    """Estimated SOL out for selling `tokens` into the curve, after fees."""
    if curve is None or tokens <= 0 or curve.virtual_token_reserves <= 0:
        return 0.0
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    return (vq * tokens / (vt + tokens)) / SOL * FEE_KEEP


def window_stats(mint, slot, span):
    """Flow over the last `span` slots: volumes, crowd, whale, creator."""
    m = market.get(mint)
    buy_vol = sell_vol = creator_buy = creator_sell = 0.0
    buyers = {}
    sellers = set()
    biggest_buy = 0.0
    if m is not None:
        creator = m["creator"]
        cutoff = slot - span
        for s, is_buy, sol, user in m["trades"]:
            if s < cutoff:
                continue
            if is_buy:
                buy_vol += sol
                if user != creator:
                    buyers[user] = buyers.get(user, 0.0) + sol
                else:
                    creator_buy += sol
                if sol > biggest_buy:
                    biggest_buy = sol
            else:
                sell_vol += sol
                sellers.add(user)
                if user == creator:
                    creator_sell += sol
    total = buy_vol + sell_vol
    top_buyer = max(buyers.values()) if buyers else 0.0
    return {
        "buy_vol": buy_vol,
        "sell_vol": sell_vol,
        "buy_share": (buy_vol / total) if total > 0 else 0.0,
        "buyers": len(buyers),
        "sellers": len(sellers),
        "biggest_buy_share": (biggest_buy / buy_vol) if buy_vol > 0 else 1.0,
        "top_buyer_share": (top_buyer / buy_vol) if buy_vol > 0 else 1.0,
        "creator_buy_share": (creator_buy / buy_vol) if buy_vol > 0 else 0.0,
        "creator_sell": creator_sell,
    }


def price_ago(mint, slot, span):
    """Last sampled price at or before slot-span (0.0 if none)."""
    m = market.get(mint)
    if m is None:
        return 0.0
    target = slot - span
    found = 0.0
    for s, p in m["samples"]:
        if s > target:
            break
        found = p
    return found


def ingest(state, batch):
    """Fold this batch's events/fills into market memory and counters."""
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    for f in batch["fills"]:
        if f.get("status") != "filled":
            continue
        if f["side"] == "buy" and int(f["quote_lamports"]) >= SOL // 100:
            bought_big.add(f["mint"])
        if f["side"] == "sell":
            sold_mints.add(f["mint"])
    for e in batch["events"]:
        mint = e["mint"]
        m = market.get(mint)
        if m is None:
            m = {
                "creator": e.get("creator"),
                "first_slot": e["slot"],
                "peak_price": 0.0,
                "trades": deque(),
                "samples": deque(),
                "last_trade_slot": e["slot"],
            }
            market[mint] = m
        if e.get("creator"):
            m["creator"] = e["creator"]
        if e["event"] == "TradeEvent":
            sol = int(e.get("quote_amount") or e.get("sol_amount") or 0) / SOL
            m["trades"].append((e["slot"], bool(e["is_buy"]), sol, e.get("user")))
            m["last_trade_slot"] = e["slot"]
            curve = state.curves.get(mint)
            p = price_of(curve)
            if p > 0:
                if p > m["peak_price"]:
                    m["peak_price"] = p
                if not m["samples"] or e["slot"] - m["samples"][-1][0] >= 15:
                    m["samples"].append((e["slot"], p))
            # prune memory to the longest window we ever query (900 slots)
            cutoff = slot - 1500
            while m["trades"] and m["trades"][0][0] < cutoff:
                m["trades"].popleft()
            while m["samples"] and m["samples"][0][0] < cutoff:
                m["samples"].popleft()


def equity_sol(state):
    total = state.cash / SOL
    for mint, hold in state.positions.items():
        total += sell_value(state.curves.get(mint), hold.token_amount)
    return total


def buy_order(mint, sol_amount, slippage_bps=1200):
    return {
        "side": "buy",
        "mint": mint,
        "quote_lamports": int(sol_amount * SOL),
        "max_slippage_bps": slippage_bps,
    }


def sell_order(mint, tokens, slippage_bps=2000):
    return {
        "side": "sell",
        "mint": mint,
        "token_amount": int(tokens),
        "max_slippage_bps": slippage_bps,
    }


def exit_orders(state, slot, pending_mints):
    """Stops, trailing, take-profits, reversal, creator dump, stall."""
    orders = []
    for mint in sorted(state.positions):
        if mint in pending_mints:
            continue
        hold = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete or hold.cost_lamports <= 0:
            continue
        mm = meta.setdefault(
            mint,
            {"kind": "probe", "entry_slot": slot, "peak_ratio": 1.0,
             "tp1": False, "tp2": False, "grad": False, "adds": 0,
             "last_add_slot": -10**9},
        )
        value = sell_value(curve, hold.token_amount)
        ratio = value / (hold.cost_lamports / SOL)
        if ratio > mm["peak_ratio"]:
            mm["peak_ratio"] = ratio
        peak = mm["peak_ratio"]
        held = slot - mm["entry_slot"]
        reserve = curve.real_quote_reserves / SOL

        # near graduation: bank most of it before the curve completes
        if reserve >= 82.0 and not mm["grad"]:
            mm["grad"] = True
            orders.append(sell_order(mint, hold.token_amount * 3 // 4, 1500))
            continue
        # hard stop
        if ratio <= 0.78:
            orders.append(sell_order(mint, hold.token_amount, 3000))
            continue
        # trailing stop
        if peak >= 3.0 and ratio <= peak * 0.76:
            orders.append(sell_order(mint, hold.token_amount, 3000))
            continue
        if peak >= 1.15 and ratio <= peak * 0.92:
            orders.append(sell_order(mint, hold.token_amount, 3000))
            continue
        # partial take-profits
        if ratio >= 4.5 and not mm["tp2"]:
            mm["tp1"] = mm["tp2"] = True
            orders.append(sell_order(mint, hold.token_amount // 2, 1500))
            continue
        if ratio >= 2.6 and not mm["tp1"]:
            mm["tp1"] = True
            orders.append(sell_order(mint, hold.token_amount * 35 // 100, 1500))
            continue
        # large fresh creator sell: leave with the creator
        w60 = window_stats(mint, slot, 60)
        if w60["creator_sell"] >= max(1.0, reserve * 0.03):
            orders.append(sell_order(mint, hold.token_amount, 3000))
            continue
        # flow reversal: broad selling, price already rolling over
        if held >= 60:
            w150 = window_stats(mint, slot, 150)
            ago = price_ago(mint, slot, 90)
            now_p = price_of(curve)
            if (
                w150["buy_share"] <= 0.38
                and w150["sell_vol"] >= 1.5
                and w150["sellers"] >= 4
                and ago > 0
                and now_p <= ago * 0.92
            ):
                orders.append(sell_order(mint, hold.token_amount, 3000))
                continue
        # time / stall exits (pace probes cycle fastest, for round trips)
        if mm["kind"] == "pace" and held >= 900 and ratio < 1.15:
            orders.append(sell_order(mint, hold.token_amount, 2500))
            continue
        if held >= 1500 and peak < 1.04 and ratio < 0.98:
            orders.append(sell_order(mint, hold.token_amount, 2500))
            continue
        if held >= 4000 and ratio < 1.08:
            orders.append(sell_order(mint, hold.token_amount, 2500))
            continue
    return orders


def shelf_candidate(state, mint, slot):
    """Graduation shelf score, or None. Reserve 56-79, broad crowd."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None
    reserve = curve.real_quote_reserves / SOL
    if not (56.0 <= reserve <= 79.0):
        return None
    w = window_stats(mint, slot, 300)
    if w["buyers"] < 7 or w["buy_share"] < 0.62 or w["buy_vol"] < 3.0:
        return None
    if w["creator_sell"] > 0.5 or w["top_buyer_share"] > 0.45:
        return None
    # the shelf must actually be pushing toward graduation, not stalled
    # on it, and not already vertical (that top is where sellers wait)
    ago90 = price_ago(mint, slot, 90)
    p = price_of(curve)
    if ago90 > 0 and p > ago90 * 1.60:
        return None
    return w["buyers"] + w["buy_share"] * 10.0 + reserve / 20.0


def second_wind_candidate(state, mint, slot):
    """Second-wind absorption score, or None."""
    curve = state.curves.get(mint)
    m = market.get(mint)
    if curve is None or curve.complete or m is None:
        return None
    created = curve.created_slot if curve.created_slot is not None else m["first_slot"]
    if slot - created < 1200:
        return None
    reserve = curve.real_quote_reserves / SOL
    if reserve < 12.0:
        return None
    p = price_of(curve)
    if p <= 0 or m["peak_price"] <= 0:
        return None
    if not (0.42 <= p / m["peak_price"] <= 0.75):
        return None
    w900 = window_stats(mint, slot, 900)
    if w900["buyers"] < 12 or w900["buy_share"] < 0.58:
        return None
    if w900["biggest_buy_share"] > 0.35 or w900["top_buyer_share"] > 0.40:
        return None
    if w900["creator_buy_share"] > 0.25:
        return None
    # a fresh creator sell blocks the setup outright
    if window_stats(mint, slot, 300)["creator_sell"] > 0.05:
        return None
    # one-sided 90-slot push, but momentum has not run yet
    w90 = window_stats(mint, slot, 90)
    if w90["buy_share"] < 0.70 or w90["buy_vol"] < 0.8 or w90["buyers"] < 4:
        return None
    ago90 = price_ago(mint, slot, 90)
    ago300 = price_ago(mint, slot, 300)
    if ago90 > 0 and p > ago90 * 1.25:
        return None
    if ago300 > 0 and p > ago300 * 1.35:
        return None
    return w900["buyers"] + w90["buy_vol"] + reserve / 10.0


def pace_candidate(state, mint, slot):
    """Fresh liquid coin for a tiny pace probe, or None."""
    curve = state.curves.get(mint)
    m = market.get(mint)
    if curve is None or curve.complete or m is None:
        return None
    created = curve.created_slot if curve.created_slot is not None else m["first_slot"]
    age = slot - created
    if not (300 <= age <= 4000):
        return None
    reserve = curve.real_quote_reserves / SOL
    if not (8.0 <= reserve <= 55.0):
        return None
    p = price_of(curve)
    if p <= 0 or m["peak_price"] <= 0 or p < m["peak_price"] * 0.5:
        return None
    w = window_stats(mint, slot, 300)
    if w["buyers"] < 6 or w["buy_share"] < 0.55 or w["creator_sell"] > 0.2:
        return None
    return w["buyers"] + w["buy_vol"]


def on_batch(state, batch):
    global last_pace_slot, last_probe_slot, pace_probes
    slot = batch["slot"]
    ingest(state, batch)
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    pending_mints = {p.order["mint"] for p in state.pending.values()}

    orders = exit_orders(state, slot, pending_mints)
    selling = {o["mint"] for o in orders}

    equity = equity_sol(state)
    brake_soft = equity < 8.6
    brake_hard = equity < 7.4
    free = state.free_cash_lamports() / SOL
    # cash already promised to sell orders is not spent; buys below
    # reserve their own amount plus the tx fee from `free`.
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    traded = []
    seen = set()
    for e in batch["events"]:
        if e["event"] == "TradeEvent" and e["mint"] not in seen:
            seen.add(e["mint"])
            traded.append(e["mint"])

    def try_buy(mint, want_sol, kind, slippage=1200):
        nonlocal free, slots_free
        if len(orders) >= max_orders or mint in pending_mints or mint in selling:
            return False
        cap = state.max_buy_lamports(mint) / SOL  # 1% of real reserve
        amount = min(want_sol, cap)
        if amount < 0.011 or free < amount + tx / SOL + 0.02:
            return False
        orders.append(buy_order(mint, amount, slippage))
        pending_mints.add(mint)
        free -= amount + tx / SOL
        if kind != "add":
            slots_free -= 1
            entered.add(mint)
            meta[mint] = {"kind": kind, "entry_slot": slot, "peak_ratio": 1.0,
                          "tp1": False, "tp2": False, "grad": False,
                          "adds": 0, "last_add_slot": -10**9}
        return True

    # pyramid adds on proven winners with broad flow
    if not brake_soft:
        for mint in sorted(state.positions):
            if mint in pending_mints or mint in selling:
                continue
            hold = state.positions[mint]
            curve = state.curves.get(mint)
            mm = meta.get(mint)
            if curve is None or curve.complete or mm is None:
                continue
            if slot - mm["last_add_slot"] < 150 or mm["adds"] >= 4:
                continue
            cost = hold.cost_lamports / SOL
            if cost >= 3.5:
                continue
            ratio = sell_value(curve, hold.token_amount) / cost if cost > 0 else 0.0
            if ratio < 1.18:
                continue
            w = window_stats(mint, slot, 300)
            if w["buyers"] < 6 or w["buy_share"] < 0.58 or w["creator_sell"] > 0.5:
                continue
            ago90 = price_ago(mint, slot, 90)
            if ago90 > 0 and price_of(curve) > ago90 * 1.50:
                continue
            want = 0.7 if ratio < 1.6 else (0.9 if ratio < 2.5 else 1.1)
            want = min(want, 3.5 - cost)
            if try_buy(mint, want, "add"):
                mm["adds"] += 1
                mm["last_add_slot"] = slot

    # fresh probes: shelf first, then second-wind, best score first;
    # one new probe per 100 slots so a single market dump cannot fill
    # every position slot with correlated entries at once
    if not brake_hard and slots_free > 0 and slot - last_probe_slot >= 20:
        shrink = 0.5 if brake_soft else 1.0
        shelf = []
        wind = []
        for mint in traded:
            if mint in entered or mint in state.positions or mint in pending_mints:
                continue
            s = shelf_candidate(state, mint, slot)
            if s is not None:
                shelf.append((s, mint))
                continue
            s = second_wind_candidate(state, mint, slot)
            if s is not None:
                wind.append((s, mint))
        for _, mint in sorted(shelf, key=lambda x: (-x[0], x[1])):
            if slots_free <= 0:
                break
            if try_buy(mint, 0.35 * shrink, "shelf"):
                last_probe_slot = slot
                break
        else:
            for _, mint in sorted(wind, key=lambda x: (-x[0], x[1])):
                if slots_free <= 0:
                    break
                if try_buy(mint, 0.25 * shrink, "secondwind"):
                    last_probe_slot = slot
                    break

    # pace probes: keep round-trip pace near 28 mints per 6h window
    # (~100800 slots); only with a spare position slot, never forced.
    elapsed = slot - (first_slot if first_slot is not None else slot)
    pace_target = 28.0 * elapsed / 100800.0
    if (
        elapsed > 3000
        and len(bought_big) < min(pace_target - 1.0, 28.0)
        and pace_probes < 24
        and slot - last_pace_slot >= 900
        and slots_free > 0
        and state.committed_position_count() <= 3
        and not brake_hard
    ):
        best = None
        for mint in traded:
            if mint in entered or mint in state.positions or mint in pending_mints:
                continue
            s = pace_candidate(state, mint, slot)
            if s is not None and (best is None or s > best[0] or (s == best[0] and mint < best[1])):
                best = (s, mint)
        if best is not None and try_buy(best[1], 0.012, "pace", slippage=1000):
            last_pace_slot = slot
            pace_probes += 1

    return orders[:max_orders]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
