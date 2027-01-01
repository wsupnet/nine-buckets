"""Pages, preferences and release notes."""

import re

from app import jobs, settings
from app.version import RELEASES, VERSION

from .base import AppTest

PAGES = ["/dashboard", "/items", "/holdings", "/accounts", "/business", "/allocation",
         "/history", "/import", "/settings", "/settings/passphrase", "/settings/backups",
         "/settings/whats-new"]


class Pages(AppTest):
    def check_pages(self):
        for path in PAGES:
            with self.subTest(path):
                r = self.client.get(path)
                self.assertEqual(r.status_code, 200)
                for link in set(re.findall(r'href="(/[^"#]*)"', r.text)):
                    self.assertLess(self.client.get(link).status_code, 400, link)

    def test_pages_load_on_an_empty_database(self):
        self.check_pages()

    def test_pages_load_with_sample_data(self):
        from app.db import seed_demo_data
        seed_demo_data()
        self.post("/snapshots")
        self.check_pages()


class Preferences(AppTest):
    def appearance(self, headers=None, **changes):
        data = {"layout": "side", "theme": "dark", "start_page": "items", **changes}
        return self.client.post("/settings/appearance", data=data, headers=headers)

    def schedule(self, **changes):
        return self.post("/settings/schedule", **{
            "refresh_hours": "6", "backup_hours": "12", "backup_days": "90", **changes})

    def test_appearance_applies_to_every_page(self):
        self.assertSaved(self.appearance())
        html = self.client.get("/history").text
        self.assertIn('data-theme="dark"', html)
        self.assertIn('class="layout-side"', html)
        self.assertEqual(self.client.get("/").headers["location"], "/items")

    def test_appearance_answers_json_when_saved_in_place(self):
        headers = {"accept": "application/json"}
        self.assertEqual(self.appearance(headers).json(), {"ok": True})
        bad = self.appearance(headers, theme="neon")
        self.assertEqual((bad.status_code, bad.json()["ok"]), (400, False))

    def test_unknown_options_are_refused(self):
        self.assertRefused(self.appearance(start_page="//evil.example"))
        self.assertEqual(self.client.get("/").headers["location"], "/dashboard")

    def test_schedule_takes_effect_at_once(self):
        self.assertSaved(self.schedule())
        self.assertEqual(jobs._schedule, {"refresh_hours": 6, "backup_hours": 12})

    def test_bad_numbers_save_nothing(self):
        for bad in ("0", "-1", "1.5", "abc", "", "721"):
            self.assertRefused(self.schedule(refresh_hours=bad), "whole number")
        self.assertEqual(self.query("SELECT * FROM settings WHERE key != 'seen_version'"), [])

    def test_damaged_values_fall_back_to_defaults(self):
        self.query("INSERT INTO settings VALUES ('theme','\"><script>'),('backup_days','-5')")
        r = self.client.get("/settings")
        self.assertEqual(r.status_code, 200)
        self.assertIn('data-theme="system"', r.text)
        self.assertIn('name="backup_days" value="30"', r.text)


class ReleaseNotes(AppTest):
    def shown(self):
        return self.client.get("/dashboard").text.count('class="release"')

    def seen(self, version):
        self.query("DELETE FROM settings WHERE key='seen_version'")
        if version:
            self.query("INSERT INTO settings VALUES ('seen_version', ?)", version)

    def test_new_install_shows_nothing(self):
        self.assertEqual(self.shown(), 0)

    def test_update_shows_what_was_missed_until_dismissed(self):
        self.seen(None)
        self.assertEqual(self.shown(), 1)
        self.seen(RELEASES[-1]["version"])
        self.assertEqual(self.shown(), len(RELEASES) - 1)
        self.client.post("/settings/whats-new/seen")
        self.assertEqual(self.shown(), 0)

    def test_releases_are_newest_first(self):
        order = [settings.parse(r["version"]) for r in RELEASES]
        self.assertEqual(order, sorted(order, reverse=True))
        self.assertEqual(VERSION, RELEASES[0]["version"])
