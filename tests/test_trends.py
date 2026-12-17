"""Tests for the Trends page (/trends).

Run from the project folder:
    python -m unittest -v tests.test_trends

Unit tests need no database: they cover the grain rules, filter validation
and the pandas join of the transaction and fraud-case series (with db.py
mocked). Integration tests render the real page against BankFraudDW and
compare every chart and KPI with independent, hand-written SQL.
"""
import os
import re
import sys
import unittest
from datetime import date
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import analysis  # noqa: E402
import app as app_module  # noqa: E402
import db  # noqa: E402
from tests.test_dashboard import _db_available, plot_traces  # noqa: E402

app = app_module.app
URL = "/trends"
BOUNDS = {"min_date": date(2023, 1, 1), "max_date": date(2026, 9, 30)}
CHANNELS = ["ATM", "Branch", "Online Banking"]
CHART_ORDER = ("transactions", "fraud_transactions", "fraud_rate", "fraud_amount", "cases")


def no_db(*args, **kwargs):
    raise AssertionError("validation must fail before any query is sent")


class GrainTests(unittest.TestCase):
    def test_automatic_grain_by_range(self):
        y = analysis.YEARLY_AFTER_DAYS
        self.assertEqual(analysis.choose_time_grain(date(2025, 1, 1), date(2025, 3, 31), y), "date")
        self.assertEqual(analysis.choose_time_grain(date(2025, 1, 1), date(2025, 12, 31), y),
                         "year_month")
        self.assertEqual(analysis.choose_time_grain(date(2023, 1, 1), date(2025, 12, 31), y),
                         "year_month")   # exactly three years
        self.assertEqual(analysis.choose_time_grain(date(2023, 1, 1), date(2026, 9, 30), y), "year")

    def test_dashboard_grain_unchanged(self):
        # Without the yearly threshold (the dashboard) long ranges stay monthly.
        self.assertEqual(analysis.choose_time_grain(date(2023, 1, 1), date(2026, 9, 30)),
                         "year_month")

    def test_rate_axis_has_no_si_suffix(self):
        import charts
        # '~s' would label 0.5 % as '500m%'.
        self.assertEqual(charts._value_axis([0.5, 1.99, 2.0])["tickformat"], "~g")
        self.assertEqual(charts._value_axis([12000, 9000])["tickformat"], "~s")

    def test_add_period(self):
        cases = {
            "year": (pd.DataFrame({"year": pd.array([2024, 2023], dtype="Int64")}),
                     ["2023-01-01", "2024-01-01"]),
            "year_month": (pd.DataFrame({"year_month": ["2024-02", "2024-01"]}),
                           ["2024-01-01", "2024-02-01"]),
            "date": (pd.DataFrame({"date": [date(2024, 1, 2), date(2024, 1, 1)]}),
                     ["2024-01-01", "2024-01-02"]),
        }
        for grain, (df, expected) in cases.items():
            with self.subTest(grain=grain):
                out = analysis.add_period(df, grain)
                self.assertEqual(out["period"].dt.strftime("%Y-%m-%d").tolist(), expected)
        self.assertIn("period", analysis.add_period(pd.DataFrame(columns=["year"]), "year"))


