"""Preferences changed in the app, stored in the `settings` table.

Only what differs from the default is stored. The schedule defaults come from the
environment, so docker-compose.yml keeps working until a value is changed here.
The passphrase is not a setting: see auth.py for why it lives outside the database.
"""

import sqlite3

from . import config
from .version import RELEASES, VERSION, parse

# key -> allowed values as (value, label). The first is the default.
CHOICES = {
    "layout": [("top", "Top bar"), ("side", "Side bar")],
    "theme": [("system", "Match device"), ("light", "Light"), ("dark", "Dark")],
    "start_page": [
        ("dashboard", "Dashboard"), ("items", "Assets & Liabilities"),
        ("holdings", "Holdings"), ("accounts", "Accounts"), ("business", "Business"),
        ("allocation", "Allocation"), ("history", "History"),
    ],
}

# key -> (default from the environment, minimum, maximum, name used in errors)
NUMBERS = {
    "refresh_hours": (config.REFRESH_INTERVAL_HOURS, 1, 720, "Price refresh"),
    "backup_hours": (config.BACKUP_INTERVAL_HOURS, 1, 720, "Backup interval"),
    "backup_days": (config.BACKUP_RETENTION_DAYS, 1, 3650, "Keep backups for"),
}

SEEN = "seen_version"


def stored(conn):
    """The raw rows. A database from before this table existed simply has none."""
    try:
        return {r[0]: r[1] for r in conn.execute("SELECT key, value FROM settings")}
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return {}
        raise


def load(conn):
    """Every setting with its effective value. Unusable stored values are ignored."""
    raw = stored(conn)
    out = {}
    for key, options in CHOICES.items():
        value = raw.get(key)
        out[key] = value if value in dict(options) else options[0][0]
    for key, (default, low, high, _) in NUMBERS.items():
        try:
            value = int(raw[key])
            out[key] = value if low <= value <= high else default
        except (KeyError, TypeError, ValueError):
            out[key] = default
    return out


def check(key, value):
    """The value to store, or ValueError with a message for the person."""
    if key in CHOICES:
        if value not in dict(CHOICES[key]):
            raise ValueError("That isn't one of the options")
        return value
    default, low, high, name = NUMBERS[key]
    try:
        number = int(str(value).strip())
    except ValueError:
        number = None
    # The environment's own value is always accepted, even outside these limits.
    if number is None or (number != default and not low <= number <= high):
        raise ValueError(f"{name} must be a whole number from {low} to {high}")
    return number


def save(conn, values):
    """Validate all of `values`, then store them together."""
    checked = {key: check(key, value) for key, value in values.items()}
    for key, value in checked.items():
        default = CHOICES[key][0][0] if key in CHOICES else NUMBERS[key][0]
        if value == default:
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            _put(conn, key, value)
    conn.commit()


def _put(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)",
                 (key, str(value)))


def mark_seen(conn):
    _put(conn, SEEN, VERSION)
    conn.commit()


def unseen(conn):
    """Releases to announce. Empty once the running version has been dismissed.

    No recorded version means the database predates release notes (a new one is
    marked at startup), so only the current release is news.
    """
    seen = stored(conn).get(SEEN)
    if seen is None:
        return RELEASES[:1]
    return [r for r in RELEASES if parse(r["version"]) > parse(seen)]


def carry_over(conn, before):
    """After a restore, keep what the backup has no say in.

    Which release notes were read belongs to the app, not the data. A backup from
    before settings existed has none at all, and shouldn't reset the current ones.
    """
    keep = before if not stored(conn) else {k: v for k, v in before.items() if k == SEEN}
    for key, value in keep.items():
        _put(conn, key, value)
    conn.commit()
