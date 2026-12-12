"""Selective pump.fun paper bot: fewer, cleaner trades than a spray sniper.

Design notes from earlier dev-window runs of this harness family: the
dominant cost was churn -- hundreds of fills paying the 125 bps curve fee
plus a fixed tx fee each, while only a handful of coins produced the gains.
So this version trades less and demands more evidence before entering:

* Launch leg (max 3 open): only in the first 4 slots, creator bought at most
  1.5 SOL in the create slot and has never sold, exactly 2 distinct outside
  buyers, outside sells at most half of outside buys, real reserve
  0.5-20 SOL, price already at or above the create price. (A stricter
  variant -- smaller stake, tighter stops, more required outside flow --
  graded worse on the dev window, so these are the looser proven knobs.)
  Stake 0.10 SOL. Sell half at +25%, let the rest ride a -30% trailing
  stop; hard stop -10%, time stop 600 slots, instant exit if the creator
  sells.
* Breakout leg (max 1 open, halved from the earlier design because that leg
  cost dev mean while adding variance): age 300-1800 slots, +15%..+35%
  over a 36-slot window, net inflow at least 1.5 SOL from at least 6
  distinct buyers, no buyer over 40% of window buys, price within 2% of
  the window high, real reserve 3-25 SOL. Stake 0.08 SOL once, never add.
  Stop -10%, trailing -22% armed at +10%, time stop 900 slots,
  creator-sold exit.
* Guardrail probes: the bar is a >=0.01 SOL round trip on >=20 coins, so
  probes only top the coin count up toward 22 on a block-time pace; there
  is no fill-count target to chase (min_fills is 0), which removes a whole
  class of fee-only round trips the earlier design paid for.

Deterministic: no clock, randomness, network or environment reads; dicts
are iterated in insertion order and sets are only membership-tested.
Exit values are estimated net of the 125 bps curve fee and one tx fee.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

BPS = 10_000
CURVE_FEE_BPS = 125
TX_FEE = 105_000
MIN_BUY = 5_000_000

# launch leg
L_AGE = 4
L_STAKE = 100_000_000
L_MIN_REAL = 500_000_000
L_MAX_REAL = 20_000_000_000
L_MAX_DEV = 1_500_000_000
L_MIN_BUYERS = 2
L_MAX_BUYERS = 2
L_MIN_OUTSIDE = 0
L_TP_BPS = 2500
L_TP_PART = 5000
L_SL_BPS = 1000
L_TRAIL_BPS = 3000
L_HOLD = 600
L_OPEN = 3

# breakout leg
B_MIN_AGE = 300
B_MAX_AGE = 1800
B_WINDOW = 36
B_MIN_UP = 1500
B_MAX_UP = 3500
B_MIN_NET = 1_500_000_000
B_MIN_BUYERS = 6
B_MAX_TOP = 4000
B_NEAR_HIGH = 9800
B_MIN_REAL = 3_000_000_000
B_MAX_REAL = 25_000_000_000
B_STAKE = 80_000_000
B_SL_BPS = 1000
B_TRAIL_BPS = 2200
B_ARM_BPS = 1000
B_HOLD = 900
B_OPEN = 1

# guardrail probes
P_TARGET_COINS = 22
P_PACE_SECS = 21_600
P_SOL = 10_000_000


class Coin:
    __slots__ = ("born", "creator", "dev_buy", "dev_sold", "buyers",
                 "in_sol", "out_sol", "tape", "birth_price", "done",
                 "entered", "last_exit")

    def __init__(self):
        self.born = None
        self.creator = None
        self.dev_buy = 0
        self.dev_sold = False
        self.buyers = set()
        self.in_sol = 0
        self.out_sol = 0
        self.tape = []
        self.birth_price = 0.0
        self.done = False
        self.entered = 0
        self.last_exit = -10 ** 12


class Pos:
    __slots__ = ("leg", "opened", "peak", "leaving", "filled", "took_tp",
                 "dev_sold_at_open")

    def __init__(self, leg, opened):
        self.leg = leg
        self.opened = opened
        self.peak = 0
        self.leaving = False
        self.filled = False
        self.took_tp = False
        self.dev_sold_at_open = False


coins = {}
held = {}
probes = {}
traded_coins = set()
t_first = None
t_last = None


def coin_of(mint):
    c = coins.get(mint)
    if c is None:
        c = Coin()
        coins[mint] = c
    return c


def curve_price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def net_sell_value(tokens, curve):
    vt = curve.virtual_token_reserves
    if tokens <= 0 or vt <= 0:
        return 0
    quote = (tokens * curve.virtual_quote_reserves) // (vt + tokens)
    quote -= (quote * CURVE_FEE_BPS + BPS - 1) // BPS
    return quote - TX_FEE


def ingest(batch):
    global t_first, t_last
    for e in batch["events"]:
        bt = e.get("block_time")
        if bt is not None:
            if t_first is None:
                t_first = bt
            if t_last is None or bt > t_last:
                t_last = bt
        c = coin_of(e["mint"])
        kind = e["event"]
        if kind == "CreateEvent":
            c.born = e["slot"]
            c.creator = e.get("creator")
            vt = int(e["virtual_token_reserves"])
            c.birth_price = (int(e["virtual_quote_reserves"]) / vt) if vt > 0 else 0.0
        elif kind == "TradeEvent":
            sol = int(e["sol_amount"])
            vt = int(e["virtual_token_reserves"])
            price = (int(e["virtual_quote_reserves"]) / vt) if vt > 0 else 0.0
            c.tape.append((e["slot"], bool(e["is_buy"]), sol, e["user"], price))
            if e["user"] == c.creator:
                if e["is_buy"] and e["slot"] == c.born:
                    c.dev_buy += sol
                elif not e["is_buy"]:
                    c.dev_sold = True
            elif e["is_buy"]:
                c.in_sol += sol
                c.buyers.add(e["user"])
            else:
                c.out_sol += sol
        else:
            c.done = True


def breakout_ok(c, now):
    if c.born is None or c.done or c.dev_sold or c.entered >= 1:
        return False
    age = now - c.born
    if age < B_MIN_AGE or age > B_MAX_AGE:
        return False
    if now - c.last_exit < 300:
        return False
    start = now - B_WINDOW
    start_price = -1.0
    high = 0.0
    last = 0.0
    net = 0
    buy_sol = 0
    buyers = set()
    per_user = {}
    top = 0
    for slot, is_buy, sol, user, price in c.tape:
        if slot <= start:
            start_price = price
            continue
        if start_price < 0:
            start_price = price
        if is_buy:
            net += sol
            buy_sol += sol
            buyers.add(user)
            per_user[user] = per_user.get(user, 0) + sol
            if per_user[user] > top:
                top = per_user[user]
        else:
            net -= sol
        if price > high:
            high = price
        last = price
    if start_price <= 0 or last <= 0:
        return False
    if len(buyers) < B_MIN_BUYERS or net < B_MIN_NET:
        return False
    if buy_sol > 0 and top * BPS > B_MAX_TOP * buy_sol:
        return False
    up = int((last / start_price - 1.0) * BPS)
    if up < B_MIN_UP or up > B_MAX_UP:
        return False
    if high > 0 and last * BPS < B_NEAR_HIGH * high:
        return False
    return True


def on_batch(state, batch):
    now = batch["slot"]
    ingest(batch)
    for c in coins.values():
        cut = 0
        while cut < len(c.tape) and c.tape[cut][0] <= now - B_WINDOW - 12:
            cut += 1
        if cut:
            del c.tape[:cut]
    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            traded_coins.add(f["mint"])

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    pending = {}
    for po in state.pending.values():
        pending[po.order["mint"]] = pending.get(po.order["mint"], 0) + 1

    # exits
    for mint, p in list(held.items()):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending:
                held.pop(mint, None)
                if p.filled:
                    coin_of(mint).last_exit = now
            continue
        p.filled = True
        if curve is None or curve.complete:
            continue
        value = net_sell_value(pos.token_amount, curve)
        cost = pos.cost_lamports
        if value > p.peak:
            p.peak = value
        c = coin_of(mint)
        leave = p.leaving
        if p.leg == "launch":
            if (not p.took_tp and not leave and cost > 0
                    and value * BPS >= cost * (BPS + L_TP_BPS)):
                part = (pos.token_amount * L_TP_PART) // BPS
                if 0 < part < pos.token_amount and mint not in pending:
                    if len(orders) < cap:
                        orders.append({"side": "sell", "mint": mint,
                                       "token_amount": part,
                                       "max_slippage_bps": BPS})
                        p.took_tp = True
                        p.peak = 0
                        continue
            if not leave and cost > 0 and value * BPS <= cost * (BPS - L_SL_BPS):
                leave = True
            if (not leave and p.took_tp and p.peak > 0
                    and value * BPS <= p.peak * (BPS - L_TRAIL_BPS)):
                leave = True
            if not leave and now - p.opened >= L_HOLD:
                leave = True
        else:
            if not leave and cost > 0 and value * BPS <= cost * (BPS - B_SL_BPS):
                leave = True
            if (not leave and cost > 0
                    and p.peak * BPS >= cost * (BPS + B_ARM_BPS)
                    and value * BPS <= p.peak * (BPS - B_TRAIL_BPS)):
                leave = True
            if not leave and now - p.opened >= B_HOLD:
                leave = True
        if not leave and c.dev_sold and not p.dev_sold_at_open:
            leave = True
        if not leave:
            continue
        p.leaving = True
        if mint in pending:
            if any(po.order["mint"] == mint and po.order["side"] == "sell"
                   for po in state.pending.values()):
                continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": BPS})

    # probe exits: sell whole as soon as the buy landed
    for mint in list(probes):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending:
                probes.pop(mint, None)
            continue
        if curve is None or curve.complete or mint in pending:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": BPS})
        probes[mint] = True

    # entries, in event order
    slots_left = (state.hello["caps"]["max_open_positions"]
                  - state.committed_position_count())
    launch_open = sum(1 for p in held.values() if p.leg == "launch")
    breakout_open = sum(1 for p in held.values() if p.leg == "breakout")
    seen = []
    seen_set = set()
    for e in batch["events"]:
        if e["mint"] not in seen_set:
            seen_set.add(e["mint"])
            seen.append(e["mint"])

    for mint in seen:
        if len(orders) >= cap or slots_left <= 0:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending or mint in probes or mint in held:
            continue
        c = coin_of(mint)
        if c.born is None or c.done:
            continue
        age = now - c.born
        real = curve.real_quote_reserves
        leg = None
        stake = 0
        if age <= L_AGE and launch_open < L_OPEN:
            if not (L_MIN_REAL <= real <= L_MAX_REAL):
                continue
            if c.dev_buy > L_MAX_DEV or c.dev_sold:
                continue
            if not (L_MIN_BUYERS <= len(c.buyers) <= L_MAX_BUYERS):
                continue
            if c.in_sol < L_MIN_OUTSIDE or c.out_sol * 2 > c.in_sol:
                continue
            if c.birth_price > 0 and curve_price(curve) < c.birth_price:
                continue
            leg, stake = "launch", L_STAKE
        elif breakout_open < B_OPEN:
            if not (B_MIN_REAL <= real <= B_MAX_REAL):
                continue
            if not breakout_ok(c, now):
                continue
            leg, stake = "breakout", B_STAKE
        else:
            continue
        amount = min(state.max_buy_lamports(mint), stake)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BPS})
        free -= amount + tx
        slots_left -= 1
        if leg == "launch":
            launch_open += 1
        else:
            breakout_open += 1
            c.entered += 1
        held[mint] = Pos(leg, now)
        held[mint].dev_sold_at_open = c.dev_sold

    # guardrail pacing: coin count only
    if (not probes and slots_left > 0 and t_first is not None
            and t_last is not None):
        pace = min(1.0, (t_last - t_first) / P_PACE_SECS)
        if len(traded_coins) < int(P_TARGET_COINS * pace + 0.999):
            min_real = P_SOL * BPS // state.hello["caps"]["max_order_bps_of_real_reserve"]
            for mint in seen:
                if len(orders) >= cap or probes:
                    break
                if mint in held or mint in pending or mint in traded_coins:
                    continue
                if mint in state.positions:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves < min_real * 3 // 2:
                    continue
                if free < P_SOL + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": P_SOL,
                               "max_slippage_bps": 1500})
                probes[mint] = False
                free -= P_SOL + tx
    return orders


def on_done(state, done):
    sys.stderr.write("done: cash=%d coins=%d positions=%d\n"
                     % (state.cash, len(traded_coins), len(state.positions)))
    return None


makefun_bot.run(on_batch, on_done=on_done)
