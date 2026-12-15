"""BreadthHarvestSprint: an absorption paper-trading bot for the pump.fun replay.

Idea in one line: trade rarely, only where a broad crowd is absorbing sells
before any run, bank part of any solid gain early, and let a trailing stop
decide the rest.

How it trades
-------------
* Every curve keeps a short rolling tape of its recorded trades (slot, signed
  SOL, buyer, price). A curve qualifies when a young curve takes in material
  net SOL from several distinct wallets, buys dominate sells, no single
  buyer supplied most of the inflow, yet the price is still flat-to-down
  over the window, so sellers are being absorbed before any run. Brand-new
  launches, vertical moves, and curves whose creator recently sold are
  skipped.
* Sizing is a ladder. The first buy is deliberately small; further buys are
  added only while price holds at or above the average entry and fresh net
  inflow continues, up to a per-coin budget. Each order respects the
  harness cap of 1% of the curve's real SOL reserve.
* Exits are mechanical: sell half into a solid gain, trail the remainder from
  its peak value once it has armed, cut a position that falls through the
  stop, and leave stale positions that never got going. A creator sell or a
  sudden outflow while the position is not comfortably in profit also exits.
* Guardrails: at most four momentum seats are used until the distinct-mint
  round-trip requirement is safely covered; the fifth seat is reserved for
  small, liquid probe round trips (just above the 0.01 SOL minimum) paced
  against elapsed slots, so the 20-coin bar is met without letting probes
  crowd out real positions. Probes stop once enough distinct mints are done.

Determinism: no clock, no randomness, no I/O. Iteration follows insertion
order of dicts fed by the batch stream, so two runs answer byte for byte
alike. Standard library only; the vendored shim owns the wire protocol.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry signal -----------------------------------------------------------
# Backtesting on the published dev window (in slices, to avoid fitting one
# stretch, and against the kit's own pilot baselines) showed broad momentum
# chasing, launch sniping, reversion, and near-completion riding all bleed
# fees, while one narrower pattern was roughly break-even with real upside:
# absorption, where a young curve takes in net SOL while its price is still
# flat-to-down over the window (sellers being absorbed by a crowd). This bot
# therefore trades that pattern only, plus guardrail probes, and otherwise
# holds cash rather than paying fees for negative-expectancy churn.
WINDOW_SLOTS = 90          # rolling tape length used for the entry signals
FLOW_SLOTS = 45            # shorter tape used for adds and flow exits
MIN_AGE_SLOTS = 12         # ignore the very first slots of a launch
MAX_BUYER_SHARE = 0.45     # largest single buyer / total buy SOL
COOLDOWN_SLOTS = 1800      # after exiting a mint, do not re-enter it soon

# Absorption sleeve: young curve, net inflow, price not yet run.
ABS_MAX_AGE_SLOTS = 300
ABS_MIN_REAL_SOL = 6.0
ABS_MAX_REAL_SOL = 30.0
ABS_MIN_NET_SOL = 1.1
ABS_MIN_BUYS = 8
ABS_MIN_BUYERS = 6
ABS_MIN_BUY_SHARE = 0.70
ABS_MIN_PRICE_UP = -0.50   # price change over the window, lower bound
ABS_MAX_PRICE_UP = 0.05    # price change over the window, upper bound
ABS_FIRST_BUY_SOL = 0.35
ABS_MAX_STAKE_SOL = 1.40

# --- sizing -----------------------------------------------------------------
ADD_BUY_SOL = 0.20         # each ladder rung after the first
MAX_ADDS = 4               # ladder rungs after the first
ADD_GAP_SLOTS = 10         # minimum slots between rungs
MIN_BUY_SOL = 0.03         # smallest momentum buy worth its fees
BUY_SLIPPAGE_BPS = 700
SELL_SLIPPAGE_BPS = 10_000

# --- exits ------------------------------------------------------------------
TAKE_PROFIT = 0.35         # bank half the position at this gain
TRAIL_ARM = 0.18           # trailing stop arms at this gain
TRAIL_DROP = 0.08          # exit when value falls this far from its peak
STOP_LOSS = -0.09          # hard stop against cost
STALE_SLOTS = 420          # leave a position this old if it never got going
STALE_GAIN = 0.03          # "got going" means at least this gain
MAX_HOLD_SLOTS = 1100      # absolute holding limit
FLOW_EXIT_SOL = -0.9       # net outflow over FLOW_SLOTS that forces an exit

# --- guardrail probes -------------------------------------------------------
PROBE_SOL = 0.013          # just above the 0.01 SOL round-trip minimum
PROBE_MIN_REAL_SOL = 5.0   # probes only touch liquid curves
PROBE_TARGET_MINTS = 26    # stop probing once this many mints are round-tripped
MOMENTUM_SEATS = 4         # fifth seat stays free for probes until covered
# Elapsed-slot pace: by slot offset S we want roughly S / PACE distinct mints
# started, so the 20-coin bar is covered well before a six-hour window ends.
PROBE_PACE_SLOTS = 1400
PROBE_START_OFFSET = 600   # give momentum entries a head start


class Tape:
    """Rolling trade tape and launch facts for one curve."""

    __slots__ = ("trades", "creator", "creator_sold_slot", "created_slot")

    def __init__(self, created_slot):
        self.trades = deque()          # (slot, signed_sol, user, price)
        self.creator = None
        self.creator_sold_slot = -10 ** 9
        self.created_slot = created_slot


class Position:
    """Bookkeeping for one open or pending position we decided to take."""

    __slots__ = ("mint", "first_slot", "last_buy_slot", "adds", "spent",
                 "peak_ratio", "banked", "probe", "exit_sent", "stake_cap")

    def __init__(self, mint, slot, probe, stake_cap=0):
        self.mint = mint
        self.first_slot = slot
        self.last_buy_slot = slot
        self.adds = 0
        self.stake_cap = stake_cap     # per-coin budget in lamports
        self.spent = 0                 # lamports we have sent as buys
        self.peak_ratio = 1.0          # best value/cost seen
        self.banked = False            # half already sold at take-profit
        self.probe = probe
        self.exit_sent = False


class Bot:
    def __init__(self):
        self.tapes = {}                # mint -> Tape, insertion ordered
        self.positions = {}            # mint -> Position
        self.cooldown_until = {}       # mint -> slot
        self.round_tripped = set()     # mints bought >= 0.01 SOL and later sold
        self.bought_mints = set()      # mints with a qualifying buy sent
        self.start_slot = None

    # -- tape maintenance ----------------------------------------------------
    def _tape(self, mint, slot):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = Tape(slot)
            self.tapes[mint] = tape
        return tape

    def _ingest(self, batch):
        slot = batch["slot"]
        if self.start_slot is None:
            self.start_slot = slot
        for event in batch["events"]:
            mint = event["mint"]
            kind = event["event"]
            if kind == "CreateEvent":
                tape = self._tape(mint, event["slot"])
                tape.created_slot = event["slot"]
                tape.creator = event.get("creator") or event.get("user")
            elif kind == "TradeEvent":
                tape = self._tape(mint, event["slot"])
                sol = int(event["sol_amount"]) / SOL
                if not event["is_buy"]:
                    sol = -sol
                    if tape.creator is not None and event.get("user") == tape.creator:
                        tape.creator_sold_slot = event["slot"]
                v_sol = int(event["virtual_sol_reserves"])
                v_tok = int(event["virtual_token_reserves"])
                price = (v_sol / v_tok) if v_tok else 0.0
                tape.trades.append((event["slot"], sol, event.get("user"), price))
                # Keep a little more than the entry window; older rows are
                # only needed as the window's opening price.
                horizon = slot - WINDOW_SLOTS - 30
                while tape.trades and tape.trades[0][0] < horizon:
                    tape.trades.popleft()
            elif kind == "CompleteEvent":
                self.tapes.pop(mint, None)
        # Learn which mints completed a round trip from our own fills: a sell
        # fill on a mint we bought at least 0.01 SOL of closes the loop.
        for fill in batch.get("fills", []):
            order = fill.get("order") or {}
            mint = fill.get("mint") or order.get("mint")
            side = fill.get("side") or order.get("side")
            status = fill.get("status")
            if mint and side == "sell" and status in (None, "filled", "complete"):
                if mint in self.bought_mints:
                    self.round_tripped.add(mint)

    def _window_stats(self, tape, slot, span):
        """Aggregate the tape over the last `span` slots."""
        net = buy_sol = sell_sol = 0.0
        buys = 0
        buyers = {}
        first_price = last_price = high_price = None
        for t_slot, sol, user, price in tape.trades:
            if t_slot < slot - span:
                continue
            if first_price is None:
                first_price = price
            last_price = price
            if high_price is None or price > high_price:
                high_price = price
            net += sol
            if sol > 0:
                buy_sol += sol
                buys += 1
                if user is not None:
                    buyers[user] = buyers.get(user, 0.0) + sol
            else:
                sell_sol -= sol
        return {
            "net": net, "buy_sol": buy_sol, "sell_sol": sell_sol,
            "buys": buys, "buyers": buyers,
            "first_price": first_price, "last_price": last_price,
            "high_price": high_price,
        }

    # -- valuation -------------------------------------------------------------
    @staticmethod
    def _value_ratio(state, mint):
        """Estimated liquidation value over cost, fees roughly included."""
        holding = state.positions.get(mint)
        curve = state.curves.get(mint)
        if holding is None or curve is None or holding.cost_lamports <= 0:
            return None
        if curve.virtual_token_reserves <= 0:
            return None
        gross = holding.token_amount * curve.virtual_quote_reserves \
            // curve.virtual_token_reserves
        net = gross * 9875 // 10_000   # about 125 bps of sell-side fees
        return net / holding.cost_lamports

    # -- main decision ---------------------------------------------------------
    def on_batch(self, state, batch):
        self._ingest(batch)
        slot = batch["slot"]
        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        orders = []

        # Forget positions the account no longer holds and that have no buy
        # still in flight; start their re-entry cooldown.
        pending_buys = {p.order["mint"] for p in state.pending.values()
                        if p.order["side"] == "buy"}
        for mint in list(self.positions):
            if mint not in state.positions and mint not in pending_buys:
                del self.positions[mint]
                self.cooldown_until[mint] = slot + COOLDOWN_SLOTS

        def send(order, cost):
            nonlocal free
            if len(orders) >= caps["max_orders_per_batch"]:
                return False
            if free < cost + tx:
                return False
            orders.append(order)
            free -= cost + tx
            return True

        # 1) Exits first: they free seats and cash for everything else.
        for mint, pos in list(self.positions.items()):
            holding = state.positions.get(mint)
            if holding is None or pos.exit_sent:
                continue
            if any(p.order["mint"] == mint for p in state.pending.values()):
                continue
            curve = state.curves.get(mint)
            if curve is not None and curve.complete:
                continue            # the replay closes it for us
            ratio = self._value_ratio(state, mint)
            held = slot - pos.first_slot
            sell_all = False
            sell_half = False
            if pos.probe:
                sell_all = True     # probes exist only to complete a round trip
            elif ratio is not None:
                pos.peak_ratio = max(pos.peak_ratio, ratio)
                tape = self.tapes.get(mint)
                flow = self._window_stats(tape, slot, FLOW_SLOTS)["net"] \
                    if tape is not None else 0.0
                creator_dumped = tape is not None and \
                    slot - tape.creator_sold_slot <= FLOW_SLOTS
                if ratio - 1.0 <= STOP_LOSS:
                    sell_all = True
                elif pos.peak_ratio - 1.0 >= TRAIL_ARM and \
                        ratio <= pos.peak_ratio * (1.0 - TRAIL_DROP):
                    sell_all = True
                elif not pos.banked and ratio - 1.0 >= TAKE_PROFIT:
                    sell_half = True
                elif held >= MAX_HOLD_SLOTS:
                    sell_all = True
                elif held >= STALE_SLOTS and ratio - 1.0 < STALE_GAIN:
                    sell_all = True
                elif ratio < 1.03 and (flow <= FLOW_EXIT_SOL or creator_dumped):
                    sell_all = True
            elif held >= MAX_HOLD_SLOTS:
                sell_all = True
            if sell_all:
                if send({"side": "sell", "mint": mint,
                         "token_amount": holding.token_amount,
                         "max_slippage_bps": SELL_SLIPPAGE_BPS}, 0):
                    pos.exit_sent = True
            elif sell_half:
                half = holding.token_amount // 2
                if half > 0 and send({"side": "sell", "mint": mint,
                                      "token_amount": half,
                                      "max_slippage_bps": SELL_SLIPPAGE_BPS}, 0):
                    pos.banked = True

        # 2) Ladder adds into strength on positions already held.
        for mint, pos in list(self.positions.items()):
            if pos.probe or pos.exit_sent or pos.adds >= MAX_ADDS:
                continue
            if mint not in state.positions:
                continue
            if slot - pos.last_buy_slot < ADD_GAP_SLOTS:
                continue
            if pos.spent >= pos.stake_cap:
                continue
            ratio = self._value_ratio(state, mint)
            if ratio is None or ratio < 0.995:
                continue
            tape = self.tapes.get(mint)
            if tape is None:
                continue
            if self._window_stats(tape, slot, FLOW_SLOTS)["net"] <= 0:
                continue
            cap = state.max_buy_lamports(mint)
            amount = min(cap, int(ADD_BUY_SOL * SOL),
                         pos.stake_cap - pos.spent)
            if amount < int(MIN_BUY_SOL * SOL):
                continue
            if send({"side": "buy", "mint": mint, "quote_lamports": amount,
                     "max_slippage_bps": BUY_SLIPPAGE_BPS}, amount):
                pos.spent += amount
                pos.adds += 1
                pos.last_buy_slot = slot

        # Seats: momentum may use every seat once probes are no longer
        # needed; until then one seat is held back for a probe.
        probes_done = len(self.round_tripped | self.bought_mints) >= PROBE_TARGET_MINTS
        seat_limit = caps["max_open_positions"] if probes_done else MOMENTUM_SEATS
        committed = state.committed_position_count() + \
            sum(1 for o in orders if o["side"] == "buy"
                and o["mint"] not in state.positions
                and o["mint"] not in pending_buys)

        # 3) New entries from either sleeve, strongest breadth-weighted
        # inflow first. Candidates are collected from this batch's events so
        # a curve is judged on fresh information, then ranked
        # deterministically. Absorption candidates outrank momentum ones at
        # equal score through their larger first rung.
        candidates = []
        seen = set()
        for event in batch["events"]:
            mint = event["mint"]
            if mint in seen or mint in self.positions:
                continue
            seen.add(mint)
            if slot < self.cooldown_until.get(mint, -1):
                continue
            curve = state.curves.get(mint)
            tape = self.tapes.get(mint)
            if curve is None or tape is None or curve.complete:
                continue
            age = slot - tape.created_slot
            if age < MIN_AGE_SLOTS:
                continue
            real_sol = curve.real_quote_reserves / SOL
            if slot - tape.creator_sold_slot <= WINDOW_SLOTS:
                continue            # creator already heading for the exit
            stats = self._window_stats(tape, slot, WINDOW_SLOTS)
            total = stats["buy_sol"] + stats["sell_sol"]
            if total <= 0:
                continue
            buy_share = stats["buy_sol"] / total
            if stats["buy_sol"] > 0 and stats["buyers"] and \
                    max(stats["buyers"].values()) / stats["buy_sol"] > MAX_BUYER_SHARE:
                continue
            first, last, high = stats["first_price"], stats["last_price"], \
                stats["high_price"]
            if not first or not last or not high:
                continue
            rise = last / first - 1.0
            sleeve = None
            if age <= ABS_MAX_AGE_SLOTS \
                    and ABS_MIN_REAL_SOL <= real_sol <= ABS_MAX_REAL_SOL \
                    and stats["net"] >= ABS_MIN_NET_SOL \
                    and stats["buys"] >= ABS_MIN_BUYS \
                    and len(stats["buyers"]) >= ABS_MIN_BUYERS \
                    and buy_share >= ABS_MIN_BUY_SHARE \
                    and ABS_MIN_PRICE_UP <= rise <= ABS_MAX_PRICE_UP:
                sleeve = (ABS_FIRST_BUY_SOL, ABS_MAX_STAKE_SOL)
            if sleeve is None:
                continue
            # Breadth-weighted score: inflow scaled by how many wallets
            # supplied it, so one loud wallet cannot outrank a real crowd.
            score = stats["net"] * min(len(stats["buyers"]), 20) / 20.0
            candidates.append((score, mint, sleeve))
        candidates.sort(key=lambda item: (-item[0], item[1]))

        for _score, mint, (first_buy, stake_cap) in candidates:
            if committed >= seat_limit:
                break
            cap = state.max_buy_lamports(mint)
            amount = min(cap, int(first_buy * SOL))
            if amount < int(MIN_BUY_SOL * SOL):
                continue
            if send({"side": "buy", "mint": mint, "quote_lamports": amount,
                     "max_slippage_bps": BUY_SLIPPAGE_BPS}, amount):
                pos = Position(mint, slot, probe=False,
                               stake_cap=int(stake_cap * SOL))
                pos.spent = amount
                self.positions[mint] = pos
                if amount >= SOL // 100:
                    self.bought_mints.add(mint)
                committed += 1

        # 4) Guardrail probe if the distinct-mint pace is behind. One probe
        # at a time, on a liquid curve we do not already hold, bought just
        # above the round-trip minimum and sold as soon as it lands.
        elapsed = slot - (self.start_slot or slot)
        wanted = 0
        if elapsed > PROBE_START_OFFSET:
            wanted = min(PROBE_TARGET_MINTS,
                         4 + (elapsed - PROBE_START_OFFSET) // PROBE_PACE_SLOTS)
        covered = len(self.round_tripped | self.bought_mints)
        probe_open = any(p.probe for p in self.positions.values())
        if covered < wanted and not probe_open and \
                committed < caps["max_open_positions"]:
            best = None
            for event in batch["events"]:
                mint = event["mint"]
                if mint in self.positions or mint in self.bought_mints:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                real_sol = curve.real_quote_reserves / SOL
                if real_sol < PROBE_MIN_REAL_SOL or real_sol > 78.0:
                    continue
                if best is None or real_sol > best[0]:
                    best = (real_sol, mint)
            if best is not None:
                mint = best[1]
                amount = min(state.max_buy_lamports(mint),
                             int(PROBE_SOL * SOL))
                if amount >= SOL // 100 and send(
                        {"side": "buy", "mint": mint,
                         "quote_lamports": amount,
                         "max_slippage_bps": BUY_SLIPPAGE_BPS}, amount):
                    pos = Position(mint, slot, probe=True)
                    pos.spent = amount
                    self.positions[mint] = pos
                    self.bought_mints.add(mint)

        return orders


_bot = Bot()

if __name__ == "__main__":
    makefun_bot.run(_bot.on_batch)
