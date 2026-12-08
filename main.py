"""Pump.fun 6H Paper Bot Sprint entry 2: selective acceleration breakout bot.

Strategy summary (see STRATEGY.md for the full design and sweep evidence):
  * One core lane: accelerating reserve inflow (5-slot inflow at least 9x the
    20-slot rate) at all-time highs, only once real reserves pass 22 SOL
    (price ~3x launch), with broad buyer participation (20- and 50-slot
    distinct buyers), buy-dominated 5-slot flow, and no single buyer
    dominating the last 20 slots. Probes are capped at 1% of reserves by
    the harness; winners are pyramided in +5.5% steps (up to 26 adds,
    7 SOL max position) spaced at least 3 slots apart.
  * Exits: gain-tiered trailing stops (14/24/35%), a 16% probe stop,
    two partial profit-takes (+35% and +60% average gain, half each),
    break-even protection after +25%, whale-sell abort with price
    confirmation, 3-slot momentum dump exit, and time stops.
  * Guardrail filler: 0.02 SOL round trips on liquid coins if fewer than
    22 coins have qualifying round trips after 12,000 slots.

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
    # core breakout lane
    b_accel=9.0,           # dr5*4 >= dr20 * b_accel
    b_dr20=1.2,            # reserve growth over last 20 slots (SOL)
    b_ub20=7,              # distinct buyers, last 20 slots
    b_ub50=18,             # distinct buyers, last 50 slots
    b_bp5=0.80,            # buy share of 5-slot volume
    b_ath=0.97,            # price vs all-time high
    b_rmin=22.0, b_rmax=70.0, b_mult_max=6.5,
    b_probe=0.45,          # SOL per entry (further capped by 1% of reserve)
    share_lo=0.15, share_hi=0.5,   # top-buyer share of 20-slot buys
    # pyramid adds
    b_add_step=0.055, b_add=1.2, b_maxpos=7.0, b_add_gap=3, max_steps=26,
    # exits
    trail_lo=0.14, trail_mid=0.24, trail_hi=0.35, stop=0.16, be_gain=0.25,
    avg_stop=0.92, grad_trail=0.32,
    whale_sv5=3.0, whale_sell=2.0, whale_mom=-0.08, whale_peak=0.94,
    ptp_gain=0.35, ptp_frac=0.5,   # partial profit-takes per position
    ptp2_gain=0.60,                # second profit-take: bank half the rest
    mom3_exit=-0.10, stag=300,
    timestop=150, timestop_gain=0.04, timestop2=700, timestop2_gain=0.3,
    # shared
    slip=9000, deploy_frac=0.94, reentry_cool=60, max_entries=5,
    cap_frac=0.92,         # size buys under the reserve cap: the cap is
                           # re-checked at execution (slot+2) and an order
                           # over it is rejected, not clamped
    retry_slots=8,         # after a rejected buy, retry with a relaxed
    retry_accel_frac=0.65, # acceleration bar for this many slots
    age_min=4, age_max=6000,
    # guardrail filler
    filler_after=12000, filler_rmin=8.0, filler_size=0.02, filler_hold=60,
)


class MintInfo:
    __slots__ = ("created", "hist", "trades", "peak_all", "entries",
                 "last_exit", "kind", "step", "p0", "last_trade", "retry_until",
                 "ref_price", "ref_slot")

    def __init__(self, created, p0):
        self.created = created
        self.hist = []        # (slot, price, real_quote_reserves)
        self.trades = []      # (slot, is_buy, sol_lamports, user)
        self.peak_all = 0.0
        self.entries = 0
        self.last_exit = -10 ** 9
        self.kind = None
        self.step = 0
        self.p0 = p0
        self.last_trade = created if created is not None else -10 ** 9
        self.retry_until = -10 ** 9
        self.ref_price = 0.0
        self.ref_slot = -10 ** 9


class PosMeta:
    __slots__ = ("entry_slot", "entry_price", "peak", "last_add", "adds",
                 "ptp_done", "ptp2_done")

    def __init__(self, slot, price):
        self.entry_slot = slot
        self.entry_price = price
        self.peak = price
        self.last_add = slot
        self.adds = 0
        self.ptp_done = False
        self.ptp2_done = False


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

    def top_share(self, info, slot, win):
        byb = {}
        total = 0
        for (s_, is_buy, sol, user) in reversed(info.trades):
            if s_ <= slot - win:
                break
            if is_buy:
                byb[user] = byb.get(user, 0) + sol
                total += sol
        if not byb or total <= 0:
            return 1.0
        return max(byb.values()) / total

    def chain_price(self, info, curve):
        # Chain price: the last trade snapshot. Curve marks on batches
        # where the mint did not trade carry the paper curve (which
        # includes our own fills' impact), so they must not feed peaks,
        # trails or signals.
        if info is not None and info.hist:
            return info.hist[-1][1]
        if curve is not None and curve.virtual_token_reserves > 0:
            return curve.virtual_quote_reserves / curve.virtual_token_reserves
        return 0.0

    def chain_rq(self, info, curve):
        if info is not None and info.hist:
            return info.hist[-1][2]
        return curve.real_quote_reserves if curve is not None else 0

    def equity(self, state):
        eq = state.cash
        for mint, hold in state.positions.items():
            curve = state.curves.get(mint)
            info = self.mints.get(mint)
            price = self.chain_price(info, curve)
            if price > 0:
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
                info.last_trade = e["slot"]
                traded.append(mint)
        # fills: track qualifying round trips and add counts
        for f in batch["fills"]:
            mint = f["mint"]
            if f["status"] == "rejected" and f["side"] == "buy":
                # the entry never happened: refund the entry count and let
                # the signal retry briefly at a relaxed bar
                info = self.mints.get(mint)
                if info is not None:
                    info.entries = max(0, info.entries - 1)
                    info.retry_until = slot + P["retry_slots"]
                    if info.kind == "F":
                        self.filler_done.discard(mint)
                continue
            if f["status"] != "filled":
                continue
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
            price = self.chain_price(self.mints.get(mint), curve)
            meta = self.pos_meta.get(mint)
            if meta is None:
                # entry reference: the curve price and execution slot
                # recorded when the entry order was decided; add steps, the
                # probe stop and the time stop key off it (the fill batch
                # can lag the execution slot, which would shift them)
                info = self.mints.get(mint)
                ref_price = info.ref_price if info is not None and info.ref_price > 0 else price
                ref_slot = info.ref_slot if info is not None and info.ref_slot > 0 else slot
                self.pos_meta[mint] = PosMeta(ref_slot, ref_price)
            else:
                if price > meta.peak:
                    meta.peak = price
        for mint in list(self.pos_meta):
            if mint not in state.positions:
                info = self.mints.get(mint)
                if info is not None:
                    info.last_exit = slot
                    info.step = 0
                del self.pos_meta[mint]

        eq = self.equity(state)
        if eq > self.equity_peak:
            self.equity_peak = eq
        dd = 1 - eq / self.equity_peak if self.equity_peak > 0 else 0.0
        size_mult = max(0.4, min(1.25, eq / (10 * LAM)))
        if dd > 0.35:
            size_mult *= 0.5
        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free_cash = state.free_cash_lamports()
        deployed = sum(h.cost_lamports for h in state.positions.values())
        orders = []

        def add_buy(mint, q, min_q=2_000_000):
            nonlocal free_cash, deployed
            if q < min_q or free_cash < q + tx or len(orders) >= caps["max_orders_per_batch"]:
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

        # ---- exits and pyramid adds ----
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
            price = self.chain_price(info, curve)
            avg = hold.cost_lamports / hold.token_amount if hold.token_amount else price
            gain = price / avg - 1 if avg > 0 else 0.0
            held = slot - meta.entry_slot
            if info.kind == "F":
                if held >= P["filler_hold"] or price < meta.entry_price * 0.9:
                    add_sell(mint, hold.token_amount)
                continue
            p5 = self.price_at(info, slot - 5)
            mom5 = price / p5 - 1 if p5 else 0.0
            p3 = self.price_at(info, slot - 3)
            mom3 = price / p3 - 1 if p3 else 0.0
            rq_sol = self.chain_rq(info, curve) / LAM
            ex = False
            if held >= 3:
                sv5 = 0
                whale = False
                for (s_, is_buy, sol, user) in reversed(info.trades):
                    if s_ <= slot - 5:
                        break
                    if not is_buy:
                        sv5 += sol
                        if sol >= P["whale_sell"] * LAM:
                            whale = True
                if sv5 >= P["whale_sv5"] * LAM:
                    whale = True
                if whale and mom5 < P["whale_mom"] and price < meta.peak * P["whale_peak"]:
                    ex = True
            trail = P["trail_hi"] if gain >= 0.8 else P["trail_mid"] if gain >= 0.2 else P["trail_lo"]
            if rq_sol > 55:
                trail = max(trail, P["grad_trail"])
            if price < meta.peak * (1 - trail) and held >= 5:
                ex = True
            if price < meta.entry_price * (1 - P["stop"]) and meta.adds == 0:
                ex = True
            if gain >= P["be_gain"] and price < avg * 1.02:
                ex = True
            if meta.adds > 0 and price < avg * P["avg_stop"]:
                ex = True
            if mom3 < P["mom3_exit"] and held >= 3:
                ex = True
            # time stop keys off the entry reference price, not the
            # average cost: pyramid adds raise the average and would
            # otherwise eject proven winners on a marginal dip
            egain = price / meta.entry_price - 1 if meta.entry_price > 0 else 0.0
            if held > P["timestop"] and egain < P["timestop_gain"]:
                ex = True
            if held > P["timestop2"] and gain < P["timestop2_gain"]:
                ex = True
            if slot - info.last_trade > P["stag"]:
                ex = True
            if gain >= P["ptp_gain"] and not meta.ptp_done:
                meta.ptp_done = True
                add_sell(mint, int(hold.token_amount * P["ptp_frac"]))
                continue
            if gain >= P["ptp2_gain"] and meta.ptp_done and not meta.ptp2_done:
                # bank half of what is left once the run is deep in profit:
                # reversing runs give back late gains, and the trailing
                # stop alone rides them down from the peak
                meta.ptp2_done = True
                add_sell(mint, int(hold.token_amount * P["ptp_frac"]))
                continue
            if ex:
                add_sell(mint, hold.token_amount)
                continue
            # pyramid adds in +8% steps
            if mint in pending_buys:
                continue
            step = info.step
            if (step < P["max_steps"]
                    and price >= meta.entry_price * ((1 + P["b_add_step"]) ** (step + 1))
                    and slot - meta.last_add >= P["b_add_gap"]
                    and price >= meta.peak * 0.96
                    and hold.cost_lamports < P["b_maxpos"] * LAM
                    and deployed < eq * P["deploy_frac"]
                    and info.p0 > 0 and price / info.p0 < 12.0):
                cap = int(state.max_buy_lamports(mint) * P["cap_frac"])
                q = min(cap, P["b_add"] * LAM * size_mult)
                if add_buy(mint, q):
                    info.step += 1
                    meta.adds += 1
                    meta.last_add = slot

        # ---- entries ----
        committed = state.committed_position_count()
        free_slots = caps["max_open_positions"] - committed
        if free_slots > 0 and eq > 3 * LAM and dd < 0.42:
            cands = []
            for mint, info in self.mints.items():
                if mint in state.positions or mint in pending_buys:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete or curve.virtual_token_reserves <= 0:
                    continue
                if slot - info.last_trade > 18:
                    continue
                if info.entries >= P["max_entries"]:
                    continue
                if slot - info.last_exit < P["reentry_cool"]:
                    continue
                age = slot - (info.created if info.created is not None else slot)
                if age < P["age_min"] or age > P["age_max"]:
                    continue
                price = self.chain_price(info, curve)
                rq_now = self.chain_rq(info, curve)
                rq_sol = rq_now / LAM
                mult = price / info.p0 if info.p0 > 0 else 0.0
                if rq_sol < P["b_rmin"] or rq_sol > P["b_rmax"] or mult > P["b_mult_max"]:
                    continue
                dr20 = self.dr(info, slot, 20, rq_now)
                dr5 = self.dr(info, slot, 5, rq_now)
                if dr20 is None or dr5 is None or dr20 < P["b_dr20"]:
                    continue
                bv, sv, ub, n = self.flow(info, slot, 20)
                if ub < P["b_ub20"]:
                    continue
                bv50, sv50, ub50, n50 = self.flow(info, slot, 50)
                if ub50 < P["b_ub50"]:
                    continue
                share = self.top_share(info, slot, 20)
                if share < P["share_lo"] or share > P["share_hi"]:
                    continue
                bv5, sv5, ub5, n5 = self.flow(info, slot, 5)
                bp5 = bv5 / (bv5 + sv5) if bv5 + sv5 > 0 else 0.0
                accel = P["b_accel"]
                if slot <= info.retry_until:
                    accel *= P["retry_accel_frac"]
                if (dr5 * 4 >= dr20 * accel and bp5 >= P["b_bp5"]
                        and info.peak_all > 0 and price >= info.peak_all * P["b_ath"]):
                    cands.append((dr5 * 1.5 + ub50 * 0.02, mint))
            cands.sort(key=lambda x: (-x[0], x[1]))
            for score, mint in cands[:free_slots]:
                if deployed >= eq * P["deploy_frac"]:
                    break
                cap = int(state.max_buy_lamports(mint) * P["cap_frac"])
                q = min(cap, P["b_probe"] * LAM * size_mult)
                if q < 6_000_000:
                    continue
                if add_buy(mint, q, min_q=6_000_000):
                    info = self.mints[mint]
                    info.entries += 1
                    info.kind = "B"
                    info.step = 0
                    curve = state.curves[mint]
                    info.ref_price = self.chain_price(info, curve)
                    info.ref_slot = slot + 2

        # ---- guardrail filler ----
        elapsed = slot - self.first_slot
        if len(self.qualifying) < 22 and elapsed > P["filler_after"] and dd < 0.42:
            committed = state.committed_position_count() + sum(1 for o in orders if o["side"] == "buy")
            if committed < caps["max_open_positions"]:
                for mint, info in self.mints.items():
                    if mint in state.positions or mint in pending_buys or mint in self.filler_done:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if self.chain_rq(info, curve) < P["filler_rmin"] * LAM or slot - info.last_trade > 20:
                        continue
                    cap = int(state.max_buy_lamports(mint) * P["cap_frac"])
                    q = min(cap, P["filler_size"] * LAM)
                    if q >= 10_000_000 and add_buy(mint, q, min_q=10_000_000):
                        self.filler_done.add(mint)
                        info.kind = "F"
                        info.entries += 1
                        info.ref_price = self.chain_price(info, curve)
                        info.ref_slot = slot + 2
                        break
        return orders


bot = Bot()


def on_batch(state, batch):
    return bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
