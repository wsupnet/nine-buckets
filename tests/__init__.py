"""Automated tests. Run from the project root:

    .venv/bin/python -m unittest

The app reads its environment once, at import, so it is set here before any test
module loads it. These are assigned, never defaulted: a DB_PATH left over in your
shell must not point the tests at real data.
"""

import atexit
import os
import shutil
import tempfile

DATA_DIR = tempfile.mkdtemp(prefix="networth-tests-")
atexit.register(shutil.rmtree, DATA_DIR, ignore_errors=True)

PASSWORD = "test-only-ledger-phrase"

os.environ.update({
    "DB_PATH": os.path.join(DATA_DIR, "networth.db"),
    "APP_PASSWORD": PASSWORD,
    "SECRET_KEY": "test-only-secret-key",
    "AUTH_ENABLED": "1",
    "SESSION_HTTPS_ONLY": "0",
    "SEED_DEMO": "0",
    # No background work: each test triggers what it checks.
    "REFRESH_ENABLED": "0",
    "BACKUP_ENABLED": "0",
    "REFRESH_INTERVAL_HOURS": "24",
    "BACKUP_INTERVAL_HOURS": "24",
    "BACKUP_RETENTION_DAYS": "30",
    "BACKUP_DIR": "",
    "NETWORTH_DATA": "",
    "LOG_LEVEL": "CRITICAL",
})
