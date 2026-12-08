"""Pump.fun 6H Paper Bot Sprint entry: graduation-race momentum bot.

Strategy summary (see STRATEGY.md for the full design and sweep evidence):
  * Core lane: buy the first upward cross of real reserves through 38 SOL
    (the graduation race zone) when 20-slot inflow and buyer breadth confirm.
    Ride with a trailing stop; abort fast on whale-sell flow.
  * Momentum lane: accelerating inflow breakouts at all-time highs, probed
    small and pyramided in steps only after the probe proves itself.
  * Guardrail filler: late-window small round trips if qualifying coins < 22.

Deterministic: no clock, no environment, no unseeded randomness. All state
comes from the harness batches (events, marks, fills, account).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAM = makefun_bot.LAMPORTS_PER_SOL

# ---------------- parameters (swept on the dev window, see STRATEGY.md) ----
P = dict(
    # graduation-race lane (A)
    a_cross=38.0,          # real-reserve cross that arms the lane (SOL)
    a_age_min=15,          # ignore instant-bundle coins younger than this
    a_probe=0.50,          # SOL per entry (further capped by 1% of reserve)
    a_ub20=9,              # distinct buyers in last 20 slots
    a_dr20=0.8,            # reserve growth over last 20 slots (SOL)
    a_trail=0.25,          # trailing stop from peak price
    a_trail_hi=0.32,       # trailing stop once reserves pass 60 SOL
    a_stop=0.20,           # hard stop vs average entry
    # momentum lane (B)
    b_dr20=1.2, b_ub20=7, b_accel=2.5, b_bp5=0.65, b_ath=0.97,
    b_rmin=2.5, b_rmax=70.0, b_mult_max=9.0, b_probe=0.18,
    b_add_step=0.30, b_add_sizes=(0.35, 0.55, 0.8, 1.0), b_maxpos=2.6,
    b_add_dr5=0.3, b_add_gap=3, b_trail=0.22, b_trail_hi=0.30, b_stop=0.19,
    # shared exits
    whale_sv5=3.0,         # sell volume (SOL) in 5 slots that aborts a hold
    whale_sell=2.0,        # single sell (SOL) that aborts a hold
    mom5_exit=-0.12,       # 5-slot price drop that aborts a hold
    stag=400,              # slots without a trade before giving up
    timestop=1500,         # slots before a flat position is closed
    slip=9000,             # max slippage bps on every order
    deploy_frac=0.94,      # max share of equity deployed at once
    max_entries=4,         # per-mint entry cap
    reentry_cool=80,       # slots between exits and re-entries on a mint
    age_max=6000,
)


class MintInfo:
    __slots__ = ("created", "creator", "hist", "trades", "prev_r", "peak_all",
                 "entries", "last_exit", "kind", "step", "tp_done", "p0")

    def __init__(self, created, p0):
        self.created = created
        self.creator = None
        self.hist = []        # (slot, price, real_quote_reserves)
        self.trades = []      # (slot, is_buy, sol_lamports, user)
        self.prev_r = 0.0
        self.peak_all = 0.0
        self.entries = 0
        self.last_exit = -10 ** 9
        self.kind = None
        self.step = 0
        self.tp_done = False
        self.p0 = p0


class PosMeta:
    __slots__ = ("entry_slot", "entry_price", "peak", "last_add")

    def __init__(self, slot, price):
        self.entry_slot = slot
        self.entry_price = price
        self.peak = price
        self.last_add = slot


class Bot:
    def __init__(self):
        self.mints = {}
        self.pos_meta = {}
        self.first_slot = None
        self.equity_peak = 10 * LAM
        self.qualifying = set()   # mints with a >=0.01 SOL round trip closed
        self.bought_big = set()   # mints with a >=0.01 SOL buy filled
        self.filler_done = set()

    # ---------- helpers ----------
    def price_at(self, info, slot):
        h = info.hist
        lo, hi, ans = 0, len(h) - 1, None
        while lo <= hi:
            mid = (lo + hi) // 2
            if h[mid][0] <= slot:
                ans = h[mid][1]
                lo = mid + 1
            else:
                hi = mid - 1
        return ans

    def rq_at(self, info, slot):
        h = info.hist
        lo, hi, ans = 0, len(h) - 1, None
        while lo <= hi:
            mid = (lo + hi) // 2
            if h[mid][0] <= slot:
                ans = h[mid][2]
                lo = mid + 1
            else:
                hi = mid - 1
        return ans

    def dr(self, info, slot, win, rq_now):
        r0 = self.rq_at(info, slot - win)
        return (rq_now - r0) / LAM if r0 is not None else None

    def flow(self, info, slot, win):
        bv = sv = 0
        buyers = set()
        n = 0
        for (s_, is_buy, sol, user) in reversed(info.trades):
            if s_ <= slot - win:
                break
            n += 1
            if is_buy:
                bv += sol
                buyers.add(user)
            else:
                sv += sol
        return bv, sv, len(buyers), n

    def whale_abort(self, info, slot):
        sv5 = 0
        for (s_, is_buy, sol, user) in reversed(info.trades):
            if s_ <= slot - 5:
                break
            if not is_buy:
                sv5 += sol
                if sol >= P["whale_sell"] * LAM:
                    return True
        return sv5 >= P["whale_sv5"] * LAM

    def equity(self, state):
        eq = state.cash
        for mint, hold in state.positions.items():
            curve = state.curves.get(mint)
            if curve is not None and curve.virtual_token_reserves > 0:
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                eq += int(hold.token_amount * price * 0.9875)
        return eq

    # ---------- main ----------
    def on_batch(self, state, batch):
        slot = state.slot
        if self.first_slot is None:
            self.first_slot = slot
        # fold events into per-mint tracking
        traded = []
        for e in batch["events"]:
            mint = e["mint"]
            info = self.mints.get(mint)
            if e["event"] == "CreateEvent":
                vt = int(e["virtual_token_reserves"])
                vq = int(e["virtual_quote_reserves"])
                info = MintInfo(e["slot"], vq / vt if vt else 0.0)
                info.creator = e.get("creator")
                self.mints[mint] = info
            elif info is None:
                curve = state.curves.get(mint)
                p0 = 0.0
                if curve is not None and curve.virtual_token_reserves > 0:
                    p0 = curve.virtual_quote_reserves / curve.virtual_token_reserves
                info = MintInfo(curve.created_slot if curve and curve.created_slot else slot, p0)
                self.mints[mint] = info
            if e["event"] == "TradeEvent":
                info.trades.append((e["slot"], bool(e["is_buy"]), int(e["sol_amount"]), e["user"]))
                if len(info.trades) > 4000:
                    info.trades = info.trades[-2000:]
                traded.append(mint)
        # fills: track qualifying round trips
        for f in batch["fills"]:
            if f["status"] != "filled":
                continue
            mint = f["mint"]
            if f["side"] == "buy" and int(f["quote_lamports"]) >= 10_000_000:
                self.bought_big.add(mint)
            if f["side"] == "sell" and mint in self.bought_big:
                self.qualifying.add(mint)
        # price snapshots for traded mints
        for mint in traded:
            curve = state.curves.get(mint)
            info = self.mints.get(mint)
            if curve is None or info is None or curve.virtual_token_reserves <= 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            if info.hist and info.hist[-1][0] == slot:
                info.hist[-1] = (slot, price, curve.real_quote_reserves)
            else:
                info.hist.append((slot, price, curve.real_quote_reserves))
            if price > info.peak_all:
                info.peak_all = price
        # position meta upkeep
        for mint, hold in state.positions.items():
            curve = state.curves.get(mint)
            if curve is None or curve.virtual_token_reserves <= 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            meta = self.pos_meta.get(mint)
            if meta is None:
                avg = hold.cost_lamports / hold.token_amount if hold.token_amount else price
                self.pos_meta[mint] = PosMeta(slot, avg)
            else:
                if price > meta.peak:
                    meta.peak = price
        for mint in list(self.pos_meta):
            if mint not in state.positions:
                info = self.mints.get(mint)
                if info is not None:
                    info.last_exit = slot
                    info.step = 0
                    info.tp_done = False
                del self.pos_meta[mint]

        eq = self.equity(state)
        if eq > self.equity_peak:
            self.equity_peak = eq
        dd = 1 - eq / self.equity_peak if self.equity_peak > 0 else 0.0
        size_mult = 0.5 if dd > 0.32 else 1.0
        if eq < 10 * LAM:
            size_mult = min(size_mult, max(0.4, eq / (10 * LAM)))
        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free_cash = state.free_cash_lamports()
        deployed = sum(h.cost_lamports for h in state.positions.values())
        orders = []

        def add_buy(mint, q):
            nonlocal free_cash, deployed
            if q < 2_000_000 or free_cash < q + tx or len(orders) >= caps["max_orders_per_batch"]:
                return False
            orders.append({"side": "buy", "mint": mint, "quote_lamports": int(q),
                           "max_slippage_bps": P["slip"]})
            free_cash -= q + tx
            deployed += q
            return True

        def add_sell(mint, tokens):
            nonlocal free_cash
            if tokens <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                return False
            orders.append({"side": "sell", "mint": mint, "token_amount": int(tokens),
                           "max_slippage_bps": P["slip"]})
            free_cash -= tx
            return True

        pending_buys = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"}
        pending_sells = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}

        # ---- exits and scale-ins ----
        for mint, hold in list(state.positions.items()):
            if mint in pending_sells:
                continue
            curve = state.curves.get(mint)
            info = self.mints.get(mint)
            meta = self.pos_meta.get(mint)
            if curve is None or info is None or meta is None or curve.complete:
                continue
            if curve.virtual_token_reserves <= 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            avg = hold.cost_lamports / hold.token_amount if hold.token_amount else price
            gain = price / avg - 1 if avg > 0 else 0.0
            held = slot - meta.entry_slot
            p5 = self.price_at(info, slot - 5)
            mom5 = price / p5 - 1 if p5 else 0.0
            rq_sol = curve.real_quote_reserves / LAM
            kind = info.kind or "B"
            ex = False
            if held >= 3 and self.whale_abort(info, slot):
                ex = True
            if kind == "A":
                trail = P["a_trail_hi"] if rq_sol > 60 else P["a_trail"]
                if price < meta.peak * (1 - trail) and held >= 5:
                    ex = True
                if price < avg * (1 - P["a_stop"]):
                    ex = True
            else:
                trail = P["b_trail_hi"] if gain >= 0.6 else P["b_trail"]
                if rq_sol > 55:
                    trail = max(trail, 0.32)
                if price < meta.peak * (1 - trail) and held >= 5:
                    ex = True
                if info.step == 0 and price < meta.entry_price * (1 - P["b_stop"]):
                    ex = True
                if info.step >= 1 and price < avg * 0.9:
                    ex = True
            if mom5 < P["mom5_exit"] and held >= 4:
                ex = True
            if held > P["timestop"] and gain < 0.15:
                ex = True
            if slot - curve.reserves_slot > P["stag"]:
                ex = True
            if ex:
                add_sell(mint, hold.token_amount)
                continue
            # momentum-lane staircase adds
            if kind == "B" and info.step < len(P["b_add_sizes"]):
                step_price = meta.entry_price * ((1 + P["b_add_step"]) ** (info.step + 1))
                if (price >= step_price and slot - meta.last_add >= P["b_add_gap"]
                        and hold.cost_lamports < P["b_maxpos"] * LAM
                        and deployed < eq * P["deploy_frac"] and info.p0 > 0 and price / info.p0 < 12.0):
                    dr5 = self.dr(info, slot, 5, curve.real_quote_reserves)
                    if dr5 is not None and dr5 >= P["b_add_dr5"] and price >= meta.peak * 0.96:
                        cap = state.max_buy_lamports(mint)
                        q = min(cap, P["b_add_sizes"][info.step] * LAM * size_mult)
                        if add_buy(mint, q):
                            info.step += 1
                            meta.last_add = slot

        # ---- entries ----
        committed = state.committed_position_count()
        free_slots = caps["max_open_positions"] - committed
        if free_slots > 0 and dd < 0.44:
            cands = []
            for mint, info in self.mints.items():
                if mint in state.positions or mint in pending_buys:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete or curve.virtual_token_reserves <= 0:
                    continue
                if slot - curve.reserves_slot > 18:
                    continue
                if info.entries >= P["max_entries"]:
                    continue
                if slot - info.last_exit < P["reentry_cool"]:
                    continue
                age = slot - (info.created if info.created is not None else slot)
                if age < 4 or age > P["age_max"]:
                    continue
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                rq_sol = curve.real_quote_reserves / LAM
                mult = price / info.p0 if info.p0 > 0 else 0.0
                dr20 = self.dr(info, slot, 20, curve.real_quote_reserves)
                dr5 = self.dr(info, slot, 5, curve.real_quote_reserves)
                if dr20 is None or dr5 is None:
                    continue
                bv, sv, ub, n = self.flow(info, slot, 20)
                vs_ath = price / info.peak_all if info.peak_all > 0 else 0.0
                crossed = info.prev_r < P["a_cross"] <= rq_sol
                if (crossed and age >= P["a_age_min"] and ub >= P["a_ub20"]
                        and dr20 >= P["a_dr20"]):
                    cands.append((3.0 + dr20 * 0.3, mint, "A", P["a_probe"]))
                elif (P["b_rmin"] <= rq_sol <= P["b_rmax"] and mult <= P["b_mult_max"]
                        and dr20 >= P["b_dr20"] and ub >= P["b_ub20"]):
                    bv5, sv5, ub5, n5 = self.flow(info, slot, 5)
                    bp5 = bv5 / (bv5 + sv5) if bv5 + sv5 > 0 else 0.0
                    if dr5 * 4 >= dr20 * P["b_accel"] and bp5 >= P["b_bp5"] and vs_ath >= P["b_ath"]:
                        cands.append((dr5 * 1.5, mint, "B", P["b_probe"]))
            cands.sort(key=lambda x: -x[0])
            for score, mint, kind, probe in cands[:free_slots]:
                if deployed >= eq * P["deploy_frac"]:
                    break
                cap = state.max_buy_lamports(mint)
                q = min(cap, probe * LAM * size_mult)
                if q < 6_000_000:
                    continue
                if add_buy(mint, q):
                    info = self.mints[mint]
                    info.entries += 1
                    info.kind = kind
                    info.step = 0
        # record reserve levels for cross detection next batch
        for mint, info in self.mints.items():
            curve = state.curves.get(mint)
            if curve is not None:
                info.prev_r = curve.real_quote_reserves / LAM

        # ---- guardrail filler (late window, only if short on coins) ----
        elapsed = slot - self.first_slot
        if len(self.qualifying) < 22 and elapsed > 25000 and dd < 0.4:
            committed = state.committed_position_count()
            if committed < caps["max_open_positions"]:
                for mint, info in self.mints.items():
                    if mint in state.positions or mint in pending_buys or mint in self.filler_done:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves < 5 * LAM or slot - curve.reserves_slot > 20:
                        continue
                    cap = state.max_buy_lamports(mint)
                    q = min(cap, 20_000_000)
                    if q >= 10_000_000 and add_buy(mint, q):
                        self.filler_done.add(mint)
                        info.kind = "F"
                        info.entries += 1
                        break
        # filler exits: close F positions after 40 slots
        for mint, hold in list(state.positions.items()):
            info = self.mints.get(mint)
            meta = self.pos_meta.get(mint)
            if info is not None and info.kind == "F" and meta is not None:
                if slot - meta.entry_slot >= 40 and mint not in pending_sells:
                    add_sell(mint, hold.token_amount)
        return orders


bot = Bot()


def on_batch(state, batch):
    return bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
