"""Single-password access gate.

Not a user system — one shared passphrase, a signed session cookie, and a throttle
on repeated failures. The network boundary (VPN/Tailscale) is still the primary
control; this is defence in depth.
"""

import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import threading
import time

from starlette.middleware.base import BaseHTTPMiddleware
from urllib.parse import quote

from starlette.responses import JSONResponse, RedirectResponse

from . import config
from .db import DB_PATH

log = logging.getLogger("networth.auth")

# Reachable without a session.
PUBLIC_PATHS = {"/login", "/healthz"}
PUBLIC_PREFIXES = ("/static/",)

# Eight free attempts, then one every COOLDOWN_SECONDS. A cooldown rather than a
# long lockout because every client may share one address (Docker's gateway, a
# userspace VPN): a lockout would shut the owner out along with whoever is
# guessing, while this caps a guesser at a similar rate and delays the owner by
# two minutes at most. The count resets after WINDOW_SECONDS with no failures.
MAX_ATTEMPTS = 8
COOLDOWN_SECONDS = 120
WINDOW_SECONDS = 900

_failures = {}  # ip -> (count, time of last attempt that hasn't succeeded)
_failures_lock = threading.Lock()


def safe_next(target):
    """A redirect target that stays inside this app, or "/".

    Anything else is an open redirect: a link to this app's own login page that
    lands the person on someone else's site. Backslashes and control characters
    are refused because browsers read "/\\host" the same as "//host".
    """
    target = (target or "").strip()
    if (not target.startswith("/") or target.startswith("//") or "\\" in target
            or any(ord(ch) < 32 for ch in target)):
        return "/"
    return target


# Sent on every response. The CSP still allows inline script and style, which the
# templates use, but stops a page loading or sending anything to another host,
# being framed, or posting a form elsewhere.
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
    ),
}


def _client_ip(request):
    # The real connection address only. Nothing proxies this app, so a
    # X-Forwarded-For header is client-supplied and would let anyone dodge the
    # throttle by inventing a new address per attempt.
    return request.client.host if request.client else "unknown"


def begin_attempt(ip):
    """Claim one attempt: 0 when it may go ahead, else seconds until the next one.

    Counted before the passphrase is checked, because the check is slow: guesses
    sent together would otherwise all get through before the first one failed.
    clear_failures() takes it back when the passphrase turns out to be right.

    A throttled attempt is refused without checking the password and doesn't
    count, so it can't extend the wait for anyone sharing the address.
    """
    with _failures_lock:
        now = time.time()
        count, last = _failures.get(ip, (0, 0.0))
        since = now - last
        if since > WINDOW_SECONDS:
            count = 0
        if count >= MAX_ATTEMPTS and since < COOLDOWN_SECONDS:
            return max(1, math.ceil(COOLDOWN_SECONDS - since))
        _failures[ip] = (count + 1, now)
        return 0


def log_failure(ip):
    log.warning("failed login from %s (%s in window)", ip, _failures.get(ip, (0, 0))[0])


def clear_failures(ip):
    with _failures_lock:
        _failures.pop(ip, None)


# A passphrase chosen in Settings. Kept as a salted hash in the data folder rather
# than in the database, so restoring a backup never changes how you sign in and no
# backup or JSON export carries it. It wins over APP_PASSWORD; deleting the file and
# restarting goes back to that, which is the way in if it is forgotten.
HASH_FILE = ".passphrase_hash"
HASH_ROUNDS = 600_000

_chosen = None  # {"id", "salt", "rounds", "hash"}, or None when not set in Settings

# The id of the last passphrase chosen in Settings. It outlives HASH_FILE, so that
# deleting that one to recover doesn't revive sessions the change had signed out.
LAST_CHANGE_FILE = ".passphrase_changed"

_last_change = None


def _hash(password, salt, rounds):
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt), rounds).hex()


def _write_private(name, text):
    """Written aside and renamed, so a failure part-way leaves the old file intact."""
    path = _data_file(name)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_last_change():
    global _last_change
    try:
        with open(_data_file(LAST_CHANGE_FILE)) as fh:
            _last_change = fh.read().strip() or None
    except FileNotFoundError:
        _last_change = None
    except (OSError, ValueError) as exc:
        # Ignoring it could let signed-out devices back in.
        raise RuntimeError(
            f"Cannot read {_host_hint(LAST_CHANGE_FILE)}: {exc}\n"
            "  Make the file readable, then start again."
        ) from exc


def load_chosen():
    global _chosen
    path = _data_file(HASH_FILE)
    try:
        with open(path) as fh:
            record = json.load(fh)
        _hash("", record["salt"], record["rounds"])
        if not (record["id"] and isinstance(record["hash"], str)):
            raise ValueError("incomplete")
    except FileNotFoundError:
        _chosen = None
        return
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        # Falling back quietly would bring back a passphrase that was replaced.
        raise RuntimeError(
            f"Cannot read the passphrase set in Settings, {_host_hint(HASH_FILE)}: {exc}\n"
            "  Make the file readable, or delete it to go back to APP_PASSWORD (or the\n"
            "  generated passphrase), then start again."
        ) from exc
    _chosen = record


def set_password(password):
    """Replace the passphrase. Every existing session stops being valid."""
    global _chosen, _last_change
    salt = secrets.token_hex(16)
    record = {"id": secrets.token_hex(8), "salt": salt, "rounds": HASH_ROUNDS,
              "hash": _hash(password, salt, HASH_ROUNDS)}
    # The id first: if the second write fails, the old passphrase still works.
    _write_private(LAST_CHANGE_FILE, record["id"])
    _write_private(HASH_FILE, json.dumps(record))
    _chosen, _last_change = record, record["id"]


