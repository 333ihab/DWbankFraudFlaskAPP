"""Read-only SQL Server access for the BankFraudDW warehouse.

Layers of protection
--------------------
1. Every statement passes through `_assert_read_only`, which only allows a
   single SELECT (or WITH ... SELECT) and rejects any write/DDL keyword.
2. Every connection runs with autocommit off and is ALWAYS rolled back, so
   nothing can be persisted even if a write slipped through.
3. For full protection at the server, connect with a login that only has
   db_datareader (see sql/create_readonly_login.sql).

All values are passed as ? parameters. Identifiers (table / column names)
are never taken from user input: they come from fixed whitelists below.

Schema notes (verified against BankFraudDW, 2026-12-16)
-------------------------------------------------------
- Star schema in `dbo`; ETL metadata in the `etl` schema (etl.ETL_Run, ...).
- Dim_Date.date_key is yyyymmdd; facts join to it through date keys.
- Fact_Transaction: amount, transaction_count, is_fraud,
  fraudulent_transaction_count.
- Fact_Fraud_Case: transaction_date_key and detection_date_key (both ->
  Dim_Date), fraud_profile_key -> Dim_Fraud_Case_Profile, transaction_amount,
  case_count, days_to_detection.
"""
import logging
import re
import time
from contextlib import contextmanager
from datetime import date
from decimal import Decimal

import pandas as pd
import pyodbc

from config import Config

log = logging.getLogger(__name__)

# Tables the portal relies on (schema, table).
EXPECTED_TABLES = [
    ("dbo", "Fact_Transaction"), ("dbo", "Fact_Fraud_Case"),
    ("dbo", "Dim_Date"), ("dbo", "Dim_Account"), ("dbo", "Dim_Branch"),
    ("dbo", "Dim_Customer"), ("dbo", "Dim_Location"), ("dbo", "Dim_Merchant"),
    ("dbo", "Dim_Fraud_Case_Profile"), ("dbo", "Dim_Transaction_Type"),
    ("dbo", "Dim_Channel"),
    ("etl", "ETL_Run"), ("etl", "Load_Log"), ("etl", "Reject_Log"),
    ("etl", "Watermark"),
]

MAX_ROWS = 1000


class DatabaseError(Exception):
    """Raised when the database cannot be reached or a query fails."""


class ReadOnlyViolation(DatabaseError):
    """Raised when code tries to run a statement that could change data."""


# --------------------------------------------------------------------------
# Connection handling
# --------------------------------------------------------------------------
def build_connection_string(cfg=Config):
    parts = [
        f"DRIVER={{{cfg.DB_DRIVER}}}",
        f"SERVER={cfg.DB_SERVER}",
        f"DATABASE={cfg.DB_NAME}",
        "ApplicationIntent=ReadOnly",
        f"APP={cfg.APP_NAME}",
    ]
    if cfg.DB_TRUSTED_CONNECTION:
        parts.append("Trusted_Connection=yes")
    else:
        if not cfg.DB_USER or not cfg.DB_PASSWORD:
            raise DatabaseError(
                "DB_USER and DB_PASSWORD must be set in .env when "
                "DB_TRUSTED_CONNECTION=false.")
        parts.append(f"UID={cfg.DB_USER}")
        parts.append(f"PWD={{{cfg.DB_PASSWORD.replace('}', '}}')}}}")
    if cfg.DB_ENCRYPT:
        parts.append("Encrypt=yes")
    if cfg.DB_TRUST_SERVER_CERTIFICATE:
        parts.append("TrustServerCertificate=yes")
    return ";".join(parts) + ";"


def redact(conn_str):
    """Hide the password in a connection string (for logs and screens)."""
    return re.sub(r"PWD=(\{(?:[^}]|\}\})*\}|[^;]*)", "PWD=***", conn_str,
                  flags=re.IGNORECASE)


@contextmanager
def get_connection():
    """Open a read-only session that is always rolled back and closed."""
    try:
        conn = pyodbc.connect(build_connection_string(), autocommit=False,
                              timeout=Config.DB_TIMEOUT)
    except pyodbc.Error as exc:
        log.error("Database connection failed: %s", exc)
        raise DatabaseError(
            f"Could not connect to {Config.DB_NAME} on {Config.DB_SERVER}.") from exc
    conn.timeout = Config.DB_QUERY_TIMEOUT
    try:
        yield conn
    finally:
        try:
            conn.rollback()   # discard anything the session might have changed
        finally:
            conn.close()


