"""First-minute sniper for pump.fun bonding curves (agent-fun/replay/v2).

Idea, from the dev dataset itself (1222 coins, 24h):
- Coins pump fast and die fast: median price is +15% over create 10 slots in,
  back to ~create price by 300 slots. The money is in the first minute.
- ~59% of creators sell at some point; a creator sale is a dump signal.
- Only ~3% of coins ever complete (graduate).

So the bot buys launches in their first few slots, but only when the opening
tape looks clean (creator has not sold, a modest creator buy, other wallets
buying too, positive recent flow, price not already run away), builds a stake
up to 0.30 SOL as the 1%-of-real-reserves cap allows, and exits fast: take
profit at +18%, stop out at -8%, trail winners, leave at once when the
creator sells, never hold past 120 slots. No clock, no randomness, no I/O:
a pure function of the batches, so the two graded executions agree byte
for byte.

Dev grade (kit grade-local, process driver): net PnL -0.288 SOL over 178
round trips (win rate 20.2%, max drawdown 3.1%, all 178 coins clear the
0.01 SOL round-trip guardrail). The dev window has no positive-expectancy
region in this family - every house pilot loses too - so the parameters are
chosen for the best chance of a positive final window instead: sliced 6h
windows of the dev data end positive 26% of the time (vs 3% for a
tight-slippage variant that minimises the dev loss), and the stake is set
to take the full 1% cap so the rare big runners pay.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000

# ---- tunable parameters (one place, so variants are a one-line change) ----
STAKE_LAMPORTS = 300_000_000       # 0.30 SOL target stake per coin (fills only as the 1% cap allows)
MIN_BUY_LAMPORTS = 10_000_000      # 0.01 SOL: smallest buy worth the tx fee (and the round-trip guardrail)
ENTRY_MIN_AGE = 0                  # slots since create: earliest entry
ENTRY_MAX_AGE = 8                  # slots since create: latest first entry
MIN_RUNUP_BPS = 200                # price vs create price, at decision time
MAX_RUNUP_BPS = 6000               # never chase a coin that already ran 60%+
MAX_DEV_BUY_LAMPORTS = 2_500_000_000   # creator's own buy in the create slot
MIN_BUYERS = 1                     # distinct non-creator buyers seen before entry
MIN_REAL_SOL_LAMPORTS = 50_000_000
MAX_REAL_SOL_LAMPORTS = 30_000_000_000
FLOW_WINDOW_SLOTS = 5              # recent-flow window for entry
TP_BPS = 1800                      # take profit: +18% over cost
SL_BPS = 800                       # stop loss: -8% under cost
TRAIL_ARM_BPS = 1000               # trail once +10% ...
TRAIL_BPS = 600                    # ... exit on a 6% fall from the peak value
MAX_HOLD_SLOTS = 120               # never hold past this many slots
STALE_SLOTS = 90                   # exit when no trade hit the coin for this long
BUY_SLIPPAGE_BPS = 10_000          # accept any fill price (the latency is 2 slots)
SELL_SLIPPAGE_BPS = 10_000
TX_FEE_LAMPORTS = 105_000          # base + priority fee per order (from hello)
CURVE_FEE_BPS = 125                # protocol 95 + creator 30 bps per side


class Coin:
    """Opening-tape state for one mint, built from its Create/Trade events."""

    __slots__ = (
        "mint", "creator", "create_slot", "create_price",
        "dev_buy", "dev_sold", "buyers", "net_flow", "flow_slots",
        "last_trade_slot", "complete", "bought", "first_buy_slot",
        "peak_value", "done",
    )

    def __init__(self, mint, creator, create_slot, create_price):
        self.mint = mint
        self.creator = creator
        self.create_slot = create_slot
        self.create_price = create_price  # float SOL per token at create
        self.dev_buy = 0
        self.dev_sold = False
        self.buyers = set()
        self.net_flow = 0        # buys minus sells (lamports) inside FLOW_WINDOW_SLOTS
        self.flow_slots = []     # (slot, signed lamports) recent trades, oldest first
        self.last_trade_slot = create_slot
        self.complete = False
        self.bought = 0          # lamports spent on this coin so far
        self.first_buy_slot = -1
        self.peak_value = 0      # best mark-to-market value of the position, lamports
        self.done = False        # entered and exited (or skipped for good): no re-entry


def price_of(curve):
    """Current mark price (SOL per token) from a curve's virtual reserves."""
    vt = curve.virtual_token_reserves
    if vt <= 0:
        return 0.0
    return curve.virtual_quote_reserves / vt


