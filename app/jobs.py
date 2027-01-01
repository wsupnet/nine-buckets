"""Scheduled work that runs inside the app container: price refresh and backups.

Kept in-process deliberately so deployment stays a single `docker compose up` with
no cron container or external scheduler.
"""

import asyncio
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import quote

from . import config, prices, settings
from .db import DB_PATH, connect, now_iso

log = logging.getLogger("networth.jobs")


def refresh_all_prices():
    """Refresh every priced holding and every non-USD FX rate.

    Returns (ok_count, failures) where failures is [(symbol, reason)]. Never raises
    for a single bad symbol — one delisted ticker must not stop the rest updating.

    Work is grouped by ticker, not by holding. The same asset held in two places is
    one price, so fetching it twice buys nothing and costs a request; and crypto
    goes out as a single batched call. Refreshing per row instead used to spend
    roughly two requests per holding, exhaust CoinGecko's keyless allowance partway
    through, and then report every remaining coin as failed — which looked like bad
    tickers rather than what it was.
    """
    conn = connect()
    rows = conn.execute(
        "SELECT id, ticker, asset_class FROM items"
        " WHERE kind='priced' AND ticker IS NOT NULL AND TRIM(ticker) != ''"
    ).fetchall()
    ccys = [
        r["currency"]
        for r in conn.execute("SELECT currency FROM fx_rates WHERE currency != 'USD'")
    ]
    conn.close()

    # ticker -> the item ids that share it, so one price updates all of them.
    groups = {}
    for row in rows:
        key = (row["ticker"].strip().upper(), row["asset_class"] or "")
        groups.setdefault(key, []).append(row["id"])

    quotes, failures = {}, {}

    crypto = [t for (t, cls) in groups if cls == "crypto"]
    if crypto:
        got, errs = prices.fetch_crypto_many(crypto)
        for t, pair in got.items():
            quotes[(t, "crypto")] = pair
        for t, reason in errs.items():
            failures[t] = reason

    for (ticker, cls) in groups:
        if cls == "crypto":
            continue
        try:
            quotes[(ticker, cls)] = prices.fetch_price(ticker, cls)
        except prices.PriceError as exc:
            failures[ticker] = str(exc)

    ok = 0
    updates = []
    stamp = now_iso()
    for key, item_ids in groups.items():
        quote = quotes.get(key)
        if not quote:
            continue
        price, ccy = quote
        for item_id in item_ids:
            updates.append((price, ccy, stamp, item_id))
        ok += len(item_ids)

    if updates:
        conn = connect()
        try:
            conn.executemany(
                "UPDATE items SET last_price=?, price_currency=?, last_price_at=?"
                " WHERE id=?", updates)
            conn.commit()
        finally:
            conn.close()

    for ccy in ccys:
        try:
            prices.refresh_fx(ccy)
        except prices.PriceError as exc:
            failures[ccy] = str(exc)

    return ok, sorted(failures.items())


BACKUP_PREFIX = "networth-"


def backup_dir():
    return config.BACKUP_DIR or os.path.join(os.path.dirname(DB_PATH) or ".", "backups")


# What SQLite can leave beside a database file. Backups taken before VACUUM INTO
# copied the live database's WAL flag, so every later open of one grew -wal/-shm.
SIDECARS = ("-wal", "-shm", "-journal")


def remove_sidecars(path):
    for suffix in SIDECARS:
        try:
            os.remove(path + suffix)
        except FileNotFoundError:
            pass
        except OSError:
            log.warning("could not remove %s%s", os.path.basename(path), suffix)


def open_readonly(path):
    """Open a backup or staged upload without writing anything beside it.

    mode=ro alone still creates -wal/-shm for a WAL-mode file, and they outlive the
    connection — which is how listing the backups on every page load littered the
    folder. immutable=1 tells SQLite nothing else is writing the file,
    so it takes no locks and needs no sidecars. Never use it on the live database.
    """
    return sqlite3.connect(f"file:{quote(path)}?mode=ro&immutable=1", uri=True)


def count_items(path):
    """How many items a backup file holds, or None if it can't be read.

    Size alone doesn't tell you whether a backup is any good: an empty database
    still carries the full schema and pages out to much the same size as a
    populated one. The row count is what distinguishes a real backup from a
    snapshot of nothing.
    """
    try:
        con = open_readonly(path)
        try:
            return con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        return None


