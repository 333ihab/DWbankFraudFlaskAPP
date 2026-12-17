"""Tests for analysis.py.

Run from the project folder:
    python -m unittest -v tests.test_analysis

Unit tests exercise the pandas logic with in-memory frames (no database).
Integration tests compare every analysis result with an INDEPENDENT,
hand-written SQL query against BankFraudDW (not built by db._aggregate), so
the query builder and the pandas derivations are both checked. They are
read-only and are skipped when SQL Server is unreachable.
"""
import math
import os
import sys
import unittest
from datetime import date

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import analysis  # noqa: E402
import db  # noqa: E402
from analysis import AnalysisInputError  # noqa: E402


# ==========================================================================
# Unit tests (no database)
# ==========================================================================
class CleanFiltersTests(unittest.TestCase):
    def test_parses_strings_and_drops_empty_values(self):
        f = analysis.clean_filters({"start_date": "2024-01-01", "end_date": "",
                                    "year": "2024, 2025", "channel": ["ATM", " ", None],
                                    "branch": ""})
        self.assertEqual(f, {"start_date": date(2024, 1, 1), "year": [2024, 2025],
                             "channel": ["ATM"]})

    def test_invalid_inputs_raise(self):
        bad = [
            {"start_date": "01/02/2024"},
            {"start_date": "2024-02-01", "end_date": "2024-01-01"},
            {"year": "twenty"},
            {"year": 1500},
            {"not_a_field": "x"},
            {"fraud_type": "Phishing"},            # case-only field not allowed here
        ]
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises(AnalysisInputError):
                analysis.clean_filters(raw)

    def test_case_fields_allowed_when_requested(self):
        f = analysis.clean_filters({"fraud_type": "Phishing"}, allow_case_fields=True)
        self.assertEqual(f, {"fraud_type": ["Phishing"]})


class DerivedMetricTests(unittest.TestCase):
    def test_fraud_rate_handles_zero_missing_and_invalid(self):
        df = pd.DataFrame({
            "transactions": [100, 0, None, "abc", 50],
            "fraud_transactions": [2, 0, 5, 1, -3],
            "amount": [1000.0, 0, None, 10, 500],
            "fraud_amount": [20.0, 0, 1, None, 5],
        })
        out = analysis.add_transaction_metrics(df)
        self.assertAlmostEqual(out.loc[0, "fraud_rate"], 0.02)
        self.assertTrue(math.isnan(out.loc[1, "fraud_rate"]))   # 0 / 0 -> NaN, not error
        self.assertTrue(math.isnan(out.loc[2, "fraud_rate"]))   # missing denominator
        self.assertTrue(math.isnan(out.loc[3, "fraud_rate"]))   # invalid denominator
        self.assertEqual(out.loc[4, "fraud_transactions"], 0)   # negative count -> 0
        self.assertEqual(out["transactions"].dtype, "int64")

    def test_avg_days_to_detection(self):
        df = pd.DataFrame({"cases": [4, 0], "case_amount": [400.0, 0],
                           "detection_days_total": [40, 0], "detection_cases": [4, 0]})
        out = analysis.add_case_metrics(df)
        self.assertEqual(out.loc[0, "avg_days_to_detection"], 10)
        self.assertTrue(math.isnan(out.loc[1, "avg_days_to_detection"]))

    def test_rollup_recomputes_rates_from_sums(self):
        # Month A: 1/10 = 10 %, month B: 1/990 ~ 0.1 %. True year rate = 2/1000 = 0.2 %.
        # Averaging the monthly rates would wrongly give ~5.05 %.
        months = analysis.add_transaction_metrics(pd.DataFrame({
            "year": [2024, 2024], "year_month": ["2024-01", "2024-02"],
            "transactions": [10, 990], "fraud_transactions": [1, 1],
            "amount": [100.0, 9900.0], "fraud_amount": [10.0, 10.0]}))
        year = analysis.rollup(months, "year")
        self.assertEqual(len(year), 1)
        self.assertAlmostEqual(year.loc[0, "fraud_rate"], 0.002)
        self.assertNotAlmostEqual(year.loc[0, "fraud_rate"], months["fraud_rate"].mean())

    def test_rollup_of_empty_frame(self):
        out = analysis.rollup(pd.DataFrame(columns=["channel"] + analysis.TRANSACTION_SUMS),
                              "channel")
        self.assertTrue(out.empty)
        self.assertIn("fraud_rate", out.columns)

    def test_unknown_grouping_rejected_before_querying(self):
        with self.assertRaises(AnalysisInputError):
            analysis.transaction_breakdown("fraud_type")      # case-only field
        with self.assertRaises(AnalysisInputError):
            analysis.transaction_breakdown("amount; DROP TABLE x")


