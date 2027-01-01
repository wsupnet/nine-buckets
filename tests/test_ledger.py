"""Money and holdings moving between items, and being put back."""

from unittest import mock

from app import jobs, prices

from .base import AppTest


class Ledger(AppTest):
    def stock(self, name="VTI", **cols):
        return self.item(name, "priced", "stocks", ticker="VTI", asset_class="stock",
                         last_price=150, price_currency="USD", **cols)

    def buy(self, item_id, funded_from="external", **data):
        return self.post(f"/items/{item_id}/lots", **{
            "side": "buy", "trade_date": "2026-01-05", "quantity": "10", "price": "100",
            "funded_from": str(funded_from), **data})

    def test_buying_with_cash_debits_it_and_deleting_restores_it(self):
        cash, vti = self.item("Cash", amount=5000), self.stock()
        self.assertSaved(self.buy(vti, cash, fee="5"))
        self.assertAlmostEqual(self.amount(cash), 3995)
        self.assertAlmostEqual(self.portfolio()["net_worth"], 3995 + 1500)
        lot = self.value("SELECT id FROM lots")
        self.assertSaved(self.post(f"/lots/{lot}/delete"))
        self.assertAlmostEqual(self.amount(cash), 5000)

    def test_selling_credits_cash(self):
        cash, vti = self.item("Cash", amount=0), self.stock()
        self.assertSaved(self.buy(vti))
        self.assertSaved(self.buy(vti, cash, side="sell", quantity="4", price="150", fee="1"))
        self.assertAlmostEqual(self.amount(cash), 599)
        self.assertAlmostEqual(self.holding(vti)["realized_usd"], 199)

    def test_a_lot_needs_a_funding_choice_and_sane_numbers(self):
        vti = self.stock()
        self.assertRefused(self.buy(vti, ""), "where the money came from")
        self.assertRefused(self.buy(vti, quantity="0"))
        self.assertRefused(self.buy(vti, quantity="ten"))
        self.assertRefused(self.buy(vti, trade_date="05/01/2026"))
        self.assertEqual(self.query("SELECT * FROM lots"), [])

    def test_overselling_is_flagged(self):
        vti = self.stock()
        self.buy(vti)
        r = self.buy(vti, side="sell", quantity="12")
        self.assertIn("more than its ledger holds", self.messages(r)["err"])

    def test_moving_money_keeps_net_worth_and_reverses(self):
        a, b = self.item("Bank", amount=1000), self.item("Broker", amount=0)
        card = self.item("Card", "liability", amount=400)
        before = self.portfolio()["net_worth"]
        self.assertSaved(self.post("/transfers", from_item=a, to_item=b, amount="250"))
        self.assertSaved(self.post("/transfers", from_item=a, to_item=card, amount="100"))
        self.assertEqual([self.amount(i) for i in (a, b, card)], [650, 250, 300])
        self.assertAlmostEqual(self.portfolio()["net_worth"], before)
        for t in self.query("SELECT id FROM transfers"):
            self.assertSaved(self.post(f"/transfers/{t['id']}/delete"))
        self.assertEqual([self.amount(i) for i in (a, b, card)], [1000, 0, 400])

    def test_moving_money_converts_currency(self):
        self.query("UPDATE fx_rates SET usd_per_unit=0.01 WHERE currency='JPY'")
        a, yen = self.item("Bank", amount=100), self.item("Yen", amount=0, currency="JPY")
        self.assertSaved(self.post("/transfers", from_item=a, to_item=yen, amount="10"))
        self.assertAlmostEqual(self.amount(yen), 1000)

    def test_moving_a_holding_carries_its_basis_and_reverses(self):
        a, b = self.stock("Broker A"), self.stock("Broker B")
        self.buy(a)
        move = dict(from_item=a, to_item=b, quantity="4", moved_on="2026-02-01")
        self.assertSaved(self.post("/holding-transfers", **move))
        ha, hb = self.holding(a), self.holding(b)
        self.assertAlmostEqual(ha["cost_basis_usd"], 600)
        self.assertAlmostEqual(hb["cost_basis_usd"], 400)
        self.assertAlmostEqual(ha["realized_usd"] + hb["realized_usd"], 0)
        self.assertRefused(self.post("/holding-transfers", **{**move, "quantity": "50"}),
                           "ledger only holds")
        # Neither half of a move can be deleted alone.
        half = self.value("SELECT id FROM lots WHERE side='transfer_in'")
        self.assertRefused(self.post(f"/lots/{half}/delete"), "one half")
        tid = self.value("SELECT id FROM holding_transfers")
        self.assertSaved(self.post(f"/holding-transfers/{tid}/delete"))
        self.assertAlmostEqual(self.holding(a)["cost_basis_usd"], 1000)

    def test_linked_business_is_worth_your_share(self):
        biz = self.item("Shop", "manual", "business", amount=1)
        self.assertSaved(self.post("/business", item_id=biz, ownership_pct="50", linked="1"))
        sheet = self.value("SELECT id FROM business_sheets")
        self.post(f"/business/{sheet}/lines", side="asset", name="Stock", amount="1000")
        self.post(f"/business/{sheet}/lines", side="liability", name="Loan", amount="400")
        self.assertAlmostEqual(self.holding(biz)["value_usd"], 300)
        cash = self.item("Cash", amount=10)
        self.assertRefused(self.post("/transfers", from_item=cash, to_item=biz, amount="5"))