# --------------------------------------------------------------------------
# Read-only query execution
# --------------------------------------------------------------------------
_FORBIDDEN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|DROP|ALTER|CREATE|TRUNCATE|EXEC|EXECUTE|"
    r"GRANT|REVOKE|DENY|INTO|BULK|OPENROWSET|OPENQUERY|OPENDATASOURCE|"
    r"BACKUP|RESTORE|DBCC|SHUTDOWN|KILL|RECONFIGURE|USE|SP_\w+|XP_\w+)\b",
    re.IGNORECASE,
)


def _strip_sql(sql):
    """Remove comments and string literals so keywords inside them are ignored."""
    sql = re.sub(r"--[^\n]*", " ", sql)
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    sql = re.sub(r"N?'(?:[^']|'')*'", "''", sql)
    return sql.strip()


def _assert_read_only(sql):
    cleaned = _strip_sql(sql)
    if not re.match(r"^(SELECT|WITH)\b", cleaned, re.IGNORECASE):
        raise ReadOnlyViolation("Only SELECT queries are allowed.")
    if ";" in cleaned.rstrip(";"):
        raise ReadOnlyViolation("Multiple statements are not allowed.")
    match = _FORBIDDEN.search(cleaned)
    if match:
        raise ReadOnlyViolation(f"Keyword '{match.group(0).upper()}' is not allowed.")


def query_df(sql, params=None):
    """Run a read-only SELECT and return the result as a DataFrame.

    Pass every value through `params` (? placeholders); never format values
    into the SQL string.
    """
    _assert_read_only(sql)
    with get_connection() as conn:
        try:
            cursor = conn.cursor()
            cursor.execute(sql, list(params or []))
            columns = [col[0] for col in cursor.description]
            rows = cursor.fetchall()
        except pyodbc.Error as exc:
            log.error("Query failed: %s", exc)
            raise DatabaseError("The database query failed.") from exc
    df = pd.DataFrame.from_records(rows, columns=columns)
    # SQL decimal -> Python Decimal; convert to float so pandas/Plotly can use it.
    for col in df.columns:
        if df[col].dtype == object and df[col].map(lambda v: isinstance(v, Decimal)).any():
            df[col] = df[col].map(lambda v: float(v) if isinstance(v, Decimal) else v)
    return df


def query_one(sql, params=None):
    """Run a query expected to return one row; return it as a dict (or {})."""
    df = query_df(sql, params)
    return {} if df.empty else df.iloc[0].to_dict()


# --------------------------------------------------------------------------
# Connectivity check
# --------------------------------------------------------------------------
def check_connection():
    """Detailed connectivity report used by the CLI command and /health/db."""
    report = {
        "ok": False,
        "server": Config.DB_SERVER,
        "database": Config.DB_NAME,
        "driver": Config.DB_DRIVER,
        "auth": "Windows" if Config.DB_TRUSTED_CONNECTION else "SQL login",
    }
    started = time.perf_counter()
    try:
        info = query_one(
            "SELECT DB_NAME() AS database_name, SUSER_SNAME() AS login_name, "
            "@@VERSION AS version, "
            "IS_MEMBER('db_datareader') AS is_datareader, "
            "IS_MEMBER('db_datawriter') AS is_datawriter, "
            "IS_MEMBER('db_owner') AS is_db_owner")
        tables = query_df(
            "SELECT s.name AS schema_name, t.name AS table_name "
            "FROM sys.tables t JOIN sys.schemas s ON s.schema_id = t.schema_id")
    except DatabaseError as exc:
        report["error"] = str(exc)
        return report

    found = set(zip(tables["schema_name"], tables["table_name"]))
    missing = [f"{s}.{t}" for s, t in EXPECTED_TABLES if (s, t) not in found]
    can_write = bool(info.get("is_datawriter")) or bool(info.get("is_db_owner"))
    report.update({
        "ok": not missing,
        "latency_ms": round((time.perf_counter() - started) * 1000),
        "login": info.get("login_name"),
        "version": str(info.get("version", "")).splitlines()[0],
        "expected_tables": len(EXPECTED_TABLES),
        "missing_tables": missing,
        "login_can_write": can_write,
        "read_only_guard": "SELECT-only filter + rollback on every connection",
    })
    if missing:
        report["error"] = "Missing tables: " + ", ".join(missing)
    return report