class ValidationTests(unittest.TestCase):
    def test_invalid_filters_raise_before_querying(self):
        bad = [
            {"grain": "week"},
            {"grain": "date"},                                    # 3.75 years per day
            {"grain": "date", "start_date": "2024-01-01", "end_date": "2025-01-01"},
            {"channel": "Carrier Pigeon"},
            {"year": "2019"},
            {"year": "abc"},
            {"start_date": "01/02/2024"},
            {"start_date": "2025-02-01", "end_date": "2025-01-01"},
        ]
        with mock.patch.object(db, "aggregate_transactions", no_db), \
                mock.patch.object(db, "aggregate_fraud_cases", no_db):
            for raw in bad:
                with self.subTest(raw=raw), self.assertRaises(analysis.AnalysisInputError):
                    analysis.trends_data(raw, BOUNDS, CHANNELS)

    def test_daily_allowed_up_to_the_limit(self):
        txn = pd.DataFrame(columns=["date"] + list(db.TRANSACTION_MEASURES))
        cases = pd.DataFrame(columns=["date"] + list(db.FRAUD_CASE_MEASURES))
        with mock.patch.object(db, "aggregate_transactions", return_value=txn), \
                mock.patch.object(db, "aggregate_fraud_cases", return_value=cases):
            data = analysis.trends_data({"grain": "date", "start_date": "2024-01-01",
                                         "end_date": "2024-12-31"}, BOUNDS, CHANNELS)
        self.assertEqual(data["grain"], "date")
        self.assertTrue(data["is_empty"])

    def test_unrelated_fields_ignored(self):
        with mock.patch.object(db, "aggregate_transactions", no_db), \
                mock.patch.object(db, "aggregate_fraud_cases", no_db), \
                self.assertRaises(analysis.AnalysisInputError):
            # fraud_type is not a Trends filter and is dropped; the bad grain still fails.
            analysis.trends_data({"fraud_type": "x", "grain": "x"}, BOUNDS, CHANNELS)


class JoinTests(unittest.TestCase):
    """The pandas join of the two aggregate queries (db.py mocked)."""

    def run_trends(self, txn_rows, case_rows, raw=None, key="year"):
        txn = pd.DataFrame(txn_rows, columns=[key, "transactions", "fraud_transactions",
                                              "amount", "fraud_amount"])
        cases = pd.DataFrame(case_rows, columns=[key, "cases", "case_amount",
                                                 "detection_days_total", "detection_cases"])
        with mock.patch.object(db, "aggregate_transactions", return_value=txn) as t, \
                mock.patch.object(db, "aggregate_fraud_cases", return_value=cases) as c:
            data = analysis.trends_data(raw or {}, BOUNDS, CHANNELS)
        return data, t, c

    def test_periods_from_either_side_are_kept_and_rates_recomputed(self):
        data, t, c = self.run_trends(
            [(2023, 1000, 20, 5000.0, 100.0), (2024, 500, 5, 2500.0, 25.0)],
            [(2024, 7, 70.0, 140, 7), (2025, 3, 30.0, 30, 3)])
        s = data["series"]
        self.assertEqual(data["grain"], "year")                   # full range -> yearly
        self.assertEqual(s["year"].tolist(), [2023, 2024, 2025])
        self.assertEqual(s["transactions"].tolist(), [1000, 500, 0])
        self.assertEqual(s["cases"].tolist(), [0, 7, 3])
        self.assertAlmostEqual(s.loc[0, "fraud_rate"], 0.02)
        self.assertTrue(pd.isna(s.loc[2, "fraud_rate"]))           # no transactions -> no rate
        k = data["kpis"]
        self.assertEqual((k["total_transactions"], k["fraud_transactions"], k["fraud_cases"]),
                         (1500, 25, 10))
        self.assertAlmostEqual(k["fraud_rate"], 25 / 1500)         # from sums, not mean of rates
        self.assertNotAlmostEqual(k["fraud_rate"], (0.02 + 0.01) / 2)
        # One query per fact, both grouped by the same grain and filters; cases by transaction date.
        self.assertEqual(t.call_count, 1)
        self.assertEqual(c.call_count, 1)
        self.assertEqual(t.call_args.args[0], ["year"])
        self.assertEqual(c.call_args.args[0], ["year"])
        self.assertEqual(c.call_args.args[4], "transaction")

    def test_channel_and_year_filters_reach_both_queries(self):
        _, t, c = self.run_trends([], [], {"year": "2024", "channel": "ATM"}, key="year_month")
        self.assertEqual(t.call_args.args[0], ["year_month"])     # one year -> monthly
        for call in (t, c):
            self.assertEqual(call.call_args.args[1], {"year": [2024], "channel": ["ATM"]})

    def test_partial_year_note(self):
        data, _, _ = self.run_trends([(2026, 10, 1, 10.0, 1.0)], [], {"year": "2026", "grain": "year"})
        self.assertIn("2026 (to 30 Sep 2026)", data["partial_note"])