def password_problem(new, confirm):
    """Why `new` can't be the passphrase, or None."""
    if new != confirm:
        return "The two new passphrases don't match"
    if len(new) < config.MIN_PASSWORD:
        return f"Use at least {config.MIN_PASSWORD} characters"
    if new != new.strip():
        return "The passphrase can't start or end with a space"
    if config.is_placeholder(new):
        return "That passphrase is too easy to guess"
    return None


def _session_mark():
    """Ties a session to the passphrase in use, so changing it signs other devices out.

    Back on APP_PASSWORD after a change, it differs from the one before the change.
    """
    if _chosen:
        return _chosen["id"]
    return f"after:{_last_change}" if _last_change else None


def sign_in(request):
    request.session["auth"] = True
    request.session["pw"] = _session_mark()


def signed_in(request):
    return bool(request.session.get("auth")
                and request.session.get("pw") == _session_mark())


def check_password(candidate: str) -> bool:
    if _chosen:
        return hmac.compare_digest(
            _hash(candidate or "", _chosen["salt"], _chosen["rounds"]), _chosen["hash"])
    if not config.APP_PASSWORD:
        return False
    # Constant-time compare so response timing doesn't leak the password.
    # As bytes: on text, compare_digest raises for anything outside ASCII.
    return hmac.compare_digest((candidate or "").encode(), config.APP_PASSWORD.encode())


# No 0/O, 1/l/I: it gets read off a log and typed on a phone.
PASSPHRASE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def _data_file(name):
    return os.path.join(os.path.dirname(DB_PATH) or ".", name)


def _host_hint(name):
    """Where the file is on the host, when compose tells us the folder."""
    host_dir = os.environ.get("NETWORTH_DATA", "").strip()
    return f"{host_dir.rstrip('/')}/{name}" if host_dir else _data_file(name)


def ensure_password():
    """Use APP_PASSWORD if set; otherwise the generated one, creating it once.

    Generated rather than refused so a first `docker compose up` works with no
    .env at all, without ever serving the app unprotected. It is written to the
    data folder (owner-only) and printed in the log only when it is created.
    """
    if not config.AUTH_ENABLED:
        return
    load_last_change()
    load_chosen()
    if _chosen:
        log.info("Using the passphrase set in Settings. Forgotten it? Delete %s and restart.",
                 _host_hint(HASH_FILE))
        return
    path = _data_file(".app_password")
    if config.APP_PASSWORD:
        if os.path.exists(path):
            log.info("Using APP_PASSWORD from the environment; %s is ignored.",
                     _host_hint(".app_password"))
        return

    try:
        with open(path) as fh:
            stored = fh.read().strip()
    except FileNotFoundError:
        stored = ""
    if stored:
        config.APP_PASSWORD = stored
        log.info(
            "APP_PASSWORD is not set, so the generated passphrase in %s is in use.\n"
            "  To see it, open that file, or run:  docker compose exec networth cat %s\n"
            "  To choose your own, set APP_PASSWORD in .env and restart.",
            _host_hint(".app_password"), path,
        )
        return

    phrase = "-".join(
        "".join(secrets.choice(PASSPHRASE_ALPHABET) for _ in range(4)) for _ in range(4)
    )
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(phrase + "\n")
    except OSError as exc:
        # A passphrase that changed on every restart would lock everyone out, so
        # refuse to start instead. check_writable() normally catches this first.
        raise RuntimeError(
            f"Could not save the generated passphrase to {path}: {exc}\n"
            "  Make the data folder writable, or set APP_PASSWORD in .env."
        ) from exc
    config.APP_PASSWORD = phrase
    log.warning(
        "=" * 72 + "\n"
        "  No APP_PASSWORD was set, so one was generated. Sign in with:\n\n"
        "      %s\n\n"
        "  It is saved in %s and stays the same across restarts.\n"
        "  This is the only time it is printed. To choose your own instead, set\n"
        "  APP_PASSWORD in .env and restart.\n" + "=" * 72,
        phrase, _host_hint(".app_password"),
    )


def session_secret() -> str:
    """Stable across restarts, so a redeploy doesn't sign everyone out."""
    if config.SECRET_KEY:
        return config.SECRET_KEY
    path = os.path.join(os.path.dirname(DB_PATH) or ".", ".session_secret")
    try:
        if os.path.exists(path):
            existing = open(path).read().strip()
            if existing:
                return existing
    except OSError:
        pass
    key = secrets.token_urlsafe(48)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        # Created owner-only, rather than created readable and tightened after.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(key)
        os.chmod(path, 0o600)
    except OSError as exc:
        # Name the path and the reason — this is almost always the data volume being
        # owned by a different uid than the one `user:` runs as.
        log.warning(
            "could not persist session secret to %s (%s); running as uid %s:%s. "
            "Sessions will reset on every restart until the folder is writable.",
            path, exc, os.getuid(), os.getgid(),
        )
    return key


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await self._gate(request, call_next)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if request.url.path not in PUBLIC_PATHS \
                and not request.url.path.startswith(PUBLIC_PREFIXES):
            # Pages of balances shouldn't sit in a shared browser's or proxy's cache.
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    async def _gate(self, request, call_next):
        if not config.AUTH_ENABLED:
            return await call_next(request)

        path = request.url.path
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
            return await call_next(request)

        if signed_in(request):
            return await call_next(request)

        # Inline edits are fetch() calls; a redirect would be swallowed silently
        # and look like the save just did nothing.
        accepts = request.headers.get("accept", "")
        if request.method != "GET" or "application/json" in accepts:
            return JSONResponse(
                {"ok": False, "error": "Session expired — reload the page and sign in again."},
                status_code=401,
            )

        nxt = request.url.path
        if request.url.query:
            nxt += "?" + request.url.query
        return RedirectResponse(f"/login?next={quote(nxt, safe='/')}", status_code=303)