# --------------------------------------------------------------------------
# Helpers for building safe filters
# --------------------------------------------------------------------------
def _date_range(column, start_date, end_date, clauses, params):
    """Append BETWEEN-style conditions on a Dim_Date.full_date column."""
    for value, op in ((start_date, ">="), (end_date, "<=")):
        if value is None:
            continue
        if not isinstance(value, date):
            raise ValueError("Dates must be datetime.date objects.")
        clauses.append(f"{column} {op} ?")
        params.append(value)


def _where(clauses):
    return ("WHERE " + " AND ".join(clauses)) if clauses else ""


def _limit(limit):
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 100
    return max(1, min(limit, MAX_ROWS))


# --------------------------------------------------------------------------
# Warehouse date bounds
# --------------------------------------------------------------------------
def get_date_bounds():
    """First and last transaction date in Fact_Transaction."""
    return query_one("""
        SELECT dmin.full_date AS min_date, dmax.full_date AS max_date
        FROM (SELECT MIN(date_key) AS min_key, MAX(date_key) AS max_key
              FROM dbo.Fact_Transaction) k
        JOIN dbo.Dim_Date dmin ON dmin.date_key = k.min_key
        JOIN dbo.Dim_Date dmax ON dmax.date_key = k.max_key
    """)


# --------------------------------------------------------------------------
# Generic aggregate queries (used by analysis.py)
#
# SQL Server does the heavy lifting (GROUP BY over millions of fact rows) and
# returns only ADDITIVE measures (sums and counts). Ratios such as the fraud
# rate or the average days to detection are derived afterwards in pandas from
# these sums, so they stay correct when results are re-aggregated.
#
# Profiled facts (2026-12-16):
#   Fact_Transaction : one row per transaction; transaction_count = 1;
#                      fraudulent_transaction_count = CAST(is_fraud AS int).
#   Fact_Fraud_Case  : one row per investigation case; case_count = 1.
#                      Cases are NOT the same as fraudulent transactions:
#                      some cases are on transactions with is_fraud = 0
#                      (investigation_result 'Not Fraud' / 'Pending').
#   Dim_Merchant -1 = 'No merchant'; Dim_Branch -1 = 'Unknown / not recorded'.
# --------------------------------------------------------------------------
_DIM_JOINS = {
    "ch": "JOIN dbo.Dim_Channel ch ON ch.channel_key = f.channel_key",
    "tt": "JOIN dbo.Dim_Transaction_Type tt ON tt.transaction_type_key = f.transaction_type_key",
    "m": "JOIN dbo.Dim_Merchant m ON m.merchant_key = f.merchant_key",
    "b": "JOIN dbo.Dim_Branch b ON b.branch_key = f.branch_key",
    "l": "JOIN dbo.Dim_Location l ON l.location_key = f.location_key",
    "p": "JOIN dbo.Dim_Fraud_Case_Profile p ON p.fraud_profile_key = f.fraud_profile_key",
}

# field name -> (SQL expression, join alias). Field names double as column aliases.
_COMMON_FIELDS = {
    "year": ("d.year", "d"),
    "year_month": ("d.year_month", "d"),
    "date": ("d.full_date", "d"),
    "channel": ("ch.channel_name", "ch"),
    "channel_group": ("ch.channel_group", "ch"),
    "transaction_type": ("tt.transaction_type", "tt"),
    "merchant": ("m.merchant_name", "m"),
    "merchant_category": ("m.category", "m"),
    "branch": ("b.branch_name", "b"),
    "branch_region": ("b.region", "b"),
    "location": ("CONCAT(l.city, ', ', l.country)", "l"),
    "location_city": ("l.city", "l"),
    "location_country": ("l.country", "l"),
    "location_scope": ("l.scope", "l"),
}

AGG_TRANSACTION_FIELDS = dict(_COMMON_FIELDS)
AGG_FRAUD_CASE_FIELDS = {
    **_COMMON_FIELDS,
    "fraud_type": ("p.fraud_type", "p"),
    "case_status": ("p.case_status", "p"),
    "investigation_result": ("p.investigation_result", "p"),
}

