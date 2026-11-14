"""PostgreSQL backend that waits out short server restarts.

unattended-upgrades restarts Postgres when it upgrades it, and for a few seconds
the server refuses connections. Instead of failing every request and task that
arrives in that window, retry opening the connection with a short backoff.

Only opening a connection is retried, never a query, and only for errors that
mean the server is temporarily unavailable (not e.g. a wrong password).

Django runs ORM calls in sync threads (also under ASGI, via sync_to_async), so
the blocking time.sleep here never runs on the event loop.
"""

import logging
import time

import psycopg
from django.db.backends.postgresql.base import (
    DatabaseWrapper as PostgresDatabaseWrapper,
)

logger = logging.getLogger(__name__)

# ~15s in total, well under gunicorn's 30s timeout.
RETRY_DELAYS = (0.5, 1, 2, 4, 8)

TRANSIENT_ERRORS = (
    "connection refused",
    "the database system is shutting down",
    "the database system is starting up",
    "not yet accepting connections",
    "no such file or directory",  # the unix socket is gone while the server restarts
)


def is_transient(error: psycopg.OperationalError) -> bool:
    message = str(error).lower()
    return any(text in message for text in TRANSIENT_ERRORS)


class DatabaseWrapper(PostgresDatabaseWrapper):
    def get_new_connection(self, conn_params):
        for delay in RETRY_DELAYS:
            try:
                return super().get_new_connection(conn_params)
            except psycopg.OperationalError as error:
                if not is_transient(error):
                    raise
                logger.warning(
                    "Database unavailable, retrying in %ss: %s", delay, error
                )
                time.sleep(delay)
        return super().get_new_connection(conn_params)
