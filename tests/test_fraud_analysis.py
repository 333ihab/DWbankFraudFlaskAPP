"""Tests for the Fraud Case Analysis page (/fraud-analysis).

Run from the project folder:
    python -m unittest -v tests.test_fraud_analysis

Unit tests need no database. Integration tests render the real page against
BankFraudDW and compare the KPI cards and every chart's data with
independent, hand-written SQL on Fact_Fraud_Case.
"""
import html as html_lib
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
import charts  # noqa: E402
import db  # noqa: E402
from tests.test_dashboard import _db_available, plot_traces  # noqa: E402

app = app_module.app
URL = "/fraud-analysis"

# Figure order on the page.
CASES, BY_YEAR, FRAUD_TYPE, MERCHANT, LOCATION = range(5)


def kpi_titles(page):
    """Exact KPI values are in each card's title attribute."""
    return [html_lib.unescape(t) for t in re.findall(r'<div class="kpi" title="([^"]*)"', page)]


def kpi_values(page):
    return re.findall(r'class="kpi-value">([^<]*)<', page)


def bars(trace):
    """{label: value} of a horizontal bar trace."""
    return dict(zip(trace["y"], trace["x"]))


# Independent SQL: same joins the warehouse defines (FKs on Fact_Fraud_Case).
def sql_where(basis="transaction", start=None, end=None, fraud_type=None, location=None):
    date_col = {"transaction": "transaction_date_key", "detection": "detection_date_key"}[basis]
    joins = (f" JOIN dbo.Dim_Date d ON d.date_key = f.{date_col}"
             " JOIN dbo.Dim_Fraud_Case_Profile p ON p.fraud_profile_key = f.fraud_profile_key"
             " JOIN dbo.Dim_Location l ON l.location_key = f.location_key"
             " JOIN dbo.Dim_Merchant m ON m.merchant_key = f.merchant_key")
    clauses, params = ["1 = 1"], []
    if start:
        clauses.append("d.full_date >= ?"); params.append(start)
    if end:
        clauses.append("d.full_date <= ?"); params.append(end)
    if fraud_type:
        clauses.append("p.fraud_type = ?"); params.append(fraud_type)
    if location:
        clauses.append("l.city + ', ' + l.country = ?"); params.append(location)
    return joins, " AND ".join(clauses), params


def sql_frame(select, group, order=None, **filters):
    joins, where, params = sql_where(**filters)
    sql = f"SELECT {select} FROM dbo.Fact_Fraud_Case f{joins} WHERE {where}"
    if group:
        sql += f" GROUP BY {group}"
    if order:
        sql += f" ORDER BY {order}"
    return db.query_df(sql, params)


def sql_kpis(**filters):
    row = sql_frame("COUNT(*) AS cases, SUM(f.transaction_amount) AS amount, "
                    "AVG(CAST(f.days_to_detection AS float)) AS avg_days", None, **filters)
    return row.iloc[0]


