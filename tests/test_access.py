"""Signing in, the guess limit, and changing the passphrase."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from app import auth

from . import DATA_DIR, PASSWORD
from .base import AppTest

NEW = "brand-new-phrase"


class Access(AppTest):
    def change(self, client=None, current=PASSWORD, new=NEW, confirm=None):
        return (client or self.client).post("/settings/passphrase", data={
            "current": current, "new": new, "confirm": new if confirm is None else confirm})

    def restart(self):
        """What startup does with the files in the data folder."""
        auth.ensure_password()

    def test_everything_needs_signing_in(self):
        c = self.new_client()
        for path in ("/", "/items", "/settings/backups", "/backups/export.json"):
            self.assertIn("/login?next=", c.get(path).headers["location"])
        self.assertEqual(c.post("/items", data={}).status_code, 401)
        self.assertEqual(c.get("/healthz").status_code, 200)

    def test_sign_in_and_out(self):
        c = self.new_client()
        self.assertEqual(self.sign_in(c, "wrong").status_code, 401)
        self.assertEqual(self.sign_in(c).status_code, 303)
        self.assertEqual(c.get("/items").status_code, 200)
        c.post("/logout")
        self.assertEqual(c.get("/items").status_code, 303)

    def test_sign_in_never_redirects_elsewhere(self):
        for target in ("//evil.example", "https://evil.example", "/\\evil.example"):
            r = self.new_client().post("/login", data={"password": PASSWORD, "next": target})
            self.assertEqual(r.headers["location"], "/")

    def test_guesses_sent_together_are_limited(self):
        def slow(_):
            time.sleep(0.05)
            return False

        for path, data in (("/login", {"password": "guess"}),
                           ("/settings/passphrase",
                            {"current": "guess", "new": NEW, "confirm": NEW})):
            auth._failures.clear()
            with mock.patch.object(auth, "check_password", side_effect=slow) as check, \
                    ThreadPoolExecutor(30) as pool:
                list(pool.map(lambda _: self.client.post(path, data=data), range(30)))
            self.assertEqual(check.call_count, auth.MAX_ATTEMPTS, path)

    def test_limit_cools_down_then_resets(self):
        ip = "x"
        self.assertEqual([auth.begin_attempt(ip) for _ in range(8)], [0] * 8)
        self.assertGreater(auth.begin_attempt(ip), 0)
        auth._failures[ip] = (8, time.time() - auth.COOLDOWN_SECONDS - 1)
        self.assertEqual(auth.begin_attempt(ip), 0)
        self.assertGreater(auth.begin_attempt(ip), 0)
        auth._failures[ip] = (50, time.time() - auth.WINDOW_SECONDS - 1)
        self.assertEqual([auth.begin_attempt(ip) for _ in range(8)], [0] * 8)

    def test_signing_in_clears_the_count(self):
        for _ in range(7):
            self.sign_in(self.new_client(), "wrong")
        self.assertEqual(self.sign_in(self.new_client()).status_code, 303)
        self.assertEqual(auth._failures, {})

    def test_changing_the_passphrase_signs_other_devices_out(self):
        other = self.new_client()
        self.sign_in(other)
        self.assertSaved(self.change())
        self.assertEqual(self.client.get("/items").status_code, 200)
        self.assertEqual(other.get("/items").status_code, 303)
        self.assertEqual(self.sign_in(other, PASSWORD).status_code, 401)
        self.assertEqual(self.sign_in(other, NEW).status_code, 303)
        self.restart()
        self.assertEqual(self.client.get("/items").status_code, 200)

    def test_resetting_a_forgotten_passphrase_revives_no_session(self):
        lost = self.new_client()
        self.sign_in(lost)
        self.change()
        os.remove(os.path.join(DATA_DIR, auth.HASH_FILE))
        self.restart()
        self.assertEqual(lost.get("/items").status_code, 303)
        self.assertEqual(self.client.get("/items").status_code, 303)
        self.assertEqual(self.sign_in(lost, PASSWORD).status_code, 303)
        self.assertEqual(lost.get("/items").status_code, 200)

    def test_unsuitable_passphrases_are_refused(self):
        self.assertRefused(self.change(current="wrong"), "incorrect")
        self.assertRefused(self.change(new="short"), "at least")
        self.assertRefused(self.change(confirm="different"), "match")
        self.assertRefused(self.change(new="changeme-now"), "easy to guess")
        self.assertRefused(self.change(new=" " + NEW), "space")
        self.assertRefused(self.change(new=PASSWORD), "already")
        self.assertFalse(os.path.exists(os.path.join(DATA_DIR, auth.HASH_FILE)))

    def test_failing_to_save_keeps_the_old_passphrase(self):
        with mock.patch.object(auth, "_write_private", side_effect=OSError("read-only")):
            self.assertRefused(self.change(), "nothing changed")
        self.assertEqual(self.client.get("/items").status_code, 200)
        self.assertEqual(self.sign_in(self.new_client()).status_code, 303)

    def test_a_damaged_passphrase_file_stops_startup(self):
        with open(os.path.join(DATA_DIR, auth.HASH_FILE), "w") as fh:
            fh.write("{broken")
        with self.assertRaises(RuntimeError):
            self.restart()
