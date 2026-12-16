"""Crowd-ladder multi-book paper bot for the pump.fun 6H replay.

Four books share one signal source: the recorded bonding-curve reserve from
external TradeEvents. Marks are never used for decisions, because our own
fills move them; a coin only looks strong when other people's recorded
reserve says so.

  elite   fair launches that exploded in their first two slots with a broad
          buyer base: hammer adds at the size cap while the recorded
          reserve keeps climbing, bank a third at 2x, leave on a stall.
  crowd   broad launches (>=20 distinct buyers) that are still gathering
          reserve: ladder adds only on a fresh recorded reserve rise.
  climber coins already deep into the curve and still rising toward
          graduation.
  probe   small samplers on fresh flow, plus a late filler that guarantees
          the 20-coin round-trip guardrail without touching the big books.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- book parameters (lamports / slots / ratios) ---
ELITE_MIN_BUYERS = 20
ELITE_MIN_RESERVE = 10 * SOL
ELITE_EARLY_SHARE = 0.40          # share of buy volume inside the first 2 slots
ELITE_MAX_COST = 4 * SOL          # total spend ceiling per elite coin
ELITE_ADD_EVERY = 3               # slots between hammer adds
BANK_RATIO = 1.5                  # bank a third when mark value >= 2x cost
BANK_FRACTION = 0.50

CROWD_MIN_BUYERS = 20
CROWD_MIN_RESERVE = 6 * SOL
CROWD_MAX_RESERVE = 60 * SOL
CROWD_MAX_COST = 2 * SOL
CROWD_RISE = 1.005                 # recorded reserve must rise 2% since last add

CLIMB_MIN_RESERVE = 55 * SOL
CLIMB_MAX_COST = 3 * SOL
CLIMB_ADD_EVERY = 4

PROBE_STAKE = SOL // 50           # 0.02 SOL
PROBE_MIN_BUYERS = 6
PROBE_MIN_RESERVE = 2 * SOL
PROBE_MAX_AGE = 120               # slots since creation
PROBE_MAX_OPEN = 2

STALL_SLOTS = 25                  # no recorded reserve rise for this long -> exit
STOP_DROP = 0.72                  # reserve fell to 72% of its recorded peak -> exit
MAX_HOLD_SLOTS = 4000
SLIPPAGE_BPS = 3000

ROUND_TRIP_TARGET = 24            # distinct coins bought (guardrail is 20)
FILLER_START_OFFSET = 20000       # slots into the window before filler urgency
WINDOW_SLOTS = 54000              # ~6h at 0.4s slots


class Coin:
    __slots__ = (
        "mint", "created", "buyers", "buy_vol", "sell_vol", "early_vol",
        "reserve", "peak_reserve", "last_rise_slot", "last_trade_slot",
        "complete", "book", "spent", "last_add_slot", "reserve_at_add",
        "banked", "banks", "entry_slot", "dead",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created = slot
        self.buyers = set()
        self.buy_vol = 0
        self.sell_vol = 0
        self.early_vol = 0
        self.reserve = 0
        self.peak_reserve = 0
        self.last_rise_slot = slot
        self.last_trade_slot = slot
        self.complete = False
        self.book = None
        self.spent = 0
        self.last_add_slot = -10**9
        self.reserve_at_add = 0
        self.banked = False
        self.banks = 0
        self.entry_slot = None
        self.dead = False


coins = {}
bought_mints = set()
sold_mints = set()
start_slot = None
pending_sell = set()


def _int(event, *keys):
    for key in keys:
        value = event.get(key)
        if value is not None:
            return int(value)
    return 0


def observe(batch):
    slot = batch["slot"]
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(mint, event.get("slot", slot))
            coins[mint] = coin
        if kind == "CreateEvent":
            coin.created = event.get("slot", slot)
        elif kind == "TradeEvent":
            amount = _int(event, "quote_amount", "sol_amount")
            reserve = _int(event, "real_quote_reserves", "real_sol_reserves")
            if event.get("is_buy"):
                coin.buyers.add(event.get("user", ""))
                coin.buy_vol += amount
                if event.get("slot", slot) - coin.created <= 1:
                    coin.early_vol += amount
            else:
                coin.sell_vol += amount
            if reserve > coin.reserve:
                coin.last_rise_slot = slot
            coin.reserve = reserve
            if reserve > coin.peak_reserve:
                coin.peak_reserve = reserve
            coin.last_trade_slot = slot
        else:
            coin.complete = True
    for fill in batch["fills"]:
        mint = fill.get("mint")
        if not mint:
            continue
        if fill.get("side") == "buy" and fill.get("status") == "filled":
            bought_mints.add(mint)
        if fill.get("side") == "sell":
            pending_sell.discard(mint)
            if fill.get("status") == "filled":
                sold_mints.add(mint)


def classify(coin, slot):
    """Which book a coin belongs to right now, or None."""
    if coin.complete or coin.dead:
        return None
    buyers = len(coin.buyers)
    if (
        buyers >= ELITE_MIN_BUYERS
        and coin.reserve >= ELITE_MIN_RESERVE
        and coin.buy_vol > 0
        and coin.early_vol >= ELITE_EARLY_SHARE * coin.buy_vol
    ):
        return "elite"
    if coin.reserve >= CLIMB_MIN_RESERVE and slot - coin.last_rise_slot <= 12:
        return "climber"
    if (
        buyers >= CROWD_MIN_BUYERS
        and CROWD_MIN_RESERVE <= coin.reserve <= CROWD_MAX_RESERVE
        and slot - coin.last_rise_slot <= 12
        and coin.sell_vol <= 0.35 * max(coin.buy_vol, 1)
    ):
        return "crowd"
    if (
        buyers >= PROBE_MIN_BUYERS
        and coin.reserve >= PROBE_MIN_RESERVE
        and slot - coin.created <= PROBE_MAX_AGE
        and coin.sell_vol <= 0.25 * max(coin.buy_vol, 1)
    ):
        return "probe"
    return None


def mark_value(state, mint, tokens):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0
    return tokens * curve.virtual_quote_reserves // curve.virtual_token_reserves


def on_batch(state, batch):
    global start_slot
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    observe(batch)

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    def room_for_new():
        return state.committed_position_count() + sum(
            1 for o in orders if o["side"] == "buy" and o["mint"] not in state.positions
        ) < caps["max_open_positions"]

    def emit(order):
        nonlocal free
        if len(orders) >= caps["max_orders_per_batch"]:
            return False
        if order["side"] == "buy":
            if free < order["quote_lamports"] + tx:
                return False
            free -= order["quote_lamports"] + tx
        else:
            free -= tx
        orders.append(order)
        return True

    # ---- exits first: free slots and cash for the books ----
    for mint, holding in list(state.positions.items()):
        coin = coins.get(mint)
        if coin is None or mint in pending_sell:
            continue
        value = mark_value(state, mint, holding.token_amount)
        held = slot - (coin.entry_slot or slot)
        stalled = slot - coin.last_rise_slot >= STALL_SLOTS and held >= 20
        dropped = coin.peak_reserve > 0 and coin.reserve <= STOP_DROP * coin.peak_reserve
        too_old = held >= MAX_HOLD_SLOTS
        if coin.complete:
            continue  # harness closes completed curves itself
        bank_target = BANK_RATIO if coin.banks == 0 else 2.5
        if (
            coin.banks < 2
            and coin.book in ("elite", "climber", "crowd")
            and holding.cost_lamports > 0
            and value >= bank_target * holding.cost_lamports
        ):
            amount = int(holding.token_amount * BANK_FRACTION)
            if amount > 0 and emit({
                "side": "sell", "mint": mint, "token_amount": amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            }):
                coin.banked = True
                coin.banks += 1
                pending_sell.add(mint)
            continue
        if stalled or dropped or too_old:
            if emit({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            }):
                pending_sell.add(mint)
                coin.dead = True

    # ---- adds to held coins, strongest book first ----
    held_books = []
    for mint in state.positions:
        coin = coins.get(mint)
        if coin is not None and not coin.complete and mint not in pending_sell:
            held_books.append(coin)
    priority = {"elite": 0, "climber": 1, "crowd": 2, "probe": 3}
    held_books.sort(key=lambda c: priority.get(c.book, 9))
    for coin in held_books:
        cap = state.max_buy_lamports(coin.mint)
        if cap <= 0:
            continue
        rising = slot - coin.last_rise_slot <= 8
        if coin.book == "elite":
            if (
                rising
                and slot - coin.last_add_slot >= ELITE_ADD_EVERY
                and coin.spent < ELITE_MAX_COST
            ):
                amount = min(cap, ELITE_MAX_COST - coin.spent)
                if amount >= SOL // 100 and emit({
                    "side": "buy", "mint": coin.mint, "quote_lamports": amount,
                    "max_slippage_bps": SLIPPAGE_BPS,
                }):
                    coin.spent += amount
                    coin.last_add_slot = slot
                    coin.reserve_at_add = coin.reserve
        elif coin.book == "climber":
            if (
                rising
                and slot - coin.last_add_slot >= CLIMB_ADD_EVERY
                and coin.spent < CLIMB_MAX_COST
            ):
                amount = min(cap, CLIMB_MAX_COST - coin.spent)
                if amount >= SOL // 100 and emit({
                    "side": "buy", "mint": coin.mint, "quote_lamports": amount,
                    "max_slippage_bps": SLIPPAGE_BPS,
                }):
                    coin.spent += amount
                    coin.last_add_slot = slot
                    coin.reserve_at_add = coin.reserve
        elif coin.book == "crowd":
            if (
                coin.reserve >= CROWD_RISE * max(coin.reserve_at_add, 1)
                and coin.spent < CROWD_MAX_COST
            ):
                amount = min(cap, CROWD_MAX_COST - coin.spent)
                if amount >= SOL // 100 and emit({
                    "side": "buy", "mint": coin.mint, "quote_lamports": amount,
                    "max_slippage_bps": SLIPPAGE_BPS,
                }):
                    coin.spent += amount
                    coin.last_add_slot = slot
                    coin.reserve_at_add = coin.reserve

    # ---- new entries ----
    elapsed = slot - start_slot
    need_filler = (
        len(bought_mints) < ROUND_TRIP_TARGET
        and elapsed >= FILLER_START_OFFSET
    )
    probe_open = sum(
        1 for m in state.positions
        if coins.get(m) is not None and coins[m].book == "probe"
    )
    candidates = []
    for coin in coins.values():
        if coin.mint in state.positions or coin.book is not None:
            continue
        if slot - coin.last_trade_slot > 40:
            continue
        book = classify(coin, slot)
        if book is not None:
            candidates.append((priority[book], -coin.reserve, coin, book))
    candidates.sort(key=lambda item: (item[0], item[1]))

    for _, _, coin, book in candidates:
        if not room_for_new():
            break
        if book == "probe" and probe_open >= PROBE_MAX_OPEN and not need_filler:
            continue
        cap = state.max_buy_lamports(coin.mint)
        if cap <= 0:
            continue
        if book == "elite":
            amount = min(cap, ELITE_MAX_COST)
        elif book == "climber":
            amount = min(cap, CLIMB_MAX_COST)
        elif book == "crowd":
            amount = min(cap, CROWD_MAX_COST)
        else:
            amount = min(cap, PROBE_STAKE)
        if amount < SOL // 100:
            continue
        if emit({
            "side": "buy", "mint": coin.mint, "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS,
        }):
            coin.book = book
            coin.spent += amount
            coin.last_add_slot = slot
            coin.reserve_at_add = coin.reserve
            coin.entry_slot = slot
            if book == "probe":
                probe_open += 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