class UnitTests(unittest.TestCase):
    def setUp(self):
        app_module._cache.clear()
        self.client = app.test_client()

    def test_case_date_basis(self):
        self.assertEqual(analysis.case_date_basis(""), "transaction")
        self.assertEqual(analysis.case_date_basis(" Detection "), "detection")
        with self.assertRaises(analysis.AnalysisInputError):
            analysis.case_date_basis("posting")

    def test_summary_of_empty_frame(self):
        k = analysis.summarize_cases(pd.DataFrame())
        self.assertEqual(k["fraud_cases"], 0)
        self.assertEqual(k["case_amount"], 0.0)
        self.assertIsNone(k["avg_days_to_detection"])

    def test_average_is_recomputed_from_sums(self):
        # Two months: (10 cases, 100 days) and (30 cases, 900 days) -> 1000/40 = 25,
        # not the mean of the monthly averages (10 + 30) / 2 = 20.
        df = pd.DataFrame({"cases": [10, 30], "case_amount": [1.0, 2.0],
                           "detection_days_total": [100, 900], "detection_cases": [10, 30]})
        self.assertEqual(analysis.summarize_cases(df)["avg_days_to_detection"], 25)

    def test_location_with_comma_is_one_value(self):
        f = analysis.clean_filters({"location": "Rabat, Morocco", "year": "2024,2025"},
                                   allow_case_fields=True)
        self.assertEqual(f["location"], ["Rabat, Morocco"])
        self.assertEqual(f["year"], [2024, 2025])

    def test_partial_years(self):
        self.assertIsNone(analysis._partial_years([2024], date(2024, 1, 1), date(2024, 12, 31)))
        self.assertEqual(analysis._partial_years([2025, 2026], date(2025, 1, 1), date(2026, 9, 30)),
                         "Partial years: 2026 (to 30 Sep 2026).")

    def test_small_count_axis_uses_whole_numbers(self):
        self.assertEqual(charts._value_axis([0, 1, 2])["dtick"], 1)
        self.assertEqual(charts._value_axis([0, 1500])["tickformat"], "~s")

    def test_invalid_filters_return_400(self):
        for query in ("?start_date=31-12-2024", "?start_date=2025-02-01&end_date=2025-01-01",
                      "?basis=posting"):
            with mock.patch.object(db, "get_fraud_case_date_bounds",
                                   return_value={"min_date": date(2023, 1, 1),
                                                 "max_date": date(2026, 9, 30)}), \
                 mock.patch.object(db, "get_distinct_values", return_value=[]):
                resp = self.client.get(URL + query)
            self.assertEqual(resp.status_code, 400, query)
            self.assertIn("Invalid filter", resp.get_data(as_text=True))

    def test_database_down_returns_503_page(self):
        with mock.patch.object(db, "get_fraud_case_date_bounds",
                               side_effect=db.DatabaseError("Cannot connect to SQL Server.")):
            resp = self.client.get(URL)
        page = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 503)
        self.assertIn("Fraud case data could not be loaded", page)
        self.assertIn("Try again", page)
        self.assertNotIn("Plotly.newPlot", page)


