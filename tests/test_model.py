"""The arithmetic: valuation, allocation and FIFO cost basis."""

import unittest

from app.main import _float
from app.model import fifo_summary, plan_holding_transfer

from .base import DbTest


def lot(side, qty, price, fee=0, date="2026-01-01", premium=0):
    return {"side": side, "quantity": qty, "price": price, "fee": fee,
            "trade_date": date, "premium": premium, "currency": "USD"}


class Fifo(unittest.TestCase):
    def test_sell_matches_oldest_buys_first(self):
        s = fifo_summary([lot("buy", 10, 100), lot("buy", 10, 200), lot("sell", 15, 300)])
        self.assertAlmostEqual(s["quantity"], 5)
        self.assertAlmostEqual(s["cost_basis"], 1000)          # 5 left at 200
        self.assertAlmostEqual(s["realized"], 4500 - 2000)     # 10 at 100 + 5 at 200

    def test_fees_raise_cost_and_cut_proceeds(self):
        s = fifo_summary([lot("buy", 10, 100, fee=10), lot("sell", 5, 120, fee=5)])
        self.assertAlmostEqual(s["avg_cost"], 101)
        self.assertAlmostEqual(s["realized"], 595 - 505)

    def test_overselling_is_reported_and_gains_nothing_extra(self):
        s = fifo_summary([lot("buy", 2, 100), lot("sell", 5, 150)])
        self.assertAlmostEqual(s["oversold"], 3)
        self.assertAlmostEqual(s["realized"], 100)

    def test_transfer_out_realizes_nothing(self):
        s = fifo_summary([lot("buy", 10, 100), lot("transfer_out", 4, 999)])
        self.assertAlmostEqual(s["realized"], 0)
        self.assertAlmostEqual(s["cost_basis"], 600)

    def test_network_fee_keeps_the_whole_basis(self):
        slices, basis, short = plan_holding_transfer(
            [lot("buy", 1, 100, date="2025-01-01"), lot("buy", 1, 300, date="2025-06-01")],
            1.5, 1.2)
        self.assertEqual(short, 0)
        self.assertAlmostEqual(basis, 250)
        self.assertAlmostEqual(sum(s["quantity"] for s in slices), 1.2)
        self.assertAlmostEqual(sum(s["quantity"] * s["price"] for s in slices), 250)
        self.assertEqual([s["trade_date"] for s in slices], ["2025-01-01", "2025-06-01"])


class TypedNumbers(unittest.TestCase):
    def test_accepts_what_people_type(self):
        for raw, want in {"$1,234.56": 1234.56, "¥1 234 567": 1234567, "(1,200)": -1200,
                          "25%": 25, "-5": -5, "": None, None: None}.items():
            self.assertEqual(_float(raw), want, raw)

    def test_refuses_what_is_not_a_number(self):
        for raw in ("abc", "$$", "1e400", "12abc"):
            with self.assertRaises(ValueError, msg=raw):
                _float(raw)


class Valuation(DbTest):
    def test_net_worth_across_currencies_and_debts(self):
        self.query("UPDATE fx_rates SET usd_per_unit=0.01 WHERE currency='JPY'")
        self.item("Bank", amount=1000)
        self.item("Yen", amount=50000, currency="JPY")
        self.item("Card", "liability", amount=300)
        p = self.portfolio()
        self.assertAlmostEqual(p["assets"], 1500)
        self.assertAlmostEqual(p["net_worth"], 1200)

    def test_property_counts_as_equity(self):
        self.item("Home", "property", "real_estate", amount=500000, loan_balance=300000)
        p = self.portfolio()
        self.assertAlmostEqual(p["net_worth"], 200000)
        self.assertAlmostEqual(p["gross_assets"], 500000)

    def test_allocation_leaves_out_the_excluded_bucket(self):
        self.item("A", bucket="cash", amount=300)
        self.item("B", bucket="stocks", amount=100)
        self.item("Salary", bucket="job_income", amount=9999)
        b = {x["key"]: x for x in self.portfolio()["buckets"]}
        self.assertAlmostEqual(b["cash"]["actual_pct"], 75)
        self.assertAlmostEqual(b["stocks"]["drift_usd"], 400 * .125 - 100)
        self.assertEqual(b["job_income"]["actual_pct"], 0)

    def test_metal_weights_are_valued_in_troy_ounces(self):
        gold = self.item("Bar", "priced", ticker="XAU", asset_class="metal", unit="g",
                         quantity=31.1034768, last_price=2000, price_currency="USD")
        self.assertAlmostEqual(self.holding(gold)["value_usd"], 2000)

    def test_unpriced_holding_is_stale_not_zero(self):
        h = self.item("New", "priced", ticker="ABC", asset_class="stock", quantity=5)
        self.assertIsNone(self.holding(h)["value_usd"])
        self.assertEqual([i["id"] for i in self.portfolio()["stale"]], [h])