TRANSACTION_MEASURES = {
    "transactions": "SUM(CAST(f.transaction_count AS bigint))",
    "fraud_transactions": "SUM(CAST(f.fraudulent_transaction_count AS bigint))",
    "amount": "SUM(f.amount)",
    "fraud_amount": "SUM(CASE WHEN f.is_fraud = 1 THEN f.amount ELSE 0 END)",
}

FRAUD_CASE_MEASURES = {
    "cases": "SUM(CAST(f.case_count AS bigint))",
    "case_amount": "SUM(f.transaction_amount)",
    "detection_days_total": "SUM(CAST(f.days_to_detection AS bigint))",
    "detection_cases": "COUNT(f.days_to_detection)",
}

_CASE_DATE_COLUMNS = {"transaction": "transaction_date_key",
                      "detection": "detection_date_key"}


def _aggregate(fact_table, date_column, fields, measures, group_by, filters,
               top_n, order_by):
    group_by = list(group_by or [])
    filters = dict(filters or {})
    unknown = [g for g in group_by if g not in fields]
    if unknown:
        raise ValueError(f"Cannot group by {unknown}. Allowed: {', '.join(fields)}")
    if order_by is not None and order_by not in measures:
        raise ValueError(f"Cannot order by '{order_by}'. Allowed: {', '.join(measures)}")

    joins, clauses, params = set(), [], []

    start_date = filters.pop("start_date", None)
    end_date = filters.pop("end_date", None)
    if start_date is not None or end_date is not None:
        joins.add("d")
        _date_range("d.full_date", start_date, end_date, clauses, params)

    for name, value in filters.items():
        if name not in fields:
            raise ValueError(f"Cannot filter by '{name}'. Allowed: {', '.join(fields)}")
        if value is None or value == [] or value == ():
            continue
        expr, alias = fields[name]
        joins.add(alias)
        values = list(value) if isinstance(value, (list, tuple, set)) else [value]
        if len(values) > 500:
            raise ValueError(f"Too many values for filter '{name}'.")
        clauses.append(f"{expr} IN ({', '.join('?' * len(values))})")
        params.extend(values)

    for g in group_by:
        joins.add(fields[g][1])

    join_sql = []
    if "d" in joins:
        join_sql.append(f"JOIN dbo.Dim_Date d ON d.date_key = f.{date_column}")
    join_sql += [_DIM_JOINS[a] for a in sorted(joins - {"d"})]

    select = [f"{fields[g][0]} AS {g}" for g in group_by]
    select += [f"{expr} AS {name}" for name, expr in measures.items()]

    top_sql, top_params = "", []
    if top_n is not None:
        top_sql, top_params = "TOP (?) ", [_limit(top_n)]

    group_sql = order_sql = ""
    if group_by:
        group_sql = "GROUP BY " + ", ".join(fields[g][0] for g in group_by)
        order_parts = [f"{order_by} DESC"] if order_by else []
        order_sql = "ORDER BY " + ", ".join(order_parts + [fields[g][0] for g in group_by])

    sql = (f"SELECT {top_sql}{', '.join(select)} FROM {fact_table} f "
           f"{' '.join(join_sql)} {_where(clauses)} {group_sql} {order_sql}")
    return query_df(sql, top_params + params)


def aggregate_transactions(group_by=None, filters=None, top_n=None, order_by=None):
    """Additive transaction measures, optionally grouped and filtered.

    group_by : list of names from AGG_TRANSACTION_FIELDS (e.g. ["year", "channel"])
    filters  : {"start_date": date, "end_date": date,
                <field>: value or list of values}  e.g. {"year": [2024, 2025]}
    top_n    : return only the first N groups ordered by `order_by` (DESC)
    Returns columns: <group fields>, transactions, fraud_transactions,
                     amount, fraud_amount
    """
    if top_n is not None and order_by is None:
        order_by = "transactions"
    return _aggregate("dbo.Fact_Transaction", "date_key", AGG_TRANSACTION_FIELDS,
                      TRANSACTION_MEASURES, group_by, filters, top_n, order_by)


def aggregate_fraud_cases(group_by=None, filters=None, top_n=None, order_by=None,
                          date_basis="transaction"):
    """Additive fraud-case measures, optionally grouped and filtered.

    date_basis : "transaction" (date of the transaction) or "detection"
                 (date the case was detected) - used for year/date fields.
    Returns columns: <group fields>, cases, case_amount,
                     detection_days_total, detection_cases
    """
    if date_basis not in _CASE_DATE_COLUMNS:
        raise ValueError("date_basis must be 'transaction' or 'detection'.")
    if top_n is not None and order_by is None:
        order_by = "cases"
    return _aggregate("dbo.Fact_Fraud_Case", _CASE_DATE_COLUMNS[date_basis],
                      AGG_FRAUD_CASE_FIELDS, FRAUD_CASE_MEASURES, group_by, filters,
                      top_n, order_by)


