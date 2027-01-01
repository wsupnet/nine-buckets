"""Shared setup: an empty database per test, no network, and a signed-in client."""

import os
import shutil
import unittest
from contextlib import closing
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

from . import DATA_DIR, PASSWORD
from app import auth, config, db, jobs, main, prices


def no_network(*args, **kwargs):
    raise prices.PriceError("tests don't use the network")


class DbTest(unittest.TestCase):
    """A fresh database in the temporary folder."""

    def setUp(self):
        assert db.DB_PATH.startswith(DATA_DIR), "refusing to run outside the test folder"
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
        for patch in (mock.patch.object(prices, "_get", no_network),
                      mock.patch.object(config, "APP_PASSWORD", PASSWORD),
                      # The real count is slow on purpose; the logic is the same.
                      mock.patch.object(auth, "HASH_ROUNDS", 1000)):
            patch.start()
            self.addCleanup(patch.stop)
        auth._failures.clear()
        auth._chosen = auth._last_change = None
        db.init_db()
        jobs.load_schedule()

    def query(self, sql, *args):
        with closing(db.connect()) as conn:
            rows = [dict(r) for r in conn.execute(sql, args)]
            conn.commit()
        return rows

    def value(self, sql, *args):
        return next(iter(self.query(sql, *args)[0].values()))

    def item(self, name, kind="cash", bucket=None, **cols):
        cols = {"name": name, "kind": kind, "currency": "USD", **cols}
        if bucket:
            cols["bucket_id"] = self.value("SELECT id FROM buckets WHERE key=?", bucket)
        with closing(db.connect()) as conn:
            cur = conn.execute(
                f"INSERT INTO items ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                list(cols.values()))
            conn.commit()
            return cur.lastrowid

    def amount(self, item_id):
        return self.value("SELECT amount FROM items WHERE id=?", item_id)

    def portfolio(self):
        from app.model import portfolio
        with closing(db.connect()) as conn:
            return portfolio(conn)

    def holding(self, item_id):
        return next(i for i in self.portfolio()["items"] if i["id"] == item_id)


class AppTest(DbTest):
    """The running app, with `self.client` signed in."""

    def setUp(self):
        super().setUp()
        client = TestClient(main.app, follow_redirects=False)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        self.client = client
        self.assertEqual(self.sign_in(client).status_code, 303)

    def new_client(self):
        return TestClient(main.app, follow_redirects=False)

    def sign_in(self, client, password=PASSWORD):
        return client.post("/login", data={"password": password})

    def post(self, path, **data):
        return self.client.post(path, data=data)

    def assertSaved(self, response):
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertNotIn("err", self.messages(response))
        return self.messages(response).get("msg", "")

    def assertRefused(self, response, text=""):
        self.assertEqual(response.status_code, 303, response.text[:300])
        message = self.messages(response).get("err", "")
        self.assertTrue(message, "expected an error message")
        self.assertIn(text, message)

    @staticmethod
    def messages(response):
        query = parse_qs(urlsplit(response.headers["location"]).query)
        return {k: v[0] for k, v in query.items() if k in ("msg", "err")}
