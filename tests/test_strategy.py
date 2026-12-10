"""Synthetic tests: drive the strategy through the vendored SDK state."""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "vendor"))

import main  # noqa: E402
import makefun_bot  # noqa: E402

MINT = "A" * 44
SOL = 1_000_000_000


def hello():
    return {
        "type": "hello",
        "protocol": "agent-fun/replay/v2",
        "seed": "1",
        "capital": {"lamports": str(10 * SOL)},
        "caps": {
            "max_open_positions": 5,
            "max_order_bps_of_real_reserve": 100,
            "max_orders_per_batch": 16,
            "shorts": False,
            "leverage": False,
        },
        "latency_slots": 2,
        "fees": {
            "protocol_bps_fallback": 95,
            "creator_bps_fallback": 30,
            "base_fee_lamports": "5000",
            "priority_fee_lamports": "100000",
            "failed_tx_bps": 200,
        },
    }


def batch(seq, slot, events, positions=None, cash=10 * SOL):
    return {
        "type": "batch",
        "seq": seq,
        "slot": slot,
        "events": events,
        "marks": [],
        "fills": [],
        "account": {"cash_lamports": str(cash), "positions": positions or []},
    }


def create(slot):
    return {
        "event": "CreateEvent", "mint": MINT, "slot": slot,
        "virtual_token_reserves": "1000000",
        "virtual_quote_reserves": str(30 * SOL),
        "real_token_reserves": "800000",
    }


def trade(slot, i, v_quote_sol, real_sol=5):
    return {
        "event": "TradeEvent", "mint": MINT, "slot": slot, "is_buy": True,
        "user": f"buyer{i}", "quote_amount": str(SOL // 2),
        "virtual_token_reserves": "1000000",
        "virtual_quote_reserves": str(int(v_quote_sol * SOL)),
        "real_token_reserves": "700000",
        "real_quote_reserves": str(real_sol * SOL),
    }


class StrategyTest(unittest.TestCase):
    def setUp(self):
        self.state = makefun_bot.BotState(hello())
        self.strategy = main.Strategy()

    def feed(self, b):
        self.state.apply_batch(b)
        orders = self.strategy.on_batch(self.state, b)
        # Every returned order must pass the SDK's protocol validation.
        self.state.to_orders(orders)
        return orders

    def test_buys_coin_with_demand_evidence(self):
        self.assertEqual(self.feed(batch(0, 1000, [create(1000)])), [])
        events = [trade(1040, i, 30 + i * 1.3) for i in range(12)]  # -> ~1.48x
        orders = self.feed(batch(1, 1040, events))
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["side"], "buy")
        self.assertEqual(orders[0]["mint"], MINT)
        # Capped at 1% of the 5 SOL real reserve.
        self.assertEqual(orders[0]["quote_lamports"], 5 * SOL // 100)

    def test_no_rebuy_and_take_profit_exit(self):
        self.feed(batch(0, 1000, [create(1000)]))
        self.feed(batch(1, 1040, [trade(1040, i, 30 + i * 1.3) for i in range(12)]))
        position = [{"mint": MINT, "token_amount": "1100",
                     "cost_lamports": str(5 * SOL // 100)}]
        orders = self.feed(batch(2, 1100, [trade(1100, 99, 70)],
                                 positions=position, cash=10 * SOL - 5 * SOL // 100))
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["side"], "sell")
        self.assertEqual(orders[0]["token_amount"], 1100)

    def test_weak_coin_is_ignored(self):
        self.feed(batch(0, 1000, [create(1000)]))
        events = [trade(1040, i, 30.5) for i in range(3)]
        self.assertEqual(self.feed(batch(1, 1040, events)), [])

    def test_malformed_batch_does_not_crash(self):
        weird = {"type": "batch", "seq": 0, "slot": 5,
                 "events": [None, {"event": "TradeEvent"}, {"mint": 7}],
                 "marks": [], "fills": [],
                 "account": {"cash_lamports": str(10 * SOL), "positions": []}}
        # Call the strategy directly: the harness never sends such events,
        # but the strategy itself must still not raise on them.
        self.assertEqual(self.strategy.on_batch(self.state, weird), [])


if __name__ == "__main__":
    unittest.main()