def list_backups():
    """Newest first, with size, modified time and item count."""
    d = backup_dir()
    out = []
    if not os.path.isdir(d):
        return out
    for name in os.listdir(d):
        if not (name.startswith(BACKUP_PREFIX) and name.endswith(".db")):
            continue
        path = os.path.join(d, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.append({
            "name": name,
            "bytes": st.st_size,
            "item_count": count_items(path),
            "mtime": st.st_mtime,
            "modified": datetime.fromtimestamp(st.st_mtime, timezone.utc)
            .isoformat(timespec="seconds"),
        })
    # By modification time, not name: a manual backup taken today sorts as
    # "networth-2025-03-14-121458-manual.db", which is lexicographically *below*
    # the day's plain "networth-2025-03-14.db" even though it's newer.
    return sorted(out, key=lambda b: (b["mtime"], b["name"]), reverse=True)


def resolve_backup(name):
    """Map a user-supplied filename to a real backup, refusing anything outside
    the backup directory."""
    if not name or "/" in name or "\\" in name or name != os.path.basename(name):
        return None
    if not (name.startswith(BACKUP_PREFIX) and name.endswith(".db")):
        return None
    d = os.path.realpath(backup_dir())
    path = os.path.realpath(os.path.join(d, name))
    if os.path.dirname(path) != d or not os.path.isfile(path):
        return None
    return path


UPLOAD_NAME = "uploaded-restore"


def check_settings_table(con):
    """Refuse a file whose settings table this app can't read.

    Every page reads it, and unlike other tables it can't be repaired after a
    restore. Not having one is fine: the file is from before settings existed.
    """
    cols = {r[1] for r in con.execute("PRAGMA table_info(settings)")}
    if cols and not {"key", "value"} <= cols:
        raise ValueError("Its settings table isn't one this app can read")


def inspect_db(path):
    """Summarise a candidate .db so you can confirm it's the right file first."""
    con = open_readonly(path)
    con.row_factory = sqlite3.Row
    try:
        if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("File failed its integrity check — it may be corrupt")
        have = {r["name"] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "items" not in have or "buckets" not in have:
            raise ValueError("That doesn't look like a Net Worth database "
                             "(no items/buckets tables)")
        check_settings_table(con)

        def count(table):
            return con.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"] \
                if table in have else 0

        rates = {r["currency"]: r["usd_per_unit"]
                 for r in con.execute("SELECT * FROM fx_rates")} if "fx_rates" in have else {}
        rates["USD"] = 1.0
        # item id -> your share of a linked business sheet's equity, in USD.
        linked = {}
        if "business_sheets" in have and "business_lines" in have:
            for s in con.execute("SELECT * FROM business_sheets WHERE linked = 1"):
                equity = 0.0
                for ln in con.execute(
                        "SELECT * FROM business_lines WHERE sheet_id=?", (s["id"],)):
                    v = (ln["amount"] or 0) * rates.get(ln["currency"], 1.0)
                    equity += -v if ln["side"] == "liability" else v
                linked[s["item_id"]] = equity * (s["ownership_pct"] or 0) / 100.0

        assets = liabilities = 0.0
        for r in con.execute("SELECT * FROM items"):
            keys = r.keys()
            rate = rates.get(r["currency"], 1.0)
            if r["kind"] == "manual" and r["id"] in linked:
                v = linked[r["id"]]
            elif r["kind"] == "priced":
                q, p = r["quantity"], r["last_price"]
                v = (q * p * rates.get(r["price_currency"] or "USD", 1.0)) if q and p else 0.0
            elif r["kind"] == "property" and "loan_balance" in keys:
                v = ((r["amount"] or 0) - (r["loan_balance"] or 0)) * rate
            else:
                v = (r["amount"] or 0) * rate
            if r["kind"] == "liability":
                liabilities += v
            else:
                assets += v
        return {
            "items": count("items"), "accounts": count("accounts"),
            "lots": count("lots"), "snapshots": count("snapshots"),
            "transfers": count("transfers") + count("holding_transfers"),
            "assets": assets, "liabilities": liabilities,
            "net_worth": assets - liabilities,
        }
    finally:
        con.close()


def import_json(path):
    """Rebuild the database from a JSON export.

    Written into a fresh database file first, so a malformed export can't leave the
    live one half-populated.
    """
    import json
    with open(path) as fh:
        payload = json.load(fh)
    tables = payload.get("tables")
    if not isinstance(tables, dict) or "items" not in tables:
        raise ValueError("That JSON isn't a Net Worth export (no 'tables.items')")

    staged = os.path.join(backup_dir(), f"{BACKUP_PREFIX}{UPLOAD_NAME}-staged.db")
    if os.path.exists(staged):
        os.remove(staged)

    from .db import SCHEMA
    con = sqlite3.connect(staged)
    con.row_factory = sqlite3.Row      # PRAGMA rows are read by column name below
    try:
        con.executescript(SCHEMA)
        # Table names come from the uploaded file and go into SQL text below, so
        # only the names this app's own schema defines are accepted.
        known = {r["name"] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name NOT LIKE 'sqlite_%'")}
        for table, rows in tables.items():
            if not rows or table not in known:
                continue          # empty, or a table this version doesn't have
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                raise ValueError(f"'{table}' in that JSON isn't a list of rows")
            valid = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
            for row in rows:
                cols = [c for c in row if c in valid]
                if not cols:
                    continue
                con.execute(
                    f"INSERT OR REPLACE INTO {table} ({','.join(cols)})"
                    f" VALUES ({','.join('?' * len(cols))})",
                    [row[c] for c in cols],
                )
        con.commit()
    except BaseException:
        # Don't leave a half-built file behind: its name would list as a backup.
        con.close()
        if os.path.exists(staged):
            os.remove(staged)
        raise
    finally:
        con.close()
    return staged


def restore_backup(name):
    """Replace the live database with a backup, after saving what's there now.

    Uses SQLite's backup API rather than a file copy, so it is safe while the app
    is serving and doesn't leave stale WAL files behind. The backup itself is only
    read, and opened immutable so restoring it doesn't grow sidecars beside it.
    """
    src_path = resolve_backup(name)
    if not src_path:
        raise ValueError(f"No such backup: {name}")

    conn = connect()
    try:
        previous = settings.stored(conn)
    finally:
        conn.close()

    # No pruning here: past the retention limit, it would delete the very file that
    # is about to be restored.
    safety = backup_database(label="pre-restore", prune=False)

    src = open_readonly(src_path)
    dst = sqlite3.connect(DB_PATH, timeout=15)
    try:
        # Sanity-check the file before letting it overwrite live data.
        if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError(f"{name} failed its integrity check — not restoring")
        check_settings_table(src)
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()

    # A backup carries the schema it was taken with. Restoring one from before an
    # update leaves the live database missing whatever that update added, and the
    # first page to touch it dies with "no such table"/"no such column" — the same
    # migration that runs at startup has to run here too.
    try:
        upgrade_restored()
        conn = connect()
        try:
            settings.carry_over(conn, previous)
        finally:
            conn.close()
        load_schedule()
    except Exception as exc:
        # Don't leave the app on a database it can't use: put the old one back.
        log.exception("restoring %s failed; putting the previous data back", name)
        src = open_readonly(os.path.join(backup_dir(), safety["file"]))
        dst = sqlite3.connect(DB_PATH, timeout=15)
        try:
            with dst:
                src.backup(dst)
        finally:
            src.close()
            dst.close()
        load_schedule()
        raise ValueError(f"{exc}. Your previous data was put back") from exc

    return {"restored": name, "safety_copy": safety["file"]}


def upgrade_restored():
    """Bring the freshly restored database up to the running app's schema."""
    from .db import init_db
    init_db()


def backup_database(label=None, skip_if_empty=False, prune=True):
    """Consistent online copy via VACUUM INTO.

    Copying the file with `cp` while the app is writing can capture a torn database;
    VACUUM INTO takes a proper snapshot even under concurrent writes. Unlike the
    backup API it writes the copy in rollback-journal mode, so the result is one
    self-contained file and opening it later never creates -wal/-shm beside it.

    `skip_if_empty` guards the automatic runs. If the live database has no items —
    which is what you are looking at after the data volume goes missing during an
    update — backing it up anyway writes an empty file that is now the *newest*
    backup, so "restore the latest" restores nothing and the good copy is one row
    further down a list that gives no hint which is which. Refuse instead, and say
    so loudly: nothing has been lost yet at that point, and the older backups are
    still the way back.
    """
    if skip_if_empty:
        try:
            con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
            try:
                items = con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            finally:
                con.close()
        except sqlite3.Error:
            items = None
        if items == 0:
            # Normal on a fresh install; the startup log says which case this is.
            log.info(
                "Skipping the automatic backup: the database has no items yet, and an "
                "empty backup would bury the good ones. If you expected data here, "
                "see the warnings at the top of the log."
            )
            return {"file": None, "bytes": 0, "pruned": 0, "skipped": "empty database"}

    dest_dir = backup_dir()
    os.makedirs(dest_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if label:
        # Labelled copies carry a timestamp so a manual one never clobbers the
        # day's scheduled backup.
        stamp += "-" + datetime.now(timezone.utc).strftime("%H%M%S") + "-" + label
    dest = os.path.join(dest_dir, f"{BACKUP_PREFIX}{stamp}.db")

    # Written under a name the listing ignores, then renamed into place: a
    # half-written file never shows up as a backup, and a second run on the same
    # day replaces the earlier copy whole (VACUUM INTO refuses an existing file).
    tmp = os.path.join(dest_dir, f".{os.path.basename(dest)}.tmp")
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
        src = sqlite3.connect(DB_PATH, timeout=15)
        try:
            src.execute("VACUUM INTO ?", (tmp,))
        finally:
            src.close()
        # VACUUM INTO already writes rollback mode on current SQLite; say so
        # explicitly so an older library can't hand back a WAL-mode copy.
        out = sqlite3.connect(tmp)
        try:
            out.execute("PRAGMA journal_mode = DELETE")
        finally:
            out.close()
        # SQLite doesn't fsync the VACUUM INTO output itself.
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        # Sidecars left by an older copy of the same name must go first: a stale
        # -journal beside the new file would be "rolled back" into it.
        remove_sidecars(dest)
        os.replace(tmp, dest)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise

    pruned = prune_backups(dest_dir) if prune else 0
    size = os.path.getsize(dest)
    return {"file": os.path.basename(dest), "bytes": size, "pruned": pruned}


def prune_backups(dest_dir=None):
    dest_dir = dest_dir or backup_dir()
    if not os.path.isdir(dest_dir):
        return 0
    # Read from the database each time, since app.reset takes backups too. If it
    # can't be read, delete nothing: the default may be shorter than what was chosen.
    try:
        conn = connect()
        try:
            keep_days = settings.load(conn)["backup_days"]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        log.warning("not pruning backups: could not read the retention setting (%s)", exc)
        return 0
    cutoff = time.time() - keep_days * 86400
    removed = 0
    for name in os.listdir(dest_dir):
        if not (name.startswith(BACKUP_PREFIX) and name.endswith(".db")):
            continue
        path = os.path.join(dest_dir, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                remove_sidecars(path)
                removed += 1
        except OSError:
            log.warning("could not prune backup %s", name)
    return removed


async def _run_once(name, fn):
    try:
        result = await asyncio.to_thread(fn)
        if isinstance(result, dict) and result.get("skipped"):
            log.info("%s skipped: %s", name, result["skipped"])
        else:
            log.info("%s ok: %s", name, result)
        return result
    except Exception:
        # A failure here must never kill the loop — the next run should still happen.
        log.exception("%s failed", name)
        return None


# Hours between runs. Held in memory so the loops can notice a change made in
# Settings without reading the database every minute.
_schedule = {}


def load_schedule():
    """Pick up the saved intervals: at startup, after a change, and after a restore."""
    conn = connect()
    try:
        current = settings.load(conn)
    finally:
        conn.close()
    _schedule.update({k: max(1, current[k]) for k in ("refresh_hours", "backup_hours")})
    return current


async def _every(name, fn, key, run_at_start):
    if run_at_start:
        await _run_once(name, fn)
    last = time.monotonic()
    while True:
        left = last + _schedule[key] * 3600 - time.monotonic()
        if left > 0:
            await asyncio.sleep(min(left, 60))
            continue
        await _run_once(name, fn)
        last = time.monotonic()


def start(app):
    """Launch background loops; returns the tasks so shutdown can cancel them."""
    tasks = []
    current = load_schedule()

    if config.REFRESH_ENABLED:
        log.info(
            "price refresh: every %sh (on start: %s)",
            _schedule["refresh_hours"], config.REFRESH_ON_START,
        )
        tasks.append(asyncio.create_task(
            _every("price-refresh", refresh_all_prices,
                   "refresh_hours", config.REFRESH_ON_START),
            name="price-refresh",
        ))
    else:
        log.info("price refresh: disabled")

    if config.BACKUP_ENABLED:
        log.info(
            "backups: every %sh into %s, keeping %s days",
            _schedule["backup_hours"], backup_dir(), current["backup_days"],
        )
        tasks.append(asyncio.create_task(
            _every("backup", lambda: backup_database(skip_if_empty=True),
                   "backup_hours", True),
            name="backup",
        ))
    else:
        log.info("backups: disabled")

    return tasks


async def stop(tasks):
    for t in tasks:
        t.cancel()
    for t in tasks:
        try:
            await t
        except (asyncio.CancelledError, Exception):
            pass
