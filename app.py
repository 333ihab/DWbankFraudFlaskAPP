"""Bank Fraud Intelligence Portal - Flask entry point."""
import logging
import math
import os
import time
from functools import lru_cache

import click
import pandas as pd
from flask import Flask, Response, abort, jsonify, render_template, request
from plotly.offline import get_plotlyjs

import analysis
import bi
import charts
import db
from config import Config

NAV_SECTIONS = [
    ("Analytics", [
        ("dashboard", "Dashboard"),
        ("fraud_analysis", "Fraud Analysis"),
        ("trends", "Trends"),
    ]),
    ("Operations", [
        ("etl_monitoring", "ETL Monitoring"),
    ]),
    ("Business Intelligence", [
        ("bi_integration", "BI Tools"),
    ]),
]
NAV_ITEMS = [item for _, items in NAV_SECTIONS for item in items]

# Filter choices and date bounds change only when the ETL runs: cache briefly.
_CACHE_TTL_SECONDS = 600
_cache = {}


def _cached(key, loader):
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < _CACHE_TTL_SECONDS:
        return hit[1]
    value = loader()
    _cache[key] = (now, value)
    return value


@lru_cache(maxsize=1)
def _plotly_js():
    return get_plotlyjs()


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)
    # BI tool links come from environment variables (.env); tests may override.
    app.config.setdefault("BI_LINKS", bi.load_bi_links(os.environ))

    logging.basicConfig(level=logging.DEBUG if app.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    @app.context_processor
    def inject_globals():
        return {"app_name": app.config["APP_NAME"], "nav_items": NAV_ITEMS,
                "nav_sections": NAV_SECTIONS}

    @app.after_request
    def security_headers(resp):
        """Basic hardening; no CSP because Plotly charts render with inline scripts."""
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp

    # ---------- Template number formats ----------
    def _missing(value):
        return value is None or (isinstance(value, float) and math.isnan(value))

    @app.template_filter("num")
    def fmt_num(value):
        return "-" if _missing(value) else f"{value:,.0f}"

    @app.template_filter("money")
    def fmt_money(value):
        return "-" if _missing(value) else f"{value:,.2f}"

    @app.template_filter("pct")
    def fmt_pct(ratio, decimals=2):
        return "-" if _missing(ratio) else f"{ratio * 100:.{decimals}f}%"

    @app.template_filter("compact")
    def fmt_compact(value):
        return charts.compact_number(value)

    @app.template_filter("longdate")
    def fmt_longdate(value):
        return "-" if value is None else value.strftime("%d %b %Y")

    @app.template_filter("datetime")
    def fmt_datetime(value):
        """Timestamps exactly as stored (no time-zone conversion)."""
        if value is None or value is pd.NaT or (not isinstance(value, str) and pd.isna(value)):
            return "-"
        return value.strftime("%d %b %Y %H:%M:%S")

    # ---------- Pages ----------
    @app.route("/")
    def index():
        return render_template("index.html")

    @app.route("/dashboard")
    def dashboard():
        form = {key: request.args.get(key, "").strip()
                for key in ("year", "start_date", "end_date", "channel")}
        context = {"form": form, "data": None, "error": None, "input_error": None,
                   "choices": {"years": [], "channels": []}, "bounds": {}}
        status = 200
        try:
            context["bounds"] = _cached("date_bounds", db.get_date_bounds)
            context["choices"] = _cached("dashboard_choices", lambda: {
                "years": analysis.available_years(context["bounds"]),
                "channels": db.get_distinct_values("channel"),
            })
            data = analysis.dashboard_data(form, context["bounds"])
            context["data"] = data
            if not data["is_empty"]:
                grain = data["grain"]
                series = data["series"]
                context["charts"] = {
                    "volume": charts.time_series_chart(
                        series, "transactions", "transactions", grain),
                    "fraud_count": charts.time_series_chart(
                        series, "fraud_transactions", "fraudulent transactions", grain),
                    "fraud_amount": charts.time_series_chart(
                        series, "fraud_amount", "fraud amount", grain, ",.2f"),
                    "channel": (charts.channel_bar_chart(data["channels"])
                                if not data["channels"].empty else None),
                }
        except analysis.AnalysisInputError as exc:
            context["input_error"] = str(exc)
            status = 400
        except db.DatabaseError as exc:
            app.logger.warning("Dashboard data unavailable: %s", exc)
            context["error"] = str(exc)
            status = 503
        return render_template("dashboard.html", **context), status

    @app.route("/fraud-analysis")
    def fraud_analysis():
        form = {key: request.args.get(key, "").strip()
                for key in ("start_date", "end_date", "fraud_type", "location", "basis")}
        context = {"form": form, "data": None, "error": None, "input_error": None,
                   "choices": {"fraud_types": [], "locations": []}, "bounds": {},
                   "bases": analysis.CASE_DATE_BASES}
        status = 200
        try:
            basis = analysis.case_date_basis(form["basis"])
            form["basis"] = basis
            context["bounds"] = _cached(f"case_bounds_{basis}",
                                        lambda: db.get_fraud_case_date_bounds(basis))
            context["choices"] = _cached("case_choices", lambda: {
                "fraud_types": db.get_distinct_values("fraud_type", fact="cases"),
                "locations": db.get_distinct_values("location", fact="cases"),
            })
            data = analysis.fraud_case_page_data(form, context["bounds"], basis)
            context["data"] = data
            if not data["is_empty"]:
                context["charts"] = {
                    "cases": charts.time_series_chart(
                        data["series"], "cases", "fraud cases", data["grain"]),
                    "by_year": charts.year_bar_chart(data["by_year"]),
                    "fraud_type": charts.case_bar_chart(data["fraud_types"], "fraud_type"),
                    "location": charts.case_bar_chart(data["locations"], "location",
                                                      row_height=26),
                    "merchant": (charts.case_bar_chart(
                        data["merchants"], "merchant", row_height=30,
                        extra_hover=["Category: %{customdata[3]}"],
                        extra_cols=["merchant_category"])
                        if not data["merchants"].empty else None),
                }
        except analysis.AnalysisInputError as exc:
            context["input_error"] = str(exc)
            status = 400
        except db.DatabaseError as exc:
            app.logger.warning("Fraud case data unavailable: %s", exc)
            context["error"] = str(exc)
            status = 503
        return render_template("fraud_analysis.html", **context), status

    @app.route("/trends")
    def trends():
        form = {key: request.args.get(key, "").strip()
                for key in ("year", "start_date", "end_date", "channel", "grain")}
        context = {"form": form, "data": None, "error": None, "input_error": None,
                   "choices": {"years": [], "channels": []}, "bounds": {},
                   "grains": analysis.TREND_GRAINS}
        status = 200
        try:
            context["bounds"] = _cached("date_bounds", db.get_date_bounds)
            context["choices"] = _cached("dashboard_choices", lambda: {
                "years": analysis.available_years(context["bounds"]),
                "channels": db.get_distinct_values("channel"),
            })
            data = analysis.trends_data(form, context["bounds"], context["choices"]["channels"])
            context["data"] = data
            if not data["is_empty"]:
                series, grain = data["series"], data["grain"]
                context["charts"] = {
                    "volume": charts.time_series_chart(
                        series, "transactions", "transactions", grain),
                    "fraud_count": charts.time_series_chart(
                        series, "fraud_transactions", "fraudulent transactions", grain),
                    "fraud_rate": charts.time_series_chart(
                        series, "fraud_rate_pct", "fraud rate", grain, ".2f",
                        value_suffix="%"),
                    "fraud_amount": charts.time_series_chart(
                        series, "fraud_amount", "fraud amount", grain, ",.2f"),
                    "cases": charts.time_series_chart(
                        series, "cases", "fraud cases", grain),
                }
        except analysis.AnalysisInputError as exc:
            context["input_error"] = str(exc)
            status = 400
        except db.DatabaseError as exc:
            app.logger.warning("Trend data unavailable: %s", exc)
            context["error"] = str(exc)
            status = 503
        return render_template("trends.html", **context), status

    @app.route("/etl-monitoring")
    def etl_monitoring():
        """Read-only view of etl.* metadata. This route never starts the ETL."""
        context = {"data": None, "error": None, "input_error": None, "charts": {},
                   "run_id": request.args.get("run_id", "").strip()}
        status = 200
        try:
            run_id = analysis.parse_run_id(context["run_id"])
            data = analysis.etl_monitoring_data(run_id)
            context["data"] = data
            steps, runs = data["steps"], data["runs"]
            if len(steps) >= 3:
                context["charts"]["steps"] = charts.sequence_bar_chart(
                    steps["step_no"], steps["seconds_since_previous"].fillna(0),
                    "since previous log entry",
                    hover_text=[f"Step {n}: {s}" for n, s in zip(steps["step_no"], steps["step_name"])])
            timed = runs.dropna(subset=["duration_seconds"]) if not runs.empty else runs
            if len(timed) >= 3:
                timed = timed.sort_values("run_id")
                context["charts"]["runs"] = charts.sequence_bar_chart(
                    timed["run_id"], timed["duration_seconds"], "run duration",
                    hover_text=[f"Run {r} · {s}" for r, s in zip(timed["run_id"], timed["status"])],
                    highlight=data["selected_run"]["run_id"] if data["selected_run"] else None)
        except analysis.AnalysisInputError as exc:
            context["input_error"] = str(exc)
            status = 400
        except db.DatabaseError as exc:
            app.logger.warning("ETL metadata unavailable: %s", exc)
            context["error"] = str(exc)
            status = 503
        return render_template("etl_monitoring.html", **context), status

    # ---------- BI tools (links only: these routes never contact the BI servers) ----------
    @app.route("/bi")
    def bi_integration():
        services = app.config["BI_LINKS"]
        return render_template("bi_integration.html", services=services,
                               ssas=services["ssas"].extra)

    @app.route("/bi/ssas/<cube>.odc")
    def ssas_odc(cube):
        """Excel connection file for one configured cube (Windows auth, no credentials)."""
        ssas = app.config["BI_LINKS"]["ssas"].extra
        if not ssas["connectable"] or cube not in ssas["cubes"]:
            abort(404)
        resp = Response(bi.odc_document(ssas["server"], ssas["database"], cube),
                        mimetype="text/x-ms-odc")
        resp.headers["Content-Disposition"] = \
            f'attachment; filename="{bi.odc_filename(ssas["database"], cube)}"'
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    # ---------- Database connectivity check ----------
    @app.route("/health/db")
    def health_db():
        report = db.check_connection()
        return jsonify(report), (200 if report["ok"] else 503)

    @app.cli.command("db-check")
    def db_check_command():
        """Verify SQL Server connectivity and the expected warehouse tables."""
        report = db.check_connection()
        click.echo(f"Server      : {report['server']}")
        click.echo(f"Database    : {report['database']}")
        click.echo(f"Driver      : {report['driver']}")
        click.echo(f"Auth        : {report['auth']}")
        if report.get("login"):
            click.echo(f"Login       : {report['login']}")
            click.echo(f"Version     : {report['version']}")
            click.echo(f"Latency     : {report['latency_ms']} ms")
            found = report["expected_tables"] - len(report["missing_tables"])
            click.echo(f"Tables      : {found}/{report['expected_tables']} expected tables found")
            click.echo(f"Read-only   : {report['read_only_guard']}")
            if report["login_can_write"]:
                click.echo("Note        : this login has write permissions in the database; "
                           "the portal still blocks writes, but a db_datareader-only login "
                           "is safer (sql/create_readonly_login.sql).")
        if report["ok"]:
            click.secho("RESULT      : OK", fg="green", bold=True)
        else:
            click.secho(f"RESULT      : FAILED - {report.get('error')}", fg="red", bold=True)
            raise SystemExit(1)

    # Serve plotly.js from the installed package so charts work offline.
    @app.route("/vendor/plotly.min.js")
    def plotly_js():
        resp = Response(_plotly_js(), mimetype="application/javascript")
        resp.cache_control.max_age = 86400
        return resp

    # ---------- Error handling ----------
    @app.errorhandler(404)
    def not_found(error):
        return render_template("errors/404.html"), 404

    @app.errorhandler(500)
    def server_error(error):
        app.logger.exception("Unhandled server error")
        return render_template("errors/500.html"), 500

    @app.errorhandler(db.DatabaseError)
    def database_error(error):
        return render_template("errors/500.html", message=str(error)), 503

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=app.config["DEBUG"])
