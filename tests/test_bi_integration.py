"""Tests for the BI Tools page (/bi) and the SSAS connection-file route.

Run from the project folder:
    python -m unittest -v tests.test_bi_integration

These tests need no database and no BI server: the page only reads settings
from the environment and never contacts SSAS or Power BI.
"""
import html as html_lib
import os
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402
import bi  # noqa: E402
import db  # noqa: E402

FULL_ENV = {
    "SSAS_SERVER": "olap.example",
    "SSAS_DATABASE": "BankFraud_OLAP",
    "SSAS_CUBES": "Cube_Fraud_Case_Analysis,DSV_BankFraud 1",
    "POWERBI_WORKSPACE_URL": "https://app.powerbi.com/groups/abc/list",
    "POWERBI_DASHBOARD_1_NAME": "Bank Fraud Dashboard",
    "POWERBI_DASHBOARD_1_URL": "https://app.powerbi.com/groups/abc/reports/def",
    "POWERBI_DASHBOARD_1_DESCRIPTION": "Executive fraud overview",
}


def client_for(env):
    """A test client whose BI links come from env instead of the real environment."""
    application = app_module.create_app()
    application.config.update(TESTING=True, BI_LINKS=bi.load_bi_links(env))
    return application.test_client()


def external_links(page):
    return re.findall(r'<a class="btn btn-ghost btn-sm" href="([^"]*)" target="_blank" '
                      r'rel="noopener noreferrer"', page)


class UrlValidationTests(unittest.TestCase):
    def test_accepts_http_and_https(self):
        for url in ("http://localhost/Reports", "https://app.powerbi.com/groups/x/list",
                    "  http://host:8080/ReportServer?/a/b&rs:Command=Render  "):
            self.assertEqual(bi.clean_url(url), (url.strip(), None), url)

    def test_empty_is_missing(self):
        for value in (None, "", "   "):
            self.assertEqual(bi.clean_url(value), (None, bi.MISSING))

    def test_rejects_other_schemes_and_malformed_values(self):
        for value in ("javascript:alert(1)", "JAVASCRIPT:alert(1)", "data:text/html,x",
                      "file:///C:/x.pbix", "ftp://host/x", "http://", "localhost/Reports",
                      "http://host/a b", "http://host/\nx"):
            self.assertEqual(bi.clean_url(value), (None, bi.INVALID), value)


class SettingsTests(unittest.TestCase):
    def test_numbered_links_sorted_with_gaps_and_defaults(self):
        links = bi.numbered_links({
            "POWERBI_DASHBOARD_10_URL": "http://h/ten",
            "POWERBI_DASHBOARD_2_NAME": "Two",
            "POWERBI_DASHBOARD_2_DESCRIPTION": " desc ",
            "POWERBI_DASHBOARD_3_DESCRIPTION": "description alone does not create an entry",
            "POWERBI_DASHBOARD_4_NAME": "   ",
            "POWERBI_DASHBOARDX_1_URL": "http://h/other-prefix",
        }, "POWERBI_DASHBOARD", "Dashboard")
        self.assertEqual([(l.name, l.url, l.problem, l.env_key, l.description) for l in links], [
            ("Two", None, bi.MISSING, "POWERBI_DASHBOARD_2_URL", "desc"),
            ("Dashboard 10", "http://h/ten", None, "POWERBI_DASHBOARD_10_URL", ""),
        ])

    def test_nothing_set_is_not_configured(self):
        services = bi.load_bi_links({})
        self.assertEqual(list(services), ["ssas", "powerbi"])
        for service in services.values():
            self.assertEqual(service.status, "not_configured", service.key)
            self.assertEqual(service.configured_count, 0)

    def test_everything_set_is_configured(self):
        for service in bi.load_bi_links(FULL_ENV).values():
            self.assertEqual(service.status, "configured", service.key)

    def test_partial_and_invalid(self):
        services = bi.load_bi_links({
            "POWERBI_WORKSPACE_URL": "https://app.powerbi.com/x",
            "POWERBI_DASHBOARD_1_URL": "javascript:alert(1)",
            "SSAS_SERVER": "localhost",
        })
        self.assertEqual(services["powerbi"].status, "partial")
        self.assertEqual(services["powerbi"].problem_count, 1)
        self.assertEqual(services["ssas"].status, "not_configured")  # server alone cannot connect

    def test_ssas_rejects_values_that_alter_the_connection_string(self):
        ssas = bi.ssas_settings({"SSAS_SERVER": "localhost;Password=x",
                                 "SSAS_DATABASE": 'Bank"Fraud', "SSAS_CUBES": " A , B ,A,, "})
        self.assertEqual((ssas["server"], ssas["server_problem"]), (None, bi.INVALID))
        self.assertEqual((ssas["database"], ssas["database_problem"]), (None, bi.INVALID))
        self.assertFalse(ssas["connectable"])
        self.assertEqual(ssas["cubes"], ["A", "B"])
        self.assertEqual(bi.load_bi_links({"SSAS_SERVER": "a;b", "SSAS_DATABASE": "d",
                                           "SSAS_CUBES": "c"})["ssas"].status, "partial")

    def test_odc_document(self):
        doc = bi.odc_document("localhost", "BankFraud_OLAP", "Sales & <Risk>")
        self.assertIn("<odc:ConnectionString>Provider=MSOLAP;Integrated Security=SSPI;"
                      "Persist Security Info=True;Data Source=localhost;"
                      "Initial Catalog=BankFraud_OLAP</odc:ConnectionString>", doc)
        self.assertIn("<odc:CommandType>Cube</odc:CommandType>", doc)
        self.assertIn("<odc:CommandText>Sales &amp; &lt;Risk&gt;</odc:CommandText>", doc)
        self.assertNotIn("<Risk>", doc)
        self.assertNotRegex(doc.lower(), r"password|pwd=|user id")
        with self.assertRaises(ValueError):
            bi.odc_document("localhost;User ID=x", "db", "cube")
        self.assertEqual(bi.odc_filename("BankFraud_OLAP", "DSV_BankFraud 1"),
                         "BankFraud_OLAP_DSV_BankFraud_1.odc")
        self.assertEqual(bi.odc_filename("../..", "\\"), "cube.odc")


