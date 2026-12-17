"""Tests for the dashboard page (/dashboard).

Run from the project folder:
    python -m unittest -v tests.test_dashboard

Unit tests need no database. Integration tests render the real page against
BankFraudDW and compare the KPI cards and chart data with independent SQL.
"""
import base64
import json
import os
import re
import sys
import unittest
from datetime import date
from unittest import mock

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import analysis  # noqa: E402
import app as app_module  # noqa: E402
import charts  # noqa: E402
import db  # noqa: E402

app = app_module.app


def _db_available():
    return db.check_connection().get("login") is not None


def _decode(obj):
    """Plotly >= 6 embeds numeric arrays as {"dtype", "bdata"} (base64)."""
    if isinstance(obj, dict):
        if set(obj) >= {"dtype", "bdata"}:
            return np.frombuffer(base64.b64decode(obj["bdata"]),
                                 dtype=np.dtype(obj["dtype"])).tolist()
        return {k: _decode(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decode(v) for v in obj]
    return obj


def plot_traces(html):
    """Extract the Plotly trace data embedded in the rendered page."""
    figs = []
    for m in re.finditer(r'Plotly\.newPlot\(\s*"[^"]+",\s*(\[.*?\]),\s*\{', html, re.DOTALL):
        figs.append(_decode(json.loads(m.group(1))))
    return figs


class UnitTests(unittest.TestCase):
    def setUp(self):
        app_module._cache.clear()
        self.client = app.test_client()

    def test_compact_number(self):
        cases = {812: "812", 133712: "134K", 5456073: "5.46M", 999999: "1.00M",
                 3059985000: "3.06B", None: "-"}
        for value, expected in cases.items():
            self.assertEqual(charts.compact_number(value), expected)

    def test_time_grain(self):
        self.assertEqual(analysis.choose_time_grain(date(2025, 3, 1), date(2025, 3, 31)), "date")
        self.assertEqual(analysis.choose_time_grain(date(2024, 1, 1), date(2024, 12, 31)),
                         "year_month")

    def test_effective_range_intersects_year_and_data(self):
        bounds = {"min_date": date(2023, 1, 1), "max_date": date(2026, 9, 30)}
        self.assertEqual(analysis.effective_date_range({"year": [2026]}, bounds),
                         (date(2026, 1, 1), date(2026, 9, 30)))
        self.assertEqual(analysis.effective_date_range(
            {"year": [2024], "start_date": date(2024, 6, 1)}, bounds),
            (date(2024, 6, 1), date(2024, 12, 31)))

    def test_summary_of_empty_frame(self):
        k = analysis.summarize_transactions(pd.DataFrame())
        self.assertEqual(k["total_transactions"], 0)
        self.assertIsNone(k["fraud_rate"])

    def test_database_down_shows_error_not_crash(self):
        with mock.patch.object(db, "get_date_bounds",
                               side_effect=db.DatabaseError("Could not connect.")):
            r = self.client.get("/dashboard")
        self.assertEqual(r.status_code, 503)
        body = r.get_data(as_text=True)
        self.assertIn("Dashboard data could not be loaded", body)
        self.assertIn("Try again", body)
        self.assertNotIn("Plotly.newPlot", body)

    def test_invalid_filter_returns_400_with_message(self):
        with mock.patch.object(db, "get_date_bounds",
                               return_value={"min_date": date(2023, 1, 1),
                                             "max_date": date(2026, 9, 30)}), \
             mock.patch.object(db, "get_distinct_values", return_value=["ATM"]):
            for q in ("start_date=31-12-2024", "year=abc",
                      "start_date=2025-02-01&end_date=2025-01-01"):
                with self.subTest(query=q):
                    r = self.client.get("/dashboard?" + q)
                    self.assertEqual(r.status_code, 400)
                    self.assertIn("Invalid filter", r.get_data(as_text=True))


@unittest.skipUnless(_db_available(), "SQL Server not reachable - integration tests skipped")
class DashboardIntegrationTests(unittest.TestCase):
    def setUp(self):
        app_module._cache.clear()
        self.client = app.test_client()

    def get(self, query=""):
        r = self.client.get("/dashboard" + query)
        return r, r.get_data(as_text=True)

    def expected(self, where="1 = 1", params=()):
        return db.query_one(f"""
            SELECT COUNT(*) AS n,
                   SUM(CASE WHEN f.is_fraud = 1 THEN 1 ELSE 0 END) AS fraud,
                   SUM(f.amount) AS amount,
                   SUM(CASE WHEN f.is_fraud = 1 THEN f.amount ELSE 0 END) AS fraud_amount
            FROM dbo.Fact_Transaction f
            JOIN dbo.Dim_Date d ON d.date_key = f.date_key
            JOIN dbo.Dim_Channel ch ON ch.channel_key = f.channel_key
            WHERE {where}""", list(params))

    def assertKpiCards(self, body, e):
        self.assertIn(f"{e['n']:,.0f} transactions", body)
        self.assertIn(f"{e['fraud']:,.0f} flagged as fraud", body)
        self.assertIn(f"{e['amount']:,.2f}", body)
        self.assertIn(f"{e['fraud_amount']:,.2f}", body)
        self.assertIn(f"{e['fraud'] / e['n'] * 100:.2f}%", body)

    def test_unfiltered_page(self):
        r, body = self.get()
        self.assertEqual(r.status_code, 200)
        self.assertKpiCards(body, self.expected())
        self.assertEqual(len(plot_traces(body)), 4)
        self.assertIn("/vendor/plotly.min.js", body.split("</head>")[0])  # loads before charts

    def test_year_and_channel_filter_updates_kpis_and_charts(self):
        r, body = self.get("?year=2024&channel=ATM")
        self.assertEqual(r.status_code, 200)
        self.assertKpiCards(body, self.expected("d.year = ? AND ch.channel_name = ?",
                                                [2024, "ATM"]))
        volume, fraud_count, fraud_amount, channel = plot_traces(body)
        # Monthly series for 2024: 12 points, summing to the filtered totals.
        monthly = db.query_df("""
            SELECT d.year_month, COUNT(*) AS n,
                   SUM(CASE WHEN f.is_fraud = 1 THEN 1 ELSE 0 END) AS fraud
            FROM dbo.Fact_Transaction f
            JOIN dbo.Dim_Date d ON d.date_key = f.date_key
            JOIN dbo.Dim_Channel ch ON ch.channel_key = f.channel_key
            WHERE d.year = 2024 AND ch.channel_name = 'ATM'
            GROUP BY d.year_month ORDER BY d.year_month""")
        self.assertEqual(len(volume[0]["x"]), 12)
        self.assertEqual(volume[0]["y"], monthly["n"].tolist())
        self.assertEqual(fraud_count[0]["y"], monthly["fraud"].tolist())
        # Channel chart keeps all channels (for context) and highlights ATM.
        bars = channel[0]
        by_channel = dict(zip(bars["y"], bars["marker"]["color"]))
        self.assertEqual(by_channel["ATM"], charts.INK)
        self.assertTrue(all(c == charts.INK_MUTED for ch, c in by_channel.items() if ch != "ATM"))
        self.assertIn("Selected channel highlighted", body)

    def test_channel_chart_matches_sql(self):
        _, body = self.get("?year=2025")
        bars = plot_traces(body)[3][0]
        actual = dict(zip(bars["y"], bars["x"]))
        expected = db.query_df("""
            SELECT ch.channel_name, SUM(CASE WHEN f.is_fraud = 1 THEN 1 ELSE 0 END) AS fraud
            FROM dbo.Fact_Transaction f
            JOIN dbo.Dim_Date d ON d.date_key = f.date_key
            JOIN dbo.Dim_Channel ch ON ch.channel_key = f.channel_key
            WHERE d.year = 2025 GROUP BY ch.channel_name""")
        self.assertEqual(actual, dict(zip(expected["channel_name"], expected["fraud"])))

    def test_date_range_switches_to_daily(self):
        r, body = self.get("?start_date=2025-03-01&end_date=2025-03-31")
        self.assertEqual(r.status_code, 200)
        self.assertKpiCards(body, self.expected("d.full_date BETWEEN ? AND ?",
                                                [date(2025, 3, 1), date(2025, 3, 31)]))
        self.assertEqual(len(plot_traces(body)[0][0]["x"]), 31)
        self.assertIn("Per day", body)

    def test_partial_month_caveat(self):
        _, body = self.get("?start_date=2025-05-15&end_date=2025-11-10")
        self.assertIn("Partial months", body)

    def test_empty_result(self):
        r, body = self.get("?start_date=2022-01-01&end_date=2022-12-31")
        self.assertEqual(r.status_code, 200)
        self.assertIn("No transactions match these filters", body)
        self.assertNotIn("Plotly.newPlot", body)

    def test_unknown_channel_is_empty_not_error(self):
        r, body = self.get("?channel=Carrier+Pigeon")
        self.assertEqual(r.status_code, 200)
        self.assertIn("No transactions match these filters", body)

    def test_user_input_is_escaped(self):
        _, body = self.get("?channel=%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertNotIn("<script>alert(1)</script>", body)


if __name__ == "__main__":
    unittest.main()
