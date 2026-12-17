# Bank Fraud Intelligence Portal

A Flask web portal for analysing fraud data in the `BankFraudDW` SQL Server data warehouse.
Flask handles routing, backend logic, page rendering and forms. Pandas processes the data,
and Plotly draws the charts.

## Project structure

```
bank_fraud_portal/
    app.py            Flask app: routes, error handlers
    config.py         Settings read from .env
    db.py             SQL Server connection (pyodbc) -> pandas DataFrames
    analysis.py       Pandas data-processing helpers
    charts.py         Plotly chart builders (black-and-white theme)
    bi.py             Links to SSAS and Power BI, read from .env
    requirements.txt
    .env.example      Template for your .env file
    templates/        Jinja templates (base layout, pages, macros, error pages)
    static/css/       Stylesheet
```

## Prerequisites

- Python 3.10 or later
- SQL Server with the `BankFraudDW` database
- Microsoft ODBC Driver 17 or 18 for SQL Server

## Setup (Windows, PowerShell)

```powershell
cd path\to\bank_fraud_portal
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Edit `.env` if your SQL Server is not `localhost` or you use a SQL login instead of
Windows authentication (`DB_TRUSTED_CONNECTION=false`, then set `DB_USER` and `DB_PASSWORD`).

## Run

```powershell
python app.py
```

Open http://127.0.0.1:5000 in a browser.

The portal still starts if the database is unreachable: the data pages then show a
"could not connect" message with a **Try again** link (HTTP 503), and the BI Tools page
works without a database.

## Test the database connection

With the virtual environment active, from the project folder:

| How            | Command / URL                          | Shows                                           |
|----------------|----------------------------------------|-------------------------------------------------|
| CLI            | `flask --app app db-check`             | Server, login, latency, 15/15 tables, OK/FAILED |
| Browser / JSON | http://127.0.0.1:5000/health/db        | Same report as JSON (HTTP 200 or 503)           |
| Test suite     | `python -m unittest -v`                | Unit tests + read-only integration tests        |

Integration tests skip automatically when SQL Server is unreachable.

## Read-only database access

`db.py` never changes warehouse data:

1. Only a single `SELECT` / `WITH ... SELECT` statement is accepted. Write, DDL and
   `EXEC` keywords are rejected before anything is sent to the server.
2. Every connection runs in a transaction that is always rolled back.
3. All values are `?` parameters. Table and column names come only from fixed whitelists.

For protection on the server too, create a `db_datareader`-only login with
`sql/create_readonly_login.sql` and set `DB_TRUSTED_CONNECTION=false` in `.env`.

## Analysis layer (analysis.py)

SQL Server does the `GROUP BY` and returns only sums and counts. Pandas then derives
the ratios from those sums. Fact rows are never loaded into memory.

```python
import analysis, db
by_month = analysis.transaction_breakdown("year_month", {"year": 2024, "channel": "ATM"})
analysis.summarize_transactions(by_month)          # headline KPIs, as on the dashboard
analysis.transaction_breakdown("channel", {"start_date": "2025-01-01", "end_date": "2025-06-30"})
analysis.transaction_breakdown("merchant", top_n=10, order_by="fraud_transactions")
analysis.fraud_case_breakdown("fraud_type", date_basis="detection")
analysis.dashboard_data({"year": "2025"}, db.get_date_bounds())   # everything the dashboard shows
```

You can group and filter by `year`, `year_month`, `date`, `channel`, `channel_group`,
`transaction_type`, `merchant`, `merchant_category`, `branch`, `branch_region`, `location`,
`location_city`, `location_country` and `location_scope`. Fraud cases can also use
`fraud_type`, `case_status` and `investigation_result`.

**Fraud cases are not fraudulent transactions.** A case is an investigation, and 12,000
of the 72,000 cases are on transactions that are not flagged as fraud. The fraud rate
is always `fraudulent transactions / transactions`.

Validate against SQL Server with `python -m unittest -v tests.test_analysis`, or run
`sql/validation_queries.sql` in SSMS.

## Pages

| URL               | Page            | Status                                        |
|-------------------|-----------------|-----------------------------------------------|
| `/`               | Home            | Done                                          |
| `/dashboard`      | Dashboard       | 5 KPI cards, 4 Plotly charts, year/date/channel filters |
| `/fraud-analysis` | Fraud Analysis | 3 KPI cards, 5 Plotly charts on fraud cases; date range (transaction or detection date), fraud type, location filters |
| `/trends`         | Trends          | 5 Plotly time series (volume, fraudulent transactions, fraud rate, fraud amount, fraud cases); year/date/channel filters; daily, monthly or yearly aggregation (automatic from the date range, or chosen) |
| `/etl-monitoring` | ETL Monitoring  | Read-only view of etl.ETL_Run, Load_Log, Reject_Log and Watermark: latest and last successful run, status, duration, rejects, watermarks, load steps, warehouse row counts |
| `/bi`             | BI Tools        | Configurable links to the SSAS cubes (Excel `.odc` connection files) and Power BI dashboards |

## Trends (/trends)

Two aggregate queries per page view: transactions and fraud cases, both grouped by
the same period in SQL Server. Pandas joins them (keeping periods only one side has)
and recomputes the fraud rate from the summed counts.

- **Automatic aggregation:** daily for ranges under 92 days, monthly up to three
  years, yearly beyond (the full data range is shown per year). Daily, monthly or
  yearly can also be chosen; daily is limited to 366 days.
- **Fraud cases are placed on the date of their transaction** and use the
  transaction's channel, so both series share one time axis and one filter.
- **Validation:** unknown channels, years without data, bad dates and unknown
  aggregations return a 400 page with a message.
- SQL to check the figures: sections 9 and 10 of `sql/validation_queries.sql`.

## BI tools (/bi)

The BI Tools page links to the existing SSAS cubes and Power BI
dashboards; it does not replace them. All URLs come from `.env` (see the
"BI tools" block in `.env.example`); restart the portal after changing them.

- The portal never contacts these servers, so it cannot tell whether they are
  deployed or running. A missing setting is shown as **Not configured** with the
  variable to set; a value that is not an `http://` or `https://` URL is shown as
  **Invalid URL** and is never turned into a link.
- SSAS Multidimensional has no web interface. With `SSAS_SERVER`, `SSAS_DATABASE`
  and `SSAS_CUBES` set, the page offers one Excel connection file (`.odc`) per
  cube at `/bi/ssas/<cube>.odc`. It uses Windows authentication and holds no
  password.
- A Power BI Desktop file (`.pbix`) cannot be opened from a browser: publish it
  to the Power BI service or Power BI Report Server and set its URL.

Unknown URLs show a custom 404 page. Unhandled errors show a 500 page, and database
failures show a 503 page.
