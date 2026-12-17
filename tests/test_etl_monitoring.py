"""Tests for the ETL Monitoring page (/etl-monitoring).

Run from the project folder:
    python -m unittest -v tests.test_etl_monitoring

Unit tests mock db.py to cover states the live database is not in (missing
tables, no runs, a failed run, a section that cannot load). Integration
tests compare the rendered page with independent SQL on the etl schema and
check that rendering the page issues only read-only SQL and changes nothing.
"""
import html as html_lib
import os
import re
import sys
import unittest
from datetime import datetime
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import analysis  # noqa: E402
import app as app_module  # noqa: E402
import db  # noqa: E402
from tests.test_dashboard import _db_available, plot_traces  # noqa: E402

app = app_module.app
URL = "/etl-monitoring"


def kpis(page):
    """{label: (value, note)} of the KPI cards."""
    cards = re.findall(r'class="kpi-label">([^<]*)</div>\s*<div class="kpi-value">([^<]*)</div>'
                       r'\s*<div class="kpi-note">([^<]*)</div>', page)
    return {html_lib.unescape(l): (html_lib.unescape(v), html_lib.unescape(n))
            for l, v, n in cards}


def run_frame(rows):
    cols = ["run_id", "status", "start_time", "end_time", "error_message", "steps_logged",
            "rows_inserted_logged", "first_log_time", "last_log_time", "rows_rejected"]
    return pd.DataFrame(rows, columns=cols)


def empty_watermarks():
    return pd.DataFrame(columns=["source_name", "last_key", "warehouse_table",
                                 "warehouse_max_key", "used_by"])


class MockedDb:
    """Patch every db call the page makes; override per test."""

    def __init__(self, present=db.ETL_TABLES, runs=None, success=None, steps=None,
                 rejects=None, watermarks=None, tables=None):
        self.patches = [
            mock.patch.object(db, "get_etl_tables_present", return_value=list(present)),
            mock.patch.object(db, "get_etl_run_history",
                              return_value=runs if runs is not None else run_frame([])),
            mock.patch.object(db, "get_latest_run_with_status", return_value=success or {}),
            mock.patch.object(db, "get_load_log",
                              return_value=steps if steps is not None else pd.DataFrame()),
            mock.patch.object(db, "get_reject_summary",
                              return_value=rejects if rejects is not None else pd.DataFrame()),
            mock.patch.object(db, "get_watermark_status",
                              return_value=watermarks if watermarks is not None else empty_watermarks()),
            mock.patch.object(db, "table_row_counts",
                              return_value=tables if tables is not None else
                              pd.DataFrame(columns=["schema_name", "table_name", "row_count"])),
        ]

    def __enter__(self):
        return [p.start() for p in self.patches]

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


class UnitTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_format_duration(self):
        self.assertEqual(analysis.format_duration(108), "1 min 48 s")
        self.assertEqual(analysis.format_duration(42.4), "42 s")
        self.assertEqual(analysis.format_duration(3725), "1 h 2 min")
        self.assertIsNone(analysis.format_duration(None))
        self.assertIsNone(analysis.format_duration(float("nan")))
        self.assertIsNone(analysis.format_duration(-5))

    def test_parse_run_id(self):
        self.assertIsNone(analysis.parse_run_id(""))
        self.assertEqual(analysis.parse_run_id(" 7 "), 7)
        for bad in ("abc", "0", "-1", "1.5"):
            with self.assertRaises(analysis.AnalysisInputError):
                analysis.parse_run_id(bad)

    def test_database_down_returns_503(self):
        with mock.patch.object(db, "get_etl_tables_present",
                               side_effect=db.DatabaseError("Cannot connect to SQL Server.")):
            resp = self.client.get(URL)
        page = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 503)
        self.assertIn("ETL metadata could not be loaded", page)
        self.assertIn("Try again", page)

    def test_missing_metadata_tables_are_named(self):
        with MockedDb(present=[]):
            resp = self.client.get(URL)
        page = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Some ETL metadata is unavailable", page)
        for t in db.ETL_TABLES:
            self.assertIn(f"etl.{t}", page)
        self.assertNotIn('class="kpi"', page)          # nothing invented

    def test_no_runs_recorded(self):
        with MockedDb():
            page = self.client.get(URL).get_data(as_text=True)
        self.assertIn("No ETL executions recorded", page)
        self.assertNotIn('class="kpi"', page)

    def test_failed_run_without_end_time(self):
        runs = run_frame([
            [3, "Failed", datetime(2026, 12, 4, 1, 0, 0), None, "Arithmetic overflow", 2, 21,
             None, None, 5],
        ])
        with MockedDb(runs=runs, success={}):
            resp = self.client.get(URL)
        page = resp.get_data(as_text=True)
        cards = kpis(page)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(cards["Latest execution"][0], "Failed")
        self.assertEqual(cards["Last successful execution"][0], "None recorded")
        self.assertEqual(cards["Execution duration"], ("-", "no end time recorded for run 3"))
        self.assertEqual(cards["Rejected records"][0], "5")
        self.assertIn('class="status status-failed"', page)
        self.assertIn("Arithmetic overflow", page)
        self.assertNotIn("nan", page.lower().replace("nanosecond", ""))

    def test_one_section_failing_keeps_the_rest(self):
        runs = run_frame([[1, "Succeeded", datetime(2026, 1, 1, 0, 0), datetime(2026, 1, 1, 0, 2),
                           None, 0, 0, None, None, 0]])
        with MockedDb(runs=runs, success={"run_id": 1, "status": "Succeeded",
                                          "start_time": datetime(2026, 1, 1, 0, 0),
                                          "end_time": datetime(2026, 1, 1, 0, 2)}) as mocks:
            mocks[5].side_effect = db.DatabaseError("SELECT permission denied on etl.Watermark")
            resp = self.client.get(URL)
        page = resp.get_data(as_text=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("This section could not be loaded: SELECT permission denied", page)
        self.assertEqual(kpis(page)["Execution duration"][0], "2 min 0 s")

    def test_unknown_run_is_400(self):
        runs = run_frame([[1, "Succeeded", datetime(2026, 1, 1), datetime(2026, 1, 1, 0, 1),
                           None, 0, 0, None, None, 0]])
        with MockedDb(runs=runs):
            resp = self.client.get(URL + "?run_id=42")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Run 42 is not among", resp.get_data(as_text=True))


@unittest.skipUnless(_db_available(), "SQL Server (BankFraudDW) is not reachable")
class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def get(self, query=""):
        resp = self.client.get(URL + query)
        self.assertEqual(resp.status_code, 200, query)
        return resp.get_data(as_text=True)

    def test_kpis_match_sql(self):
        page = self.get()
        cards = kpis(page)
        latest = db.query_one("SELECT TOP (1) run_id, status, start_time, end_time, "
                              "DATEDIFF(SECOND, start_time, end_time) AS secs "
                              "FROM etl.ETL_Run ORDER BY run_id DESC")
        self.assertEqual(cards["Latest execution"][0], latest["status"])
        self.assertIn(f"Run {latest['run_id']}", cards["Latest execution"][1])
        self.assertEqual(cards["Execution duration"][0], analysis.format_duration(latest["secs"]))

        success = db.query_one("SELECT TOP (1) run_id, end_time FROM etl.ETL_Run "
                               "WHERE status = 'Succeeded' ORDER BY run_id DESC")
        if success:
            self.assertEqual(cards["Last successful execution"][0],
                             success["end_time"].strftime("%d %b %Y %H:%M:%S"))

        rejected = db.query_one("SELECT COUNT_BIG(*) AS n FROM etl.Reject_Log WHERE run_id = ?",
                                [int(latest["run_id"])])["n"]
        self.assertEqual(cards["Rejected records"][0], f"{rejected:,}")

        txn = db.query_one("SELECT COUNT_BIG(*) AS n FROM dbo.Fact_Transaction")["n"]
        cases = db.query_one("SELECT COUNT_BIG(*) AS n FROM dbo.Fact_Fraud_Case")["n"]
        self.assertIn(f"{txn:,} transactions", cards["Records in fact tables"][1])
        self.assertIn(f"{cases:,} fraud cases", cards["Records in fact tables"][1])

        wm = db.query_one("SELECT last_key FROM etl.Watermark WHERE source_name = 'BankTransaction'")
        self.assertEqual(cards["Current watermark"][0], f"{wm['last_key']:,}")

    def test_history_lists_every_run(self):
        page = self.get()
        n_runs = db.query_one("SELECT COUNT(*) AS n FROM etl.ETL_Run")["n"]
        self.assertEqual(len(re.findall(r'href="/etl-monitoring\?run_id=\d+"', page)), min(n_runs, 50))

    def test_selected_run_steps_match_load_log(self):
        run = int(db.query_one("SELECT MIN(run_id) AS r FROM etl.ETL_Run")["r"])
        page = self.get(f"?run_id={run}")
        n_steps = db.query_one("SELECT COUNT(*) AS n FROM etl.Load_Log WHERE run_id = ?", [run])["n"]
        self.assertIn(f"Load steps · run {run}", page)
        self.assertIn(f"Step log ({n_steps} rows)", page)
        figs = plot_traces(page)
        step_chart = [f for f in figs if len(f[0]["x"]) == n_steps]
        self.assertTrue(step_chart, "step timing chart missing")
        total = sum(step_chart[0][0]["y"])
        span = db.query_one("SELECT DATEDIFF(SECOND, r.start_time, MAX(l.log_time)) AS s "
                            "FROM etl.ETL_Run r JOIN etl.Load_Log l ON l.run_id = r.run_id "
                            "WHERE r.run_id = ? GROUP BY r.start_time", [run])["s"]
        self.assertAlmostEqual(total, span, delta=1)   # intervals add up to the logged span

    def test_watermark_table_matches_sql(self):
        page = self.get()
        for row in db.query_df("SELECT source_name, last_key FROM etl.Watermark").itertuples():
            self.assertRegex(page, rf"<td>{row.source_name}</td>\s*<td class=\"num\">{row.last_key:,}</td>")

    def test_page_is_read_only_and_starts_nothing(self):
        before = db.query_df("SELECT (SELECT COUNT(*) FROM etl.ETL_Run) AS runs, "
                             "(SELECT COUNT(*) FROM etl.Load_Log) AS logs, "
                             "(SELECT COUNT(*) FROM etl.Reject_Log) AS rejects, "
                             "(SELECT SUM(last_key) FROM etl.Watermark) AS wm").iloc[0].tolist()
        sent = []
        real_query_df = db.query_df

        def spy(sql, params=None):
            sent.append(sql)
            return real_query_df(sql, params)

        with mock.patch.object(db, "query_df", side_effect=spy):
            self.get()
            self.get("?run_id=1")
        self.assertTrue(sent)
        for sql in sent:
            db._assert_read_only(sql)                       # raises on any write
            self.assertNotRegex(sql, r"(?i)\busp_\w+")         # never calls the ETL procedures
        after = db.query_df("SELECT (SELECT COUNT(*) FROM etl.ETL_Run) AS runs, "
                            "(SELECT COUNT(*) FROM etl.Load_Log) AS logs, "
                            "(SELECT COUNT(*) FROM etl.Reject_Log) AS rejects, "
                            "(SELECT SUM(last_key) FROM etl.Watermark) AS wm").iloc[0].tolist()
        self.assertEqual(before, after)

    def test_navigation(self):
        page = self.get()
        self.assertRegex(page, r'href="/etl-monitoring"[^>]*aria-current="page"')
        self.assertIn('href="/etl-monitoring"', self.client.get("/dashboard").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
