"""Importing a trade-history spreadsheet."""

import io

import openpyxl

from .base import AppTest


class Import(AppTest):
    def upload(self, rows, sheet="Crypto"):
        book = openpyxl.Workbook()
        book.active.title = sheet
        for row in [["Date", "Platform", "Ticker", "Crypto", "Quantity", "Total Paid"], *rows]:
            book.active.append(row)
        buf = io.BytesIO()
        book.save(buf)
        return self.client.post("/import/upload", files={"file": ("trades.xlsx", buf.getvalue())})

    def commit(self):
        return self.post("/import/commit", confirm="IMPORT")

    def test_import_then_roll_back(self):
        self.assertSaved(self.upload([["2025-01-01", "Ledger", "BTC", "Bitcoin", 2, 20000],
                                      ["2025-06-01", "Ledger", "BTC", "Bitcoin", -1, -30000]]))
        self.assertEqual(self.query("SELECT * FROM lots"), [])       # preview only
        self.assertRefused(self.post("/import/commit", confirm="yes"), "nothing was changed")
        self.assertSaved(self.commit())
        btc = self.holding(self.value("SELECT id FROM items WHERE ticker='BTC'"))
        self.assertAlmostEqual(btc["effective_quantity"], 1)
        self.assertAlmostEqual(btc["cost_basis_usd"], 10000)
        self.assertAlmostEqual(btc["realized_usd"], 20000)
        batch = self.value("SELECT id FROM import_batches")
        self.assertSaved(self.post(f"/import/batches/{batch}/rollback"))
        self.assertEqual(self.query("SELECT * FROM lots") + self.query("SELECT * FROM items"), [])

    def test_oversold_holding_is_held_back(self):
        self.upload([["2025-01-01", "Ledger", "BTC", "Bitcoin", 1, 100],
                     ["2025-02-01", "Ledger", "BTC", "Bitcoin", -5, -900],
                     ["2025-01-01", "Ledger", "ETH", "Ether", 3, 300]])
        self.assertIn("held back", self.messages(self.commit())["msg"])
        self.assertEqual([r["ticker"] for r in self.query("SELECT ticker FROM items")], ["ETH"])

    def test_unreadable_rows_are_reported(self):
        self.upload([["2025-01-01", "Ledger", "BTC", "Bitcoin", "two", 100],
                     ["2025-01-01", "Ledger", "ETH", "Ether", 3, 300]])
        self.assertIn("a number", self.client.get("/import").text)

    def test_other_files_are_refused(self):
        self.assertRefused(self.upload([], sheet="Holiday plans"), "No recognised sheets")
        r = self.client.post("/import/upload", files={"file": ("x.xlsx", b"junk")})
        self.assertRefused(r)
