from unittest import mock

import psycopg
from django.conf import settings
from django.db import connection
from django.db.backends.postgresql.base import (
    DatabaseWrapper as PostgresDatabaseWrapper,
)
from django.test import SimpleTestCase

from surfcamsapi.db.postgresql.base import DatabaseWrapper


class TestDatabaseSettings(SimpleTestCase):
    def test_conn_health_checks(self):
        self.assertIs(settings.DATABASES["default"]["CONN_HEALTH_CHECKS"], True)

    def test_postgres_engine_ends_in_postgresql(self):
        # potatoq only uses the database as its broker if ENGINE ends in "postgresql".
        engine = settings.DATABASES["default"]["ENGINE"]
        if "postgresql" in engine:
            self.assertEqual(engine, "surfcamsapi.db.postgresql")


class TestRetryingDatabaseWrapper(SimpleTestCase):
    def setUp(self):
        self.wrapper = DatabaseWrapper(
            {**connection.settings_dict, "ENGINE": "surfcamsapi.db.postgresql"}
        )
        sleep_patcher = mock.patch("surfcamsapi.db.postgresql.base.time.sleep")
        self.sleep = sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def patch_parent(self, side_effect):
        patcher = mock.patch.object(
            PostgresDatabaseWrapper, "get_new_connection", side_effect=side_effect
        )
        parent = patcher.start()
        self.addCleanup(patcher.stop)
        return parent

    def test_retries_while_server_is_unavailable(self):
        refused = psycopg.OperationalError("connection failed: Connection refused")
        conn = object()
        parent = self.patch_parent([refused, refused, conn])

        self.assertIs(self.wrapper.get_new_connection({}), conn)
        self.assertEqual(parent.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [mock.call(0.5), mock.call(1)])

    def test_retries_while_server_is_shutting_down(self):
        shutting_down = psycopg.OperationalError(
            "FATAL:  the database system is shutting down"
        )
        conn = object()
        self.patch_parent([shutting_down, conn])

        self.assertIs(self.wrapper.get_new_connection({}), conn)
        self.assertEqual(self.sleep.call_count, 1)

    def test_does_not_retry_other_errors(self):
        error = psycopg.OperationalError(
            'FATAL:  password authentication failed for user "surfcams"'
        )
        parent = self.patch_parent(error)

        with self.assertRaises(psycopg.OperationalError):
            self.wrapper.get_new_connection({})
        self.assertEqual(parent.call_count, 1)
        self.sleep.assert_not_called()

    def test_gives_up_after_last_retry(self):
        refused = psycopg.OperationalError("connection failed: Connection refused")
        parent = self.patch_parent(refused)

        with self.assertRaises(psycopg.OperationalError):
            self.wrapper.get_new_connection({})
        self.assertEqual(parent.call_count, 6)
        self.assertEqual(
            self.sleep.call_args_list, [mock.call(d) for d in (0.5, 1, 2, 4, 8)]
        )