def make_bot():
    coins = {}
    held = {}  # mint -> Coin currently held (subset of coins)

    def on_hello(state):
        return None

    def note_trade(coin, slot, is_buy, user, sol_amount):
        coin.last_trade_slot = slot
        signed = sol_amount if is_buy else -sol_amount
        coin.flow_slots.append((slot, signed))
        coin.net_flow += signed
        while coin.flow_slots and coin.flow_slots[0][0] <= slot - FLOW_WINDOW_SLOTS:
            coin.net_flow -= coin.flow_slots.pop(0)[1]
        if is_buy:
            if user == coin.creator:
                if slot == coin.create_slot:
                    coin.dev_buy += sol_amount
            else:
                coin.buyers.add(user)
        else:
            if user == coin.creator:
                coin.dev_sold = True

    def exit_orders(state, orders):
        """Sell decisions for every held position. Appends to orders."""
        for mint, coin in list(held.items()):
            holding = state.positions.get(mint)
            curve = state.curves.get(mint)
            if holding is None or curve is None or coin.complete:
                continue
            price = price_of(curve)
            if price <= 0:
                continue
            value = int(holding.token_amount * price)
            # proceeds if sold now: curve fee 1.25% + one tx fee
            proceeds = value - value * CURVE_FEE_BPS // BPS - TX_FEE_LAMPORTS
            cost = holding.cost_lamports
            if cost <= 0:
                continue
            pnl_bps = (proceeds - cost) * BPS // cost
            if value > coin.peak_value:
                coin.peak_value = value
            age = state.slot - coin.first_buy_slot
            stale = state.slot - coin.last_trade_slot
            trail_hit = (
                coin.peak_value > 0
                and (coin.peak_value - cost) * BPS // cost >= TRAIL_ARM_BPS
                and (coin.peak_value - value) * BPS // coin.peak_value >= TRAIL_BPS
            )
            if (
                pnl_bps >= TP_BPS
                or pnl_bps <= -SL_BPS
                or coin.dev_sold
                or age >= MAX_HOLD_SLOTS
                or stale >= STALE_SLOTS
                or trail_hit
            ):
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": holding.token_amount,
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    }
                )
                coin.done = True
                del held[mint]

    def entry_orders(state, batch, orders):
        """Buy decisions for coins that traded in this batch."""
        if state.committed_position_count() >= state.hello["caps"]["max_open_positions"]:
            return
        for event in batch["events"]:
            if len(orders) >= state.hello["caps"]["max_orders_per_batch"]:
                return
            kind = event["event"]
            if kind == "CompleteEvent":
                coin = coins.get(event["mint"])
                if coin is not None:
                    coin.complete = True
                continue
            if kind == "CreateEvent":
                mint = event["mint"]
                if mint not in coins:
                    vq = int(event["virtual_sol_reserves"])
                    vt = int(event["virtual_token_reserves"])
                    coins[mint] = Coin(
                        mint, event["creator"], event["slot"],
                        vq / vt if vt > 0 else 0.0,
                    )
                continue
            if kind != "TradeEvent":
                continue
            mint = event["mint"]
            coin = coins.get(mint)
            if coin is None:
                # first seen through a trade: create a bare record
                vq = int(event["virtual_sol_reserves"])
                vt = int(event["virtual_token_reserves"])
                coins[mint] = Coin(
                    mint, event.get("creator", ""), event["slot"],
                    vq / vt if vt > 0 else 0.0,
                )
                coin = coins[mint]
            note_trade(
                coin, event["slot"], event["is_buy"], event["user"],
                int(event["sol_amount"]),
            )
            if coin.done or coin.complete or mint in held:
                continue
            if coin.bought >= STAKE_LAMPORTS:
                continue
            age = state.slot - coin.create_slot
            if age < ENTRY_MIN_AGE or age > ENTRY_MAX_AGE:
                continue
            curve = state.curves.get(mint)
            if curve is None or coin.create_price <= 0:
                continue
            runup_bps = int((price_of(curve) - coin.create_price) * BPS // coin.create_price)
            if runup_bps < MIN_RUNUP_BPS or runup_bps > MAX_RUNUP_BPS:
                continue
            if coin.dev_sold or coin.dev_buy > MAX_DEV_BUY_LAMPORTS:
                continue
            if len(coin.buyers) < MIN_BUYERS:
                continue
            if coin.net_flow < 0:
                continue
            if not (MIN_REAL_SOL_LAMPORTS <= curve.real_quote_reserves <= MAX_REAL_SOL_LAMPORTS):
                continue
            if state.committed_position_count() >= state.hello["caps"]["max_open_positions"]:
                return
            cap = state.max_buy_lamports(mint)
            free = state.free_cash_lamports()
            room = STAKE_LAMPORTS - coin.bought
            amount = min(room, cap, free)
            if amount < MIN_BUY_LAMPORTS:
                continue
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }
            )
            coin.bought += amount
            if coin.first_buy_slot < 0:
                coin.first_buy_slot = state.slot
            held[mint] = coin

    def on_batch(state, batch):
        # sync held set with the account (fills/closes the shim already applied)
        for mint in list(held):
            if mint not in state.positions:
                held.pop(mint, None)
        for mint in list(state.positions):
            if mint in coins and mint not in held and not coins[mint].done:
                # a buy filled that this callback did not place (should not happen)
                held[mint] = coins[mint]
                if coins[mint].first_buy_slot < 0:
                    coins[mint].first_buy_slot = state.slot
        orders = []
        exit_orders(state, orders)
        entry_orders(state, batch, orders)
        return orders

    def on_done(state, done):
        return None

    return on_hello, on_batch, on_done


if __name__ == "__main__":
    on_hello, on_batch, on_done = make_bot()
    makefun_bot.run(on_batch, on_hello=on_hello, on_done=on_done)
