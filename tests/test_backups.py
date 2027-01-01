"""Backups, restore and the reset command."""

import contextlib
import io
import json
import os
import sqlite3
import time
from unittest import mock

from app import jobs, reset

from .base import AppTest

UPLOADED = "networth-uploaded-restore.db"


class Backups(AppTest):
    def setUp(self):
        super().setUp()
        self.bank = self.item("Bank", amount=100)

    def backup(self, label="manual"):
        return jobs.backup_database(label=label)["file"]

    def path(self, name):
        return os.path.join(jobs.backup_dir(), name)

    def alter(self, name, *statements):
        con = sqlite3.connect(self.path(name))
        for sql in statements:
            con.execute(sql)
        con.commit()
        con.close()

    def restore(self, name, confirm="RESTORE"):
        return self.post("/backups/restore", name=name, confirm=confirm)

    def upload(self, filename, content):
        return self.client.post("/backups/upload", files={"file": (filename, content)})

    def test_restore_brings_data_back_and_saves_what_was_there(self):
        name = self.backup()
        self.query("UPDATE items SET amount=999")
        self.assertRefused(self.restore(name, "no"), "nothing was changed")
        self.assertEqual(self.amount(self.bank), 999)
        self.assertSaved(self.restore(name))
        self.assertEqual(self.amount(self.bank), 100)
        safety = next(b for b in os.listdir(jobs.backup_dir()) if "pre-restore" in b)
        # Restoring writes another safety copy, named to the second: keep this one apart.
        os.rename(self.path(safety), self.path("networth-safety.db"))
        self.assertSaved(self.restore("networth-safety.db"))
        self.assertEqual(self.amount(self.bank), 999)

    def test_names_cannot_leave_the_backup_folder(self):
        for name in ("../networth.db", "/etc/passwd", "networth-x.txt", "", "networth-no.db"):
            self.assertIsNone(jobs.resolve_backup(name), name)

    def test_backup_from_before_settings_keeps_current_ones(self):
        name = self.backup()
        self.alter(name, "DROP TABLE settings")
        self.query("INSERT INTO settings VALUES ('theme','dark')")
        self.assertSaved(self.restore(name))
        self.assertEqual(self.value("SELECT value FROM settings WHERE key='theme'"), "dark")

    def test_restoring_reloads_the_schedule(self):
        self.query("INSERT INTO settings VALUES ('refresh_hours','3')")
        name = self.backup()
        self.query("DELETE FROM settings WHERE key='refresh_hours'")
        self.assertSaved(self.restore(name))
        self.assertEqual(jobs._schedule["refresh_hours"], 3)

    def test_unreadable_settings_table_is_refused(self):
        name = self.backup()
        self.alter(name, "DROP TABLE settings", "CREATE TABLE settings (a TEXT, b TEXT)")
        with open(self.path(name), "rb") as fh:
            self.assertRefused(self.upload("x.db", fh.read()), "settings table")
        self.assertRefused(self.restore(name), "settings table")
        self.assertEqual(self.client.get("/items").status_code, 200)

    def test_failed_restore_puts_the_data_back(self):
        name = self.backup()
        self.query("UPDATE items SET amount=999")
        with mock.patch.object(jobs, "upgrade_restored", side_effect=sqlite3.Error("boom")):
            self.assertRefused(self.restore(name), "put back")
        self.assertEqual(self.amount(self.bank), 999)

    def test_json_export_round_trip(self):
        export = self.client.get("/backups/export.json").content
        self.query("DELETE FROM items")
        self.assertSaved(self.upload("x.json", export))
        self.assertEqual(self.query("SELECT * FROM items"), [])      # only staged so far
        self.assertSaved(self.restore(UPLOADED))
        self.assertEqual(self.amount(self.bank), 100)

    def test_unrelated_files_are_refused(self):
        bad = json.dumps({"tables": {"items": "x"}}).encode()
        for name, content in (("x.db", b"junk"), ("x.json", b"{}"), ("x.json", bad),
                              ("x.txt", b"hi")):
            self.assertRefused(self.upload(name, content))
            self.assertIsNone(jobs.resolve_backup(UPLOADED))

    def test_old_backups_go_by_the_saved_setting(self):
        name = self.backup()
        age = time.time() - 10 * 86400
        os.utime(self.path(name), (age, age))
        self.assertEqual(jobs.prune_backups(), 0)
        self.query("INSERT INTO settings VALUES ('backup_days','7')")
        self.assertEqual(jobs.prune_backups(), 1)

    def test_an_expired_backup_can_still_be_restored(self):
        name = self.backup()
        os.utime(self.path(name), (0, 0))
        self.assertSaved(self.restore(name))

    def test_automatic_backup_skips_an_empty_database(self):
        self.query("DELETE FROM items")
        self.assertIsNone(jobs.backup_database(skip_if_empty=True)["file"])


class Reset(AppTest):
    def run_reset(self, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            return reset.main(list(args))

    def test_needs_confirmation(self):
        self.item("Bank", amount=1)
        self.assertEqual(self.run_reset(), 1)
        self.assertEqual(self.value("SELECT COUNT(*) FROM items"), 1)

    def test_wipes_data_but_keeps_buckets(self):
        self.item("Bank", amount=1)
        self.post("/snapshots")
        self.assertEqual(self.run_reset("--yes"), 0)
        self.assertEqual(self.value("SELECT COUNT(*) FROM items"), 0)
        self.assertEqual(self.value("SELECT COUNT(*) FROM buckets"), 9)
        self.assertEqual(len(jobs.list_backups()), 1)

    def test_works_after_money_was_moved(self):
        a, b = self.item("A", amount=10), self.item("B", amount=0)
        self.assertSaved(self.post("/transfers", from_item=a, to_item=b, amount="5"))
        self.query("INSERT INTO holding_transfers (from_item_id, qty_sent, qty_received,"
                   " moved_on) VALUES (?, 1, 1, '2026-01-01')", a)
        self.query("INSERT INTO import_batches (imported_at) VALUES ('2026-01-01')")
        self.post("/snapshots")
        self.assertEqual(self.run_reset("--yes", "--buckets-too"), 0)
        kept = {"settings", "fx_rates", "coin_ids"}
        for t in self.query("SELECT name FROM sqlite_master WHERE type='table'"
                            " AND name NOT LIKE 'sqlite_%'"):
            if t["name"] not in kept:
                self.assertEqual(self.value(f"SELECT COUNT(*) FROM {t['name']}"), 0, t["name"])