def get_fraud_case_date_bounds(date_basis="transaction"):
    """First and last case date, by transaction date or by detection date."""
    if date_basis not in _CASE_DATE_COLUMNS:
        raise ValueError("date_basis must be 'transaction' or 'detection'.")
    column = _CASE_DATE_COLUMNS[date_basis]   # whitelisted identifier
    return query_one(f"""
        SELECT dmin.full_date AS min_date, dmax.full_date AS max_date
        FROM (SELECT MIN({column}) AS min_key, MAX({column}) AS max_key
              FROM dbo.Fact_Fraud_Case) k
        JOIN dbo.Dim_Date dmin ON dmin.date_key = k.min_key
        JOIN dbo.Dim_Date dmax ON dmax.date_key = k.max_key
    """)


def get_distinct_values(field, fact="transactions"):
    """Distinct values of a groupable field, read from the dimension table."""
    fields = AGG_TRANSACTION_FIELDS if fact == "transactions" else AGG_FRAUD_CASE_FIELDS
    if field not in fields or field in ("date",):
        raise ValueError(f"No distinct-value lookup for '{field}'.")
    expr, alias = fields[field]
    table = {
        "d": "dbo.Dim_Date d", "ch": "dbo.Dim_Channel ch",
        "tt": "dbo.Dim_Transaction_Type tt", "m": "dbo.Dim_Merchant m",
        "b": "dbo.Dim_Branch b", "l": "dbo.Dim_Location l",
        "p": "dbo.Dim_Fraud_Case_Profile p",
    }[alias]
    df = query_df(f"SELECT DISTINCT {expr} AS value FROM {table} ORDER BY value")
    return df["value"].tolist()


# --------------------------------------------------------------------------
# ETL metadata
# --------------------------------------------------------------------------
def get_load_log(run_id):
    """Step-level load log for one run, in logged order."""
    return query_df("""
        SELECT log_id, run_id, step_name, rows_inserted, rows_updated,
               rows_rejected, log_time
        FROM etl.Load_Log
        WHERE run_id = ?
        ORDER BY log_id
    """, [int(run_id)])


# --- ETL monitoring (read-only; nothing here starts or changes the ETL) -----
# Profiled 2026-12-16 from the tables and from the etl.usp_* procedure code:
#   etl.ETL_Run     one row per run; status written by etl.usp_Run_ETL
#                   ('Running' on start, then 'Succeeded' or 'Failed').
#   etl.Load_Log    step rows linked to ETL_Run by run_id (no FK constraint).
#                   rows_inserted is the logged @@ROWCOUNT of the step's last
#                   statement, rows_rejected a running total of Reject_Log
#                   rows for the run - neither is a per-step record count.
#   etl.Reject_Log  one row per rejected source record (authoritative).
#   etl.Watermark   last loaded source key per source_name.
ETL_TABLES = ("ETL_Run", "Load_Log", "Reject_Log", "Watermark")

# Which warehouse key a watermark's last_key corresponds to (from the load
# procedures: transaction_id / fraud_case_id are carried from the source).
WATERMARK_TARGETS = {
    "BankTransaction": ("dbo.Fact_Transaction", "transaction_id"),
    "FraudCase": ("dbo.Fact_Fraud_Case", "fraud_case_id"),
}


def get_etl_tables_present():
    """The etl metadata tables that exist and are visible to this login."""
    df = query_df("""
        SELECT TABLE_NAME AS table_name FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_SCHEMA = 'etl' AND TABLE_TYPE = 'BASE TABLE'
    """)
    found = set(df["table_name"])
    return [t for t in ETL_TABLES if t in found]