# ==========================================================================
# Integration tests against SQL Server
# ==========================================================================
def _db_available():
    return db.check_connection().get("login") is not None


def sql_one(sql, params=None):
    return db.query_one(sql, params)


def sql_df(sql, params=None):
    return db.query_df(sql, params)


def portal_kpis(filters=None):
    """Headline KPIs computed the way the pages compute them (live code path)."""
    kpis = analysis.summarize_transactions(analysis.transaction_breakdown("year", filters))
    kpis.update(analysis.summarize_cases(analysis.fraud_case_breakdown("year", filters)))
    return kpis


@unittest.skipUnless(_db_available(), "SQL Server not reachable - integration tests skipped")
class KpiValidationTests(unittest.TestCase):
    """Headline KPIs (summarize_* over breakdowns, as the pages do) vs independent SQL."""

    TXN_SQL = """
        SELECT SUM(CAST(f.transaction_count AS bigint))            AS total_transactions,
               SUM(CAST(f.fraudulent_transaction_count AS bigint)) AS fraud_transactions,
               SUM(f.amount)                                       AS total_amount,
               SUM(CASE WHEN f.is_fraud = 1 THEN f.amount ELSE 0 END) AS fraud_amount
        FROM dbo.Fact_Transaction f
        JOIN dbo.Dim_Date d     ON d.date_key = f.date_key
        JOIN dbo.Dim_Channel ch ON ch.channel_key = f.channel_key
        WHERE {where}"""
    CASE_SQL = """
        SELECT COUNT(*) AS fraud_cases,
               AVG(CAST(f.days_to_detection AS float)) AS avg_days
        FROM dbo.Fact_Fraud_Case f
        JOIN dbo.Dim_Date d     ON d.date_key = f.transaction_date_key
        JOIN dbo.Dim_Channel ch ON ch.channel_key = f.channel_key
        WHERE {where}"""

    def assertKpisMatch(self, kpis, where, params):
        t = sql_one(self.TXN_SQL.format(where=where), params)
        c = sql_one(self.CASE_SQL.format(where=where), params)
        self.assertEqual(kpis["total_transactions"], t["total_transactions"])
        self.assertEqual(kpis["fraud_transactions"], t["fraud_transactions"])
        self.assertAlmostEqual(kpis["total_amount"], t["total_amount"], places=2)
        self.assertAlmostEqual(kpis["fraud_amount"], t["fraud_amount"], places=2)
        self.assertAlmostEqual(kpis["fraud_rate"],
                               t["fraud_transactions"] / t["total_transactions"], places=12)
        self.assertEqual(kpis["fraud_cases"], c["fraud_cases"])
        self.assertAlmostEqual(kpis["avg_days_to_detection"], c["avg_days"], places=9)

    def test_all_data(self):
        self.assertKpisMatch(portal_kpis(), "1 = 1", [])

    def test_year_and_channel_filter(self):
        k = portal_kpis({"year": "2024", "channel": "ATM"})
        self.assertKpisMatch(k, "d.year = ? AND ch.channel_name = ?", [2024, "ATM"])

    def test_date_range_filter(self):
        k = portal_kpis({"start_date": "2025-03-01", "end_date": "2025-03-31"})
        self.assertKpisMatch(k, "d.full_date BETWEEN ? AND ?",
                             [date(2025, 3, 1), date(2025, 3, 31)])

    def test_fraud_cases_are_not_fraud_transactions(self):
        k = portal_kpis()
        not_fraud = sql_one("""
            SELECT COUNT(*) AS n FROM dbo.Fact_Fraud_Case f
            JOIN dbo.Fact_Transaction t ON t.transaction_id = f.transaction_id
            WHERE t.is_fraud = 0""")["n"]
        self.assertGreater(not_fraud, 0)
        self.assertNotEqual(k["fraud_cases"], k["fraud_transactions"])

    def test_empty_result_is_safe(self):
        k = portal_kpis({"year": 1990})
        self.assertEqual(k["total_transactions"], 0)
        self.assertEqual(k["fraud_cases"], 0)
        self.assertEqual(k["total_amount"], 0.0)
        self.assertIsNone(k["fraud_rate"])
        self.assertIsNone(k["avg_days_to_detection"])


