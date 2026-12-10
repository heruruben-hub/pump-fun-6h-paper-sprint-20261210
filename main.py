"""Selective momentum rotation bot for the Pump.fun 6h paper sprint.

Original strategy, written for this entry. Protocol: agent-fun/replay/v2 via
the vendored makefun_bot shim (see vendor/makefun_bot.py).

Idea
----
Most freshly launched bonding-curve coins die quickly, and round-trip fees
(protocol + creator, roughly 1.25% each side, plus a fixed tx fee) punish
indiscriminate buying. So this bot only buys a coin after the market itself
has shown evidence of demand, and it rotates capital quickly:

* Entry evidence (all must hold, with a late-window loosening described
  below): the coin is at least a few seconds old, has seen a minimum number
  of trades from several distinct buyers, recent flow is buy-dominated, the
  price has risen moderately from launch (momentum, but not a vertical
  blow-off), and the real SOL reserve sits in a liquid-but-not-late band.
* Sizing: a fixed target stake, clipped by the harness size cap
  (1% of real reserve), by free cash, and by a minimum that keeps every
  buy above the 0.01 SOL round-trip guardrail threshold.
* Exits: take-profit, a trailing stop once a position has run, a hard
  stop-loss, a flow-reversal exit, and time exits so capital keeps rotating
  through enough distinct coins (the guardrail needs round trips on at
  least 20 coins while at most 5 positions may be open).
* One entry per mint, ever: no averaging down, no re-buying a coin that
  already had its chance, which also keeps distinct-coin count honest.
* Pace control: if the window is passing and too few distinct coins have
  been bought, the entry filters loosen in steps; if the pace is healthy
  they stay strict. This trades selectivity against the 20-coin guardrail
  instead of guessing one fixed threshold.

Everything is deterministic: no clock, no randomness, no environment reads;
ties are broken by mint address. Missing or malformed fields are treated as
"no signal" rather than raising, so a weird batch can never crash the run.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# --- sizing -------------------------------------------------------------
TARGET_STAKE = LAMPORTS * 12 // 100          # 0.12 SOL per position
MIN_STAKE = LAMPORTS * 15 // 1000            # 0.015 SOL (> 0.01 guardrail)
CASH_RESERVE = LAMPORTS // 2                 # keep 0.5 SOL unspent buffer

# --- entry filters (strict tier) ----------------------------------------
MIN_AGE_SLOTS = 30                           # ~12s after creation
MAX_AGE_SLOTS = 9000                         # ~1h; older coins are stale
MIN_TRADES = 10
MIN_BUYERS = 5
MIN_BUY_SHARE = 0.62                         # recent flow buy fraction
MIN_PRICE_MULT = 1.25                        # vs first observed price
MAX_PRICE_MULT = 6.0                         # avoid chasing blow-offs
MIN_REAL_RESERVE = 2 * LAMPORTS              # liquidity floor (SOL)
MAX_REAL_RESERVE = 65 * LAMPORTS             # avoid near-graduation entries

# --- exits ---------------------------------------------------------------
TAKE_PROFIT = 0.45                           # +45% estimated net proceeds
TRAIL_ARM = 0.25                             # trailing stop arms at +25%
TRAIL_GIVEBACK = 0.35                       # exit if gain falls 35% from peak gain
STOP_LOSS = -0.20                            # -20%
SOFT_HOLD_SLOTS = 1800                       # ~12 min: leave if not working
HARD_HOLD_SLOTS = 5400                       # ~36 min: leave regardless
FLOW_EXIT_SHARE = 0.35                       # recent buy share collapse

BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 3000                     # exit certainty over price

# Roughly 6h of slots; only used for pace loosening, never for hard stops.
WINDOW_SLOTS = 54_000
DISTINCT_GOAL = 26                           # aim above the 20-coin guardrail


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    """Per-mint evidence gathered from the event stream."""

    __slots__ = (
        "mint", "first_slot", "first_price", "trades", "buyers",
        "recent", "peak_price", "bought_slot",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.first_slot = slot
        self.first_price = None
        self.trades = 0
        self.buyers = set()
        self.recent = deque(maxlen=24)       # (is_buy, lamports) recent flow
        self.peak_price = 0.0
        self.bought_slot = None

    def buy_share(self):
        buy = sum(a for is_buy, a in self.recent if is_buy)
        total = sum(a for _, a in self.recent)
        return (buy / total) if total > 0 else 0.0


class Strategy:
    def __init__(self):
        self.coins = {}
        self.bought = set()                  # mints ever bought (one shot each)
        self.entry_slot = {}                 # mint -> slot our buy was decided
        self.peak_gain = {}                  # mint -> best estimated gain seen
        self.start_slot = None

    # -- observation ------------------------------------------------------
    def observe(self, state, batch):
        slot = _int(batch.get("slot"), state.slot)
        if self.start_slot is None:
            self.start_slot = slot
        for event in batch.get("events") or []:
            if not isinstance(event, dict):
                continue
            mint = event.get("mint")
            if not isinstance(mint, str) or not mint:
                continue
            coin = self.coins.get(mint)
            if coin is None:
                coin = self.coins[mint] = Coin(mint, _int(event.get("slot"), slot))
            kind = event.get("event")
            if kind == "TradeEvent":
                coin.trades += 1
                amount = _int(event.get("quote_amount")) or _int(event.get("sol_amount"))
                is_buy = bool(event.get("is_buy"))
                coin.recent.append((is_buy, max(amount, 0)))
                user = event.get("user")
                if is_buy and isinstance(user, str) and user:
                    coin.buyers.add(user)
        # Refresh price anchors from the shim's curve table.
        for mint, coin in self.coins.items():
            curve = state.curves.get(mint)
            price = self._price(curve)
            if price is None:
                continue
            if coin.first_price is None:
                coin.first_price = price
            if price > coin.peak_price:
                coin.peak_price = price

    @staticmethod
    def _price(curve):
        if curve is None:
            return None
        v_token = getattr(curve, "virtual_token_reserves", 0) or 0
        v_quote = getattr(curve, "virtual_quote_reserves", 0) or 0
        if v_token <= 0 or v_quote <= 0:
            return None
        return v_quote / v_token

    def _estimated_gain(self, state, mint, holding):
        """Estimated net gain fraction if we sold the whole position now.

        Constant-product proceeds against the virtual reserves, less a
        1.5% allowance for protocol/creator fees on the sell side.
        """
        curve = state.curves.get(mint)
        if curve is None or holding is None:
            return None
        cost = getattr(holding, "cost_lamports", 0) or 0
        tokens = getattr(holding, "token_amount", 0) or 0
        v_token = getattr(curve, "virtual_token_reserves", 0) or 0
        v_quote = getattr(curve, "virtual_quote_reserves", 0) or 0
        if cost <= 0 or tokens <= 0 or v_token <= 0 or v_quote <= 0:
            return None
        proceeds = v_quote * tokens / (v_token + tokens) * 0.985
        return proceeds / cost - 1.0

    # -- pace / filter tiers ----------------------------------------------
    def _tier(self, slot):
        """0 = strict, 1 = loosened, 2 = urgent (guardrail pace at risk)."""
        if self.start_slot is None:
            return 0
        elapsed = max(slot - self.start_slot, 0)
        expected = DISTINCT_GOAL * elapsed / WINDOW_SLOTS
        behind = expected - len(self.bought)
        if elapsed > WINDOW_SLOTS * 0.55 and len(self.bought) < 14:
            return 2
        if behind > 4 or (elapsed > WINDOW_SLOTS * 0.3 and len(self.bought) < 8):
            return 1
        return 0

    def _passes(self, state, coin, slot, tier):
        curve = state.curves.get(coin.mint)
        if curve is None or getattr(curve, "complete", False):
            return False
        age = slot - coin.first_slot
        min_age = MIN_AGE_SLOTS if tier == 0 else 12
        max_age = MAX_AGE_SLOTS if tier < 2 else MAX_AGE_SLOTS * 2
        if age < min_age or age > max_age:
            return False
        if coin.trades < (MIN_TRADES if tier == 0 else 5):
            return False
        if len(coin.buyers) < (MIN_BUYERS if tier == 0 else 3):
            return False
        if coin.buy_share() < (MIN_BUY_SHARE if tier == 0 else 0.52):
            return False
        price = self._price(curve)
        if price is None or not coin.first_price:
            return False
        mult = price / coin.first_price
        lo = MIN_PRICE_MULT if tier == 0 else 1.08
        hi = MAX_PRICE_MULT if tier < 2 else 10.0
        if mult < lo or mult > hi:
            return False
        # Not buying the exact top tick of a spike: require price to be at
        # least slightly off its peak, or the peak to be the entry zone.
        if coin.peak_price > 0 and price > coin.peak_price * 0.995 and mult > 3.0:
            return False
        real = getattr(curve, "real_quote_reserves", 0) or 0
        if real < (MIN_REAL_RESERVE if tier == 0 else LAMPORTS):
            return False
        if real > MAX_REAL_RESERVE:
            return False
        return True

    def _score(self, state, coin):
        curve = state.curves.get(coin.mint)
        price = self._price(curve) or 0.0
        mult = price / coin.first_price if coin.first_price else 1.0
        # Prefer solid-but-not-vertical momentum, broad buyer base, and
        # buy-dominated flow; all bounded so no single term dominates.
        momentum = min(mult, 4.0)
        breadth = min(len(coin.buyers), 30) / 30.0
        flow = coin.buy_share()
        activity = min(coin.trades, 60) / 60.0
        return momentum + breadth + flow + activity

    # -- decision ----------------------------------------------------------
    def on_batch(self, state, batch):
        try:
            self.observe(state, batch)
        except Exception:
            pass  # observation must never take the bot down
        slot = _int(batch.get("slot"), getattr(state, "slot", 0))
        caps = (state.hello or {}).get("caps") or {}
        max_orders = _int(caps.get("max_orders_per_batch"), 16)
        max_positions = _int(caps.get("max_open_positions"), 5)
        if max_orders <= 0:
            return []
        try:
            tx_fee = state.tx_fee_lamports()
            free_cash = state.free_cash_lamports()
            committed = state.committed_position_count()
        except Exception:
            return []
        pending_mints = set()
        try:
            for pending in state.pending.values():
                pending_mints.add(pending.order.get("mint"))
        except Exception:
            pass

        orders = []

        # 1) Exits first: freeing a slot matters more than a new entry.
        for mint in sorted(state.positions):
            if len(orders) >= max_orders or mint in pending_mints:
                continue
            holding = state.positions[mint]
            gain = self._estimated_gain(state, mint, holding)
            if gain is not None:
                self.peak_gain[mint] = max(self.peak_gain.get(mint, gain), gain)
            held_for = slot - self.entry_slot.get(mint, slot)
            coin = self.coins.get(mint)
            reason = False
            if gain is not None:
                peak = self.peak_gain.get(mint, gain)
                if gain >= TAKE_PROFIT:
                    reason = True
                elif gain <= STOP_LOSS:
                    reason = True
                elif peak >= TRAIL_ARM and gain <= peak * (1.0 - TRAIL_GIVEBACK):
                    reason = True
                elif held_for >= SOFT_HOLD_SLOTS and gain < 0.05:
                    reason = True
                elif (
                    coin is not None and len(coin.recent) >= 8
                    and coin.buy_share() < FLOW_EXIT_SHARE and gain < 0.10
                    and held_for >= 300
                ):
                    reason = True
            if held_for >= HARD_HOLD_SLOTS:
                reason = True
            curve = state.curves.get(mint)
            if curve is not None and getattr(curve, "complete", False):
                reason = False  # harness closes completed curves itself
            if reason and holding.token_amount > 0 and free_cash > tx_fee:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                free_cash -= tx_fee
                committed -= 1

        # 2) Entries, best evidence first, mint address breaks ties.
        tier = self._tier(slot)
        candidates = []
        for mint, coin in self.coins.items():
            if mint in self.bought or mint in state.positions or mint in pending_mints:
                continue
            try:
                if self._passes(state, coin, slot, tier):
                    candidates.append((-self._score(state, coin), mint))
            except Exception:
                continue
        candidates.sort()
        for _, mint in candidates:
            if len(orders) >= max_orders or committed >= max_positions:
                break
            try:
                cap = state.max_buy_lamports(mint)
            except Exception:
                continue
            stake = min(TARGET_STAKE, cap)
            if stake < MIN_STAKE:
                continue
            if free_cash - stake - tx_fee < CASH_RESERVE and len(self.bought) >= 20:
                continue
            if free_cash < stake + tx_fee:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": stake,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.bought.add(mint)
            self.entry_slot[mint] = slot
            coin = self.coins.get(mint)
            if coin is not None:
                coin.bought_slot = slot
            free_cash -= stake + tx_fee
            committed += 1

        self._prune(slot)
        return orders[:max_orders]

    def _prune(self, slot):
        """Drop stale evidence for coins we will never buy, bounding memory."""
        if len(self.coins) < 4000:
            return
        stale = [
            mint for mint, coin in self.coins.items()
            if mint not in self.bought and slot - coin.first_slot > MAX_AGE_SLOTS * 2
        ]
        for mint in stale:
            del self.coins[mint]


_strategy = Strategy()


def on_batch(state, batch):
    return _strategy.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