def get_etl_run_history(limit=50, with_load_log=True, with_reject_log=True):
    """Runs (newest first) with their logged steps and rejected-record counts.

    Load_Log / Reject_Log are joined by run_id; pass False when a table is
    unavailable so the run list still loads.
    """
    load_cols = ("ll.steps_logged, ll.rows_inserted_logged, ll.first_log_time, ll.last_log_time"
                 if with_load_log else
                 "CAST(NULL AS int) AS steps_logged, CAST(NULL AS bigint) AS rows_inserted_logged, "
                 "CAST(NULL AS datetime2) AS first_log_time, CAST(NULL AS datetime2) AS last_log_time")
    load_join = ("""LEFT JOIN (SELECT run_id, COUNT(*) AS steps_logged,
                         SUM(rows_inserted) AS rows_inserted_logged,
                         MIN(log_time) AS first_log_time, MAX(log_time) AS last_log_time
                  FROM etl.Load_Log GROUP BY run_id) ll ON ll.run_id = r.run_id"""
                 if with_load_log else "")
    reject_cols = ("ISNULL(rj.rejected, 0) AS rows_rejected" if with_reject_log
                   else "CAST(NULL AS bigint) AS rows_rejected")
    reject_join = ("""LEFT JOIN (SELECT run_id, COUNT_BIG(*) AS rejected
                    FROM etl.Reject_Log GROUP BY run_id) rj ON rj.run_id = r.run_id"""
                   if with_reject_log else "")
    return query_df(f"""
        SELECT TOP (?) r.run_id, r.status, r.start_time, r.end_time, r.error_message,
               {load_cols}, {reject_cols}
        FROM etl.ETL_Run r
        {load_join}
        {reject_join}
        ORDER BY r.run_id DESC
    """, [_limit(limit)])


def get_latest_run_with_status(status):
    """Newest run with exactly this status ({} if there is none)."""
    return query_one("""
        SELECT TOP (1) run_id, status, start_time, end_time
        FROM etl.ETL_Run WHERE status = ? ORDER BY run_id DESC
    """, [status])


def get_reject_summary(run_id=None):
    """Rejected records grouped by run, source table and reason."""
    clauses, params = [], []
    if run_id is not None:
        clauses.append("run_id = ?")
        params.append(int(run_id))
    return query_df(f"""
        SELECT run_id, source_table, reject_reason, COUNT_BIG(*) AS rejected,
               MIN(rejected_at) AS first_rejected_at, MAX(rejected_at) AS last_rejected_at
        FROM etl.Reject_Log
        {_where(clauses)}
        GROUP BY run_id, source_table, reject_reason
        ORDER BY run_id DESC, rejected DESC
    """, params)


def get_watermark_status():
    """Watermarks with the highest matching key now in the warehouse.

    `used_by` lists the etl procedures whose code reads/updates this
    watermark (from sys.sql_modules); it is None when this login cannot see
    procedure definitions.
    """
    wm = query_df("SELECT source_name, last_key FROM etl.Watermark ORDER BY source_name")
    if wm.empty:
        wm["warehouse_table"] = wm["warehouse_max_key"] = wm["used_by"] = []
        return wm
    maxima, tables = [], []
    for name in wm["source_name"]:
        target = WATERMARK_TARGETS.get(name)
        if target is None:
            maxima.append(None)
            tables.append(None)
            continue
        table, column = target   # whitelisted identifiers
        row = query_one(f"SELECT MAX({column}) AS max_key FROM {table}")
        maxima.append(row["max_key"] if row else None)
        tables.append(f"{table}.{column}")
    wm["warehouse_table"] = tables
    wm["warehouse_max_key"] = maxima

    code = query_df("""
        SELECT OBJECT_SCHEMA_NAME(object_id) + '.' + OBJECT_NAME(object_id) AS proc_name,
               definition
        FROM sys.sql_modules
        WHERE OBJECT_SCHEMA_NAME(object_id) = 'etl' AND definition IS NOT NULL
    """)
    if code.empty:
        wm["used_by"] = None
    else:
        refs = code[code["definition"].str.contains("etl.Watermark", case=False, regex=False)]
        wm["used_by"] = [
            [p for p, d in zip(refs["proc_name"], refs["definition"]) if f"'{name}'" in d]
            for name in wm["source_name"]
        ]
    return wm


def table_row_counts():
    """Row counts for every user table (from metadata, no table scans)."""
    return query_df("""
        SELECT s.name AS schema_name,
               t.name AS table_name,
               SUM(p.rows) AS row_count
        FROM sys.tables t
        JOIN sys.schemas s ON s.schema_id = t.schema_id
        JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id IN (0, 1)
        GROUP BY s.name, t.name
        ORDER BY s.name, t.name
    """)
