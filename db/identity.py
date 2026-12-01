"""The identity check's stored answers.

Date of birth and PIN have few possible values (a PIN code ~19k, a birth date ~40k), so a plain SHA-256 of
them is reversed by trying every value. They are stored as HMAC-SHA256 with a secret pepper kept outside
the database (a secrets manager in production), so a copy of the database alone doesn't reveal them.
NIST SP 800-63B-4 no longer counts knowledge-based answers as an authenticator: this check only unlocks
talking about the account on a call we placed to the registered number, never changes to the account.
"""

import hashlib
import hmac
import os
import re

from loguru import logger

DEV_PEPPER = "dev-only-pepper"
FAILURE_WINDOW_HOURS = 24  # failures add up over a day (compliance.rules.MAX_FAILURES)


def pepper():
    value = os.environ.get("IDENTITY_PEPPER")
    if not value:
        if os.environ.get("APP_ENV") == "production":
            raise RuntimeError("IDENTITY_PEPPER must be set in production")
        logger.warning("IDENTITY_PEPPER not set; using the development pepper")
        return DEV_PEPPER
    return value


def secret_hash(value):
    """HMAC of the answer's digits: '5 May 1992' and '1992-05-05' must be normalised by the caller first."""
    return hmac.new(pepper().encode(), re.sub(r"\D", "", str(value)).encode(), hashlib.sha256).hexdigest()


def matches(value, stored):
    return hmac.compare_digest(secret_hash(value), stored)


def recent_failures(conn, borrower_id):
    """Failed identity checks for this borrower in the last day, across all calls."""
    return conn.execute("SELECT coalesce(sum(verify_failures), 0) FROM attempt WHERE borrower_id = %s "
                        "AND started_at > now() - make_interval(hours => %s)",
                        (borrower_id, FAILURE_WINDOW_HOURS)).fetchone()[0]
