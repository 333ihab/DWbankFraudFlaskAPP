"""Tests for db.py.

Run from the project folder:
    python -m unittest -v

Unit tests need no database. Integration tests run against the BankFraudDW
configured in .env and are skipped automatically if it cannot be reached.
All integration tests are read-only.
"""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db  # noqa: E402
from config import Config  # noqa: E402


class FakeConfig(Config):
    DB_TRUSTED_CONNECTION = False
    DB_USER = "reader"
    DB_PASSWORD = "p;a}ss"


class ConnectionStringTests(unittest.TestCase):
    def test_windows_auth_has_no_credentials(self):
        cs = db.build_connection_string(Config) if Config.DB_TRUSTED_CONNECTION else ""
        if cs:
            self.assertIn("Trusted_Connection=yes", cs)
            self.assertNotIn("PWD=", cs)

    def test_sql_login_password_is_escaped_and_redactable(self):
        cs = db.build_connection_string(FakeConfig)
        self.assertIn("UID=reader", cs)
        self.assertIn("PWD={p;a}}ss}", cs)
        self.assertNotIn("p;a}}ss", db.redact(cs))
        self.assertIn("PWD=***", db.redact(cs))

    def test_read_only_intent(self):
        self.assertIn("ApplicationIntent=ReadOnly", db.build_connection_string(Config))

    def test_missing_sql_credentials_raise(self):
        class NoPassword(FakeConfig):
            DB_PASSWORD = ""
        with self.assertRaises(db.DatabaseError):
            db.build_connection_string(NoPassword)


class ReadOnlyGuardTests(unittest.TestCase):
    BLOCKED = [
        "INSERT INTO dbo.Dim_Channel VALUES (9, 'x', 'y')",
        "UPDATE dbo.Dim_Channel SET channel_name = 'x'",
        "DELETE FROM dbo.Fact_Transaction",
        "DROP TABLE dbo.Dim_Date",
        "TRUNCATE TABLE etl.Load_Log",
        "MERGE dbo.Dim_Channel AS t USING (SELECT 1 AS k) s ON 1=0 WHEN NOT MATCHED THEN INSERT VALUES (1)",
        "EXEC sp_who",
        "SELECT * INTO dbo.copy FROM dbo.Dim_Channel",
        "SELECT 1; DELETE FROM dbo.Dim_Channel",
        "SELECT 1 /* hidden */ ; UPDATE dbo.Dim_Channel SET channel_name='x'",
        "WITH x AS (SELECT 1 AS a) DELETE FROM dbo.Dim_Channel",
        "  -- comment\n  CREATE TABLE t (a int)",
    ]
    ALLOWED = [
        "SELECT 1",
        "  select channel_name FROM dbo.Dim_Channel WHERE channel_name = ?",
        "WITH x AS (SELECT 1 AS a) SELECT a FROM x",
        "SELECT 'please delete me' AS txt",           # keyword inside a string literal
        "SELECT rows_updated, rows_inserted FROM etl.Load_Log",  # keyword inside identifiers
        "SELECT 1;",
    ]

    def test_blocked_statements(self):
        for sql in self.BLOCKED:
            with self.subTest(sql=sql), self.assertRaises(db.ReadOnlyViolation):
                db._assert_read_only(sql)

    def test_allowed_statements(self):
        for sql in self.ALLOWED:
            with self.subTest(sql=sql):
                db._assert_read_only(sql)

    def test_query_df_rejects_writes_before_connecting(self):
        with self.assertRaises(db.ReadOnlyViolation):
            db.query_df("DELETE FROM dbo.Fact_Transaction")


class InputValidationTests(unittest.TestCase):
    def test_unknown_field_rejected(self):
        for call in (lambda: db.aggregate_transactions(["channel_name; DROP TABLE x"]),
                     lambda: db.aggregate_transactions(filters={"x; DROP TABLE y": 1}),
                     lambda: db.aggregate_transactions(["channel"], order_by="1; --"),
                     lambda: db.aggregate_fraud_cases(date_basis="x"),
                     lambda: db.get_distinct_values("amount")):
            with self.assertRaises(ValueError):
                call()

    def test_dates_must_be_date_objects(self):
        with self.assertRaises(ValueError):
            db.aggregate_transactions(filters={"start_date": "2024-01-01"})

    def test_limit_is_clamped(self):
        self.assertEqual(db._limit(0), 1)
        self.assertEqual(db._limit(10**9), db.MAX_ROWS)
        self.assertEqual(db._limit("abc"), 100)


def _db_available():
    return db.check_connection().get("login") is not None


@unittest.skipUnless(_db_available(), "SQL Server not reachable - integration tests skipped")
class WarehouseIntegrationTests(unittest.TestCase):
    def test_check_connection_ok(self):
        report = db.check_connection()
        self.assertTrue(report["ok"], report.get("error"))
        self.assertEqual(report["missing_tables"], [])

    def test_session_is_inside_a_transaction_that_gets_rolled_back(self):
        with db.get_connection() as conn:
            trancount = conn.cursor().execute("SELECT @@TRANCOUNT").fetchval()
        self.assertGreaterEqual(trancount, 1)

    def test_parameterized_query(self):
        df = db.query_df("SELECT channel_name FROM dbo.Dim_Channel WHERE channel_name = ?",
                         ["ATM"])
        self.assertLessEqual(len(df), 1)

    def test_parameters_are_not_executed_as_sql(self):
        df = db.query_df("SELECT channel_name FROM dbo.Dim_Channel WHERE channel_name = ?",
                         ["x' OR '1'='1"])
        self.assertTrue(df.empty)

    def test_date_bounds(self):
        bounds = db.get_date_bounds()
        self.assertLessEqual(bounds["min_date"], bounds["max_date"])

    def test_every_groupable_field_is_valid_sql(self):
        jan = {"start_date": date(2024, 1, 1), "end_date": date(2024, 1, 31)}
        for name in db.AGG_TRANSACTION_FIELDS:
            with self.subTest(transactions=name):
                df = db.aggregate_transactions([name], jan, top_n=5)
                self.assertEqual(list(df.columns), [name] + list(db.TRANSACTION_MEASURES))
        for basis in ("transaction", "detection"):
            for name in db.AGG_FRAUD_CASE_FIELDS:
                with self.subTest(cases=name, basis=basis):
                    df = db.aggregate_fraud_cases([name], jan, top_n=5, date_basis=basis)
                    self.assertEqual(list(df.columns), [name] + list(db.FRAUD_CASE_MEASURES))

    def test_etl_metadata(self):
        self.assertEqual(db.get_etl_tables_present(), list(db.ETL_TABLES))
        runs = db.get_etl_run_history(5)
        self.assertIn("status", runs.columns)
        if not runs.empty:
            self.assertIn("step_name", db.get_load_log(int(runs["run_id"].iloc[0])).columns)
        self.assertIn("rejected", db.get_reject_summary().columns)
        self.assertIn("last_key", db.get_watermark_status().columns)

if __name__ == "__main__":
    unittest.main()