@unittest.skipUnless(_db_available(), "SQL Server (BankFraudDW) is not reachable")
class IntegrationTests(unittest.TestCase):
    def setUp(self):
        app_module._cache.clear()
        self.client = app.test_client()

    def get(self, query=""):
        resp = self.client.get(URL + query)
        self.assertEqual(resp.status_code, 200, query)
        return resp.get_data(as_text=True)

    def assert_kpis(self, page, **filters):
        expected = sql_kpis(**filters)
        titles = kpi_titles(page)
        self.assertEqual(titles[0], f"{int(expected.cases):,}")
        self.assertEqual(titles[1], f"{float(expected.amount):,.2f}")
        self.assertEqual(kpi_values(page)[2], f"{expected.avg_days:.1f} days")
        return expected

    def test_unfiltered_kpis_match_sql(self):
        page = self.get()
        expected = self.assert_kpis(page)
        # Cases are investigations, not fraudulent transactions.
        fraud_txn = db.query_one("SELECT SUM(CAST(fraudulent_transaction_count AS bigint)) AS n "
                                 "FROM dbo.Fact_Transaction")["n"]
        self.assertNotEqual(int(expected.cases), int(fraud_txn))
        self.assertEqual(len(plot_traces(page)), 5)

    def test_combined_filters_update_kpis_and_charts(self):
        f = dict(start="2024-01-01", end="2025-06-30", fraud_type="Phishing",
                 location="Rabat, Morocco")
        page = self.get("?start_date=2024-01-01&end_date=2025-06-30"
                        "&fraud_type=Phishing&location=Rabat%2C+Morocco")
        expected = self.assert_kpis(page, **f)
        figs = plot_traces(page)
        # Cases over time sum to the KPI.
        self.assertEqual(sum(figs[CASES][0]["y"]), int(expected.cases))
        # Amount by year matches SQL.
        by_year = sql_frame("d.year AS year, SUM(f.transaction_amount) AS amount",
                            "d.year", "d.year", **f)
        year_trace = figs[BY_YEAR][0]
        self.assertEqual(year_trace["x"], [str(y) for y in by_year["year"]])
        for got, want in zip(year_trace["y"], by_year["amount"]):
            self.assertAlmostEqual(got, float(want), places=2)

    def test_fraud_type_chart_shows_all_types_with_selection_highlighted(self):
        page = self.get("?fraud_type=Money+Mule&location=Miami%2C+United+States")
        trace = plot_traces(page)[FRAUD_TYPE][0]
        expected = sql_frame("p.fraud_type AS label, COUNT(*) AS n", "p.fraud_type",
                             location="Miami, United States")
        self.assertEqual(bars(trace), dict(zip(expected["label"], expected["n"])))
        colors = dict(zip(trace["y"], trace["marker"]["color"]))
        self.assertEqual(colors.pop("Money Mule"), charts.INK)
        self.assertTrue(all(c == charts.INK_MUTED for c in colors.values()))

    def test_location_chart_matches_sql(self):
        page = self.get("?fraud_type=Card+Skimming&location=Rabat%2C+Morocco")
        trace = plot_traces(page)[LOCATION][0]
        expected = sql_frame("l.city + ', ' + l.country AS label, COUNT(*) AS n",
                             "l.city, l.country", fraud_type="Card Skimming")
        self.assertEqual(bars(trace), dict(zip(expected["label"], expected["n"])))
        self.assertEqual(trace["y"][-1], expected.sort_values("n").iloc[-1]["label"])  # top bar
        colors = dict(zip(trace["y"], trace["marker"]["color"]))
        self.assertEqual(colors["Rabat, Morocco"], charts.INK)

    def test_merchant_chart_is_top_named_merchants(self):
        page = self.get("?fraud_type=Phishing")
        trace = plot_traces(page)[MERCHANT][0]
        expected = sql_frame("TOP (11) m.merchant_name AS label, COUNT(*) AS n",
                             "m.merchant_name", "COUNT(*) DESC, m.merchant_name",
                             fraud_type="Phishing")
        expected = expected[expected["label"] != "No merchant"].head(10)
        self.assertEqual(list(reversed(trace["y"])), list(expected["label"]))
        self.assertEqual(list(reversed(trace["x"])), list(expected["n"]))
        self.assertNotIn("No merchant", trace["y"])
        no_merchant = db.query_one(
            "SELECT COUNT(*) AS n FROM dbo.Fact_Fraud_Case f "
            "JOIN dbo.Dim_Fraud_Case_Profile p ON p.fraud_profile_key = f.fraud_profile_key "
            "WHERE f.merchant_key = -1 AND p.fraud_type = ?", ["Phishing"])["n"]
        self.assertIn(f"{no_merchant:,} cases", page)

    def test_detection_date_basis(self):
        f = dict(basis="detection", start="2026-10-01", end="2026-11-30")
        page = self.get("?basis=detection&start_date=2026-10-01&end_date=2026-11-30")
        expected = self.assert_kpis(page, **f)
        self.assertGreater(int(expected.cases), 0)   # detections run past the last transaction
        # A transaction-date filter for the same window finds nothing.
        self.assertIn("No fraud cases match", self.get("?start_date=2026-10-01&end_date=2026-11-30"))

    def test_short_range_is_daily(self):
        page = self.get("?start_date=2025-03-01&end_date=2025-03-31")
        series = plot_traces(page)[CASES][0]
        self.assertEqual(len(series["x"]), 31)
        self.assertIn("Per day", page)

    def test_empty_results(self):
        for query in ("?start_date=2020-01-01&end_date=2020-12-31", "?fraud_type=Not+a+type"):
            page = self.get(query)
            self.assertIn("No fraud cases match these filters", page)
            self.assertNotIn("Plotly.newPlot", page)

    def test_filter_values_are_escaped(self):
        page = self.get("?fraud_type=%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertNotIn("<script>alert(1)</script>", page)

    def test_navigation_links_to_page(self):
        page = self.client.get("/dashboard").get_data(as_text=True)
        self.assertIn(f'href="{URL}"', page)
        self.assertIn('aria-current="page"', self.get())


if __name__ == "__main__":
    unittest.main()