class RouteUnitTests(unittest.TestCase):
    def setUp(self):
        app_module._cache.clear()
        self.client = app.test_client()

    def tearDown(self):
        app_module._cache.clear()

    def test_database_down_shows_error_not_crash(self):
        with mock.patch.object(db, "get_date_bounds", side_effect=db.DatabaseError("Could not connect.")):
            r = self.client.get(URL)
        self.assertEqual(r.status_code, 503)
        self.assertIn("Trend data could not be loaded", r.get_data(as_text=True))

    def test_invalid_filters_return_400(self):
        with mock.patch.object(db, "get_date_bounds", return_value=BOUNDS), \
                mock.patch.object(db, "get_distinct_values", return_value=CHANNELS), \
                mock.patch.object(db, "aggregate_transactions", no_db), \
                mock.patch.object(db, "aggregate_fraud_cases", no_db):
            for q in ("grain=week", "grain=date", "channel=Nope", "year=2019", "start_date=bad"):
                with self.subTest(query=q):
                    r = self.client.get(f"{URL}?{q}")
                    self.assertEqual(r.status_code, 400)
                    self.assertIn("Invalid filter", r.get_data(as_text=True))


@unittest.skipUnless(_db_available(), "SQL Server not reachable - integration tests skipped")
class TrendsIntegrationTests(unittest.TestCase):
    """Rendered charts and KPIs vs independent SQL (FULL OUTER JOIN of both facts)."""

    PERIOD = {"year": "CAST(d.year AS varchar(4))", "year_month": "d.year_month",
              "date": "CONVERT(char(10), d.full_date, 23)"}

    def setUp(self):
        app_module._cache.clear()
        self.client = app.test_client()

    def get(self, query=""):
        r = self.client.get(f"{URL}?{query}")
        return r, r.get_data(as_text=True)

    def expected(self, grain, where="1 = 1", params=()):
        period = self.PERIOD[grain]
        return db.query_df(f"""
            WITH t AS (
                SELECT {period} AS period, COUNT(*) AS transactions,
                       SUM(CASE WHEN f.is_fraud = 1 THEN 1 ELSE 0 END) AS fraud_transactions,
                       SUM(CASE WHEN f.is_fraud = 1 THEN f.amount ELSE 0 END) AS fraud_amount
                FROM dbo.Fact_Transaction f
                JOIN dbo.Dim_Date d ON d.date_key = f.date_key
                JOIN dbo.Dim_Channel ch ON ch.channel_key = f.channel_key
                WHERE {where} GROUP BY {period}),
            c AS (
                SELECT {period} AS period, COUNT(*) AS cases
                FROM dbo.Fact_Fraud_Case f
                JOIN dbo.Dim_Date d ON d.date_key = f.transaction_date_key
                JOIN dbo.Dim_Channel ch ON ch.channel_key = f.channel_key
                WHERE {where} GROUP BY {period})
            SELECT COALESCE(t.period, c.period) AS period,
                   ISNULL(t.transactions, 0) AS transactions,
                   ISNULL(t.fraud_transactions, 0) AS fraud_transactions,
                   ISNULL(t.fraud_amount, 0) AS fraud_amount,
                   ISNULL(c.cases, 0) AS cases
            FROM t FULL OUTER JOIN c ON c.period = t.period
            ORDER BY period""", list(params) * 2)

    def assertPageMatches(self, body, e):
        figs = plot_traces(body)
        self.assertEqual(len(figs), 5)
        lines = dict(zip(CHART_ORDER, (f[0] for f in figs)))
        n = len(e)
        for name in CHART_ORDER:
            self.assertEqual(len(lines[name]["x"]), n, name)
        self.assertEqual(list(lines["transactions"]["y"]), e["transactions"].tolist())
        self.assertEqual(list(lines["fraud_transactions"]["y"]), e["fraud_transactions"].tolist())
        self.assertEqual(list(lines["cases"]["y"]), e["cases"].tolist())
        for got, want in zip(lines["fraud_amount"]["y"], e["fraud_amount"]):
            self.assertAlmostEqual(got, want, places=2)
        for got, (_, row) in zip(lines["fraud_rate"]["y"], e.iterrows()):
            self.assertAlmostEqual(got, row["fraud_transactions"] * 100 / row["transactions"],
                                   places=9)
        total, fraud = e["transactions"].sum(), e["fraud_transactions"].sum()
        self.assertIn(f"{total:,.0f} transactions", body)
        self.assertIn(f"{fraud:,.0f} flagged as fraud", body)
        self.assertIn(f"{fraud / total * 100:.2f}%", body)
        self.assertIn(f"{e['fraud_amount'].sum():,.2f} in fraudulent transactions", body)
        self.assertIn(f"{e['cases'].sum():,.0f} investigation cases", body)

    def test_unfiltered_is_yearly(self):
        r, body = self.get()
        self.assertEqual(r.status_code, 200)
        e = self.expected("year")
        self.assertEqual(len(e), 4)
        self.assertPageMatches(body, e)
        self.assertIn("Per year", body)
        self.assertIn("Partial years", body)
        self.assertIn("/vendor/plotly.min.js", body.split("</head>")[0])

    def test_year_and_channel_is_monthly(self):
        r, body = self.get("year=2024&channel=ATM")
        self.assertEqual(r.status_code, 200)
        e = self.expected("year_month", "d.year = ? AND ch.channel_name = ?", [2024, "ATM"])
        self.assertEqual(len(e), 12)
        self.assertPageMatches(body, e)
        self.assertIn("Per month", body)

    def test_short_range_is_daily(self):
        r, body = self.get("start_date=2025-03-01&end_date=2025-03-31&channel=Online+Banking")
        self.assertEqual(r.status_code, 200)
        e = self.expected("date", "d.full_date BETWEEN ? AND ? AND ch.channel_name = ?",
                          [date(2025, 3, 1), date(2025, 3, 31), "Online Banking"])
        self.assertEqual(len(e), 31)
        self.assertPageMatches(body, e)
        self.assertIn("Per day", body)

    def test_monthly_override_for_full_range(self):
        r, body = self.get("grain=year_month")
        self.assertEqual(r.status_code, 200)
        e = self.expected("year_month")
        self.assertEqual(len(e), 45)
        self.assertPageMatches(body, e)

    def test_fraud_cases_are_not_fraudulent_transactions(self):
        _, body = self.get()
        cases = re.search(r"([\d,]+) investigation cases", body).group(1)
        fraud = re.search(r"([\d,]+) flagged as fraud", body).group(1)
        self.assertNotEqual(cases, fraud)
        self.assertIn("Fraud cases are investigations", body)

    def test_empty_period(self):
        r, body = self.get("start_date=2022-01-01&end_date=2022-12-31")
        self.assertEqual(r.status_code, 200)
        self.assertIn("No transactions or fraud cases match these filters", body)
        self.assertNotIn("Plotly.newPlot", body)

    def test_invalid_filters(self):
        for q in ("grain=week", "grain=date", "channel=Carrier+Pigeon", "year=2019"):
            with self.subTest(query=q):
                r, body = self.get(q)
                self.assertEqual(r.status_code, 400)
                self.assertIn("Invalid filter", body)

    def test_user_input_is_escaped(self):
        _, body = self.get("channel=%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertNotIn("<script>alert(1)</script>", body)

    def test_navigation(self):
        _, body = self.get()
        self.assertRegex(body, r'<a href="/trends"\s+class="nav-link active"\s+aria-current="page">Trends</a>')


if __name__ == "__main__":
    unittest.main()