class PageTests(unittest.TestCase):
    def test_nothing_configured_shows_clear_messages(self):
        resp = client_for({}).get("/bi")
        self.assertEqual(resp.status_code, 200)
        page = resp.get_data(as_text=True)
        for what in ("SSAS is not configured.",
                     "Power BI is not configured."):
            self.assertIn(what, html_lib.unescape(re.sub(r"<[^>]+>", "", page)))
        for hint in ("SSAS_SERVER", "SSAS_CUBES",
                     "POWERBI_WORKSPACE_URL", "POWERBI_DASHBOARD_1_URL"):
            self.assertIn(hint, page)
        self.assertEqual(external_links(page), [])
        self.assertNotIn("/bi/ssas/", page)
        self.assertEqual(page.count(">Not configured</span>"), 4)  # summary card + section, per tool

    def test_configured_links_open_in_a_new_tab(self):
        page = client_for(FULL_ENV).get("/bi").get_data(as_text=True)
        self.assertEqual(external_links(page), [
            FULL_ENV["POWERBI_WORKSPACE_URL"], FULL_ENV["POWERBI_DASHBOARD_1_URL"]])
        for text in ("Bank Fraud Dashboard", "Executive fraud overview",
                     "olap.example", "BankFraud_OLAP", "app.powerbi.com"):
            self.assertIn(text, page)
        self.assertIn('href="/bi/ssas/Cube_Fraud_Case_Analysis.odc"', page)
        self.assertIn('href="/bi/ssas/DSV_BankFraud%201.odc"', page)
        self.assertNotIn("Not configured", page)
        self.assertEqual(page.count(">Configured</span>"), 4)  # summary card + section, per tool

    def test_missing_and_invalid_urls_are_explained_not_linked(self):
        page = client_for({
            "POWERBI_WORKSPACE_URL": "http://h/workspace",
            "POWERBI_DASHBOARD_1_NAME": "Bank Fraud Dashboard",
            "POWERBI_DASHBOARD_2_NAME": "Unsafe",
            "POWERBI_DASHBOARD_2_URL": "javascript:alert(1)",
        }).get("/bi").get_data(as_text=True)
        self.assertEqual(external_links(page), ["http://h/workspace"])
        self.assertNotIn("javascript:", page)
        self.assertIn("Set <code>POWERBI_DASHBOARD_1_URL</code> in .env", page)
        self.assertIn("<code>POWERBI_DASHBOARD_2_URL</code> must be an http:// or https:// address", page)
        self.assertIn(">Partly configured</span>", page)

    def test_names_are_escaped(self):
        page = client_for({"POWERBI_DASHBOARD_1_NAME": "<script>alert(1)</script>",
                           "POWERBI_DASHBOARD_1_URL": 'https://h/x"onmouseover="alert(1)'}
                          ).get("/bi").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn('"onmouseover="', page)

    def test_page_never_touches_the_database(self):
        with mock.patch.object(db, "get_connection",
                               side_effect=AssertionError("BI page opened a DB connection")):
            resp = client_for(FULL_ENV).get("/bi")
        self.assertEqual(resp.status_code, 200)

    def test_security_headers(self):
        resp = client_for({}).get("/bi")
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp.headers["X-Frame-Options"], "DENY")
        self.assertEqual(resp.headers["Referrer-Policy"], "no-referrer")

    def test_navigation(self):
        client = client_for({})
        page = client.get("/bi").get_data(as_text=True)
        self.assertRegex(page, r'<a href="/bi"\s+class="nav-link active"\s+aria-current="page">BI Tools</a>')
        self.assertIn("Business Intelligence", page)
        self.assertIn('href="/bi"', client.get("/").get_data(as_text=True))


class OdcRouteTests(unittest.TestCase):
    def test_download(self):
        resp = client_for(FULL_ENV).get("/bi/ssas/DSV_BankFraud%201.odc")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "text/x-ms-odc")
        self.assertEqual(resp.headers["Content-Disposition"],
                         'attachment; filename="BankFraud_OLAP_DSV_BankFraud_1.odc"')
        body = resp.get_data(as_text=True)
        self.assertIn("Data Source=olap.example;Initial Catalog=BankFraud_OLAP", body)
        self.assertIn("<odc:CommandText>DSV_BankFraud 1</odc:CommandText>", body)

    def test_unlisted_cube_is_404(self):
        self.assertEqual(client_for(FULL_ENV).get("/bi/ssas/Other.odc").status_code, 404)

    def test_not_connectable_is_404(self):
        env = dict(FULL_ENV, SSAS_DATABASE="")
        self.assertEqual(client_for(env).get("/bi/ssas/Cube_Fraud_Case_Analysis.odc").status_code, 404)
        page = client_for(env).get("/bi").get_data(as_text=True)
        self.assertNotIn("/bi/ssas/", page)
        self.assertIn("Needs <code>SSAS_SERVER</code> and <code>SSAS_DATABASE</code>", page)


if __name__ == "__main__":
    unittest.main()