@unittest.skipUnless(_db_available(), "SQL Server not reachable - integration tests skipped")
class BreakdownValidationTests(unittest.TestCase):
    """Grouped results vs independent GROUP BY queries."""

    # field -> (dimension join, label expression)
    GROUPINGS = {
        "year": ("", "d.year"),
        "channel": ("JOIN dbo.Dim_Channel x ON x.channel_key = f.channel_key", "x.channel_name"),
        "transaction_type": ("JOIN dbo.Dim_Transaction_Type x "
                             "ON x.transaction_type_key = f.transaction_type_key",
                             "x.transaction_type"),
        "branch": ("JOIN dbo.Dim_Branch x ON x.branch_key = f.branch_key", "x.branch_name"),
        "location": ("JOIN dbo.Dim_Location x ON x.location_key = f.location_key",
                     "x.city + ', ' + x.country"),
    }

    def expected_transactions(self, field, where="1 = 1", params=()):
        join, label = self.GROUPINGS[field]
        return sql_df(f"""
            SELECT {label} AS label,
                   COUNT(*) AS transactions,
                   SUM(CASE WHEN f.is_fraud = 1 THEN 1 ELSE 0 END) AS fraud_transactions,
                   SUM(f.amount) AS amount
            FROM dbo.Fact_Transaction f
            JOIN dbo.Dim_Date d ON d.date_key = f.date_key
            {join}
            WHERE {where}
            GROUP BY {label}""", list(params)).set_index("label").sort_index()

    def compare(self, field, actual, expected):
        actual = actual.set_index(field).sort_index()
        self.assertEqual([str(i) for i in actual.index], [str(i) for i in expected.index])
        self.assertEqual(actual["transactions"].tolist(), expected["transactions"].tolist())
        self.assertEqual(actual["fraud_transactions"].tolist(),
                         expected["fraud_transactions"].tolist())
        for a, e in zip(actual["amount"], expected["amount"]):
            self.assertAlmostEqual(a, e, places=2)
        for rate, (_, row) in zip(actual["fraud_rate"], expected.iterrows()):
            self.assertAlmostEqual(rate, row["fraud_transactions"] / row["transactions"],
                                   places=12)

    def test_each_grouping_matches_sql(self):
        for field in self.GROUPINGS:
            with self.subTest(group_by=field):
                self.compare(field, analysis.transaction_breakdown(field),
                             self.expected_transactions(field))

    def test_grouping_with_filter(self):
        actual = analysis.transaction_breakdown(
            "channel", {"year": 2025, "transaction_type": ["Withdrawal", "Transfer"]})
        expected = self.expected_transactions(
            "channel",
            "d.year = ? AND f.transaction_type_key IN (SELECT transaction_type_key "
            "FROM dbo.Dim_Transaction_Type WHERE transaction_type IN (?, ?))",
            [2025, "Withdrawal", "Transfer"])
        self.compare("channel", actual, expected)

    def test_daily_grouping(self):
        actual = analysis.transaction_breakdown(
            "date", {"start_date": "2024-02-01", "end_date": "2024-02-29"})
        expected = sql_df("""
            SELECT d.full_date AS label, COUNT(*) AS transactions,
                   SUM(CASE WHEN f.is_fraud = 1 THEN 1 ELSE 0 END) AS fraud_transactions,
                   SUM(f.amount) AS amount
            FROM dbo.Fact_Transaction f JOIN dbo.Dim_Date d ON d.date_key = f.date_key
            WHERE d.full_date BETWEEN ? AND ?
            GROUP BY d.full_date""",
            [date(2024, 2, 1), date(2024, 2, 29)]).set_index("label").sort_index()
        self.assertEqual(len(actual), 29)
        self.compare("date", actual, expected)

    def test_top_merchants(self):
        actual = analysis.transaction_breakdown("merchant", top_n=10, order_by="fraud_transactions")
        expected = sql_df("""
            SELECT TOP 10 m.merchant_name AS merchant,
                   SUM(CASE WHEN f.is_fraud = 1 THEN 1 ELSE 0 END) AS fraud_transactions
            FROM dbo.Fact_Transaction f JOIN dbo.Dim_Merchant m ON m.merchant_key = f.merchant_key
            GROUP BY m.merchant_name
            ORDER BY fraud_transactions DESC, m.merchant_name""")
        self.assertEqual(len(actual), 10)
        self.assertEqual(actual["merchant"].tolist(), expected["merchant"].tolist())
        self.assertEqual(actual["fraud_transactions"].tolist(),
                         expected["fraud_transactions"].tolist())

    def test_breakdown_totals_equal_kpis(self):
        k = portal_kpis({"year": 2024})
        by_channel = analysis.transaction_breakdown("channel", {"year": 2024})
        self.assertEqual(by_channel["transactions"].sum(), k["total_transactions"])
        self.assertEqual(by_channel["fraud_transactions"].sum(), k["fraud_transactions"])
        self.assertAlmostEqual(by_channel["fraud_amount"].sum(), k["fraud_amount"], places=2)

    def test_pandas_rollup_month_to_year_matches_sql_year(self):
        monthly = analysis.transaction_breakdown(["year", "year_month"])
        yearly = analysis.rollup(monthly, "year").set_index("year").sort_index()
        expected = self.expected_transactions("year")
        self.assertEqual(yearly["transactions"].tolist(), expected["transactions"].tolist())
        for rate, (_, row) in zip(yearly["fraud_rate"], expected.iterrows()):
            self.assertAlmostEqual(rate, row["fraud_transactions"] / row["transactions"],
                                   places=12)