class Items(AppTest):
    def test_add_edit_and_refuse(self):
        self.assertSaved(self.post("/items", name="Bank", kind="cash", amount="$1,000"))
        iid = self.value("SELECT id FROM items")
        r = self.post(f"/items/{iid}/inline", field="amount", value="1,250.50")
        self.assertEqual((r.json()["ok"], r.json()["prev"]), (True, "1000"))
        self.assertEqual(self.amount(iid), 1250.5)
        for data in (dict(name=" ", kind="cash"), dict(name="X", kind="nope"),
                     dict(name="X", kind="cash", currency="XXX"),
                     dict(name="X", kind="cash", amount="lots"),
                     dict(name="X", kind="cash", bucket_id="999")):
            self.assertRefused(self.post("/items", **data))
        r = self.post(f"/items/{iid}/inline", field="name", value="x")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.value("SELECT COUNT(*) FROM items"), 1)

    def test_an_item_that_money_moved_through_can_be_deleted(self):
        a, b = self.item("A", amount=10), self.item("B", amount=0)
        self.post("/transfers", from_item=a, to_item=b, amount="5")
        c = self.item("C", amount=7)
        self.post("/transfers", from_item=b, to_item=c, amount="2")
        self.assertIn("1 money transfer record.", self.assertSaved(self.post(f"/items/{a}/delete")))
        self.assertEqual([self.amount(i) for i in (b, c)], [3, 9])
        self.assertEqual(self.value("SELECT COUNT(*) FROM transfers"), 1)   # B to C stays
        self.assertEqual(self.client.get("/items").status_code, 200)

    def test_cash_that_paid_for_a_holding_can_be_deleted(self):
        cash = self.item("Cash", amount=1000)
        vti = self.item("VTI", "priced", ticker="VTI", asset_class="stock", last_price=100)
        self.post(f"/items/{vti}/lots", trade_date="2026-01-05", quantity="2", price="100",
                  funded_from=cash)
        self.assertSaved(self.post(f"/items/{cash}/delete"))
        self.assertAlmostEqual(self.holding(vti)["cost_basis_usd"], 200)
        lot = self.value("SELECT id FROM lots")
        self.assertSaved(self.post(f"/lots/{lot}/delete"))

    def test_names_are_escaped(self):
        self.item("<script>alert(1)</script>", amount=1)
        self.assertNotIn("<script>alert(1)", self.client.get("/items").text)

    def test_one_bad_ticker_does_not_stop_the_refresh(self):
        for t in ("GOOD", "BAD"):
            self.item(t, "priced", ticker=t, asset_class="stock", quantity=1)

        def fetch(ticker, cls):
            if ticker == "BAD":
                raise prices.PriceError("delisted")
            return 42.0, "USD"

        with mock.patch.object(prices, "fetch_price", fetch):
            ok, failures = jobs.refresh_all_prices()
        self.assertEqual(ok, 1)
        self.assertIn(("BAD", "delisted"), failures)
        self.assertEqual(self.value("SELECT last_price FROM items WHERE name='GOOD'"), 42)

    def test_snapshot_keeps_the_figures_of_the_day(self):
        iid = self.item("Bank", bucket="cash", amount=100)
        self.assertSaved(self.post("/snapshots", label="Jan"))
        self.query("UPDATE items SET amount=999 WHERE id=?", iid)
        self.assertEqual(self.value("SELECT net_worth_usd FROM snapshots"), 100)
        self.assertSaved(self.post("/snapshots/manual", taken_on="2020-12-31",
                                   assets="5,000", liabilities="1000"))
        self.assertEqual(
            self.value("SELECT net_worth_usd FROM snapshots WHERE taken_at LIKE '2020%'"), 4000)
