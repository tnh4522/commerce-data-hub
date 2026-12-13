"""Live reset-refusal check for the disposable commerce_reset_probe database in CI."""

import unittest

import psycopg
from psycopg.conninfo import make_conninfo

from tests.test_integration_db import _get_test_db_url, _reset_test_db


class ResetGuardTests(unittest.TestCase):
    def test_wrong_database_refused_and_marker_preserved(self) -> None:
        probe_url = make_conninfo(_get_test_db_url(), dbname="commerce_reset_probe")
        with psycopg.connect(probe_url, autocommit=True) as conn:
            marker_query = "SELECT value FROM mart.reset_marker"
            actual_database = conn.execute("SELECT pg_catalog.current_database()").fetchone()
            self.assertEqual(actual_database, ("commerce_reset_probe",))
            self.assertEqual(conn.execute(marker_query).fetchall(), [("preserved",)])
            with self.assertRaisesRegex(RuntimeError, "Refusing to reset database 'commerce_reset_probe'"):
                _reset_test_db(probe_url)
            self.assertEqual(conn.execute(marker_query).fetchall(), [("preserved",)])