@unittest.skipUnless(_db_available(), "SQL Server not reachable - integration tests skipped")
class FraudCaseValidationTests(unittest.TestCase):
    def test_by_fraud_type(self):
        actual = analysis.fraud_case_breakdown("fraud_type").set_index("fraud_type").sort_index()
        expected = sql_df("""
            SELECT p.fraud_type, COUNT(*) AS cases,
                   AVG(CAST(f.days_to_detection AS float)) AS avg_days,
                   SUM(f.transaction_amount) AS amount
            FROM dbo.Fact_Fraud_Case f
            JOIN dbo.Dim_Fraud_Case_Profile p ON p.fraud_profile_key = f.fraud_profile_key
            GROUP BY p.fraud_type""").set_index("fraud_type").sort_index()
        self.assertEqual(actual.index.tolist(), expected.index.tolist())
        self.assertEqual(actual["cases"].tolist(), expected["cases"].tolist())
        for a, e in zip(actual["avg_days_to_detection"], expected["avg_days"]):
            self.assertAlmostEqual(a, e, places=9)
        for a, e in zip(actual["case_amount"], expected["amount"]):
            self.assertAlmostEqual(a, e, places=2)

    def test_detection_date_basis(self):
        actual = analysis.fraud_case_breakdown("year", date_basis="detection")
        expected = sql_df("""
            SELECT d.year, COUNT(*) AS cases FROM dbo.Fact_Fraud_Case f
            JOIN dbo.Dim_Date d ON d.date_key = f.detection_date_key
            GROUP BY d.year ORDER BY d.year""")
        self.assertEqual(actual["year"].tolist(), expected["year"].tolist())
        self.assertEqual(actual["cases"].tolist(), expected["cases"].tolist())

    def test_case_only_filter(self):
        actual = analysis.fraud_case_breakdown(
            "channel", {"investigation_result": "Not Fraud", "year": 2023})
        expected = sql_one("""
            SELECT COUNT(*) AS n FROM dbo.Fact_Fraud_Case f
            JOIN dbo.Dim_Fraud_Case_Profile p ON p.fraud_profile_key = f.fraud_profile_key
            JOIN dbo.Dim_Date d ON d.date_key = f.transaction_date_key
            WHERE p.investigation_result = ? AND d.year = ?""", ["Not Fraud", 2023])["n"]
        self.assertEqual(actual["cases"].sum(), expected)

    def test_breakdown_by_merchant_category(self):
        df = analysis.fraud_case_breakdown("merchant_category", {"year": 2024})
        expected = sql_df("""
            SELECT m.category AS merchant_category, COUNT(*) AS cases
            FROM dbo.Fact_Fraud_Case f
            JOIN dbo.Dim_Merchant m ON m.merchant_key = f.merchant_key
            JOIN dbo.Dim_Date d ON d.date_key = f.transaction_date_key
            WHERE d.year = 2024 GROUP BY m.category""").set_index("merchant_category")
        merged = df.set_index("merchant_category")
        for cat, row in expected.iterrows():
            self.assertEqual(merged.loc[cat, "cases"], row["cases"])
        self.assertEqual(len(merged), len(expected))
        self.assertIn("avg_days_to_detection", df.columns)

    def test_monthly_series_sum_to_year_totals(self):
        txn = analysis.transaction_breakdown("year_month", {"year": 2025})
        cases = analysis.fraud_case_breakdown("year_month", {"year": 2025})
        self.assertEqual(len(txn), 12)
        self.assertEqual(txn["year_month"].tolist(), sorted(txn["year_month"]))
        k = portal_kpis({"year": 2025})
        self.assertEqual(txn["transactions"].sum(), k["total_transactions"])
        self.assertEqual(cases["cases"].sum(), k["fraud_cases"])


if __name__ == "__main__":
    unittest.main()
