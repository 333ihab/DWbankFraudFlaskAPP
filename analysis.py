"""Pandas analysis layer for the Bank Fraud Intelligence Portal.

How the work is split
---------------------
- db.aggregate_transactions / db.aggregate_fraud_cases run GROUP BY in SQL
  Server and return small frames of ADDITIVE measures (sums and counts).
  No fact rows are ever loaded into memory.
- This module cleans those frames (types, missing values), derives ratios
  from the sums, re-aggregates with pandas when needed, and validates user
  input (e.g. query-string filters).

Metric definitions (consistent with the BankFraudDW warehouse)
--------------------------------------------------------------
total_transactions   SUM(Fact_Transaction.transaction_count)
fraud_transactions   SUM(Fact_Transaction.fraudulent_transaction_count)
fraud_rate           fraud_transactions / total_transactions   (0..1)
total_amount         SUM(Fact_Transaction.amount)
fraud_amount         SUM(Fact_Transaction.amount) WHERE is_fraud = 1
fraud_cases          SUM(Fact_Fraud_Case.case_count)
avg_days_to_detection SUM(days_to_detection) / COUNT(days_to_detection)

Fraud cases are investigations, NOT fraudulent transactions: a case can be on
a transaction that is not flagged as fraud (result 'Not Fraud' / 'Pending'),
so fraud_cases and fraud_transactions differ and must never be mixed.
Ratios are always recomputed from summed numerators and denominators, never
averaged, so they stay correct after any regrouping.
"""
from datetime import date, datetime

import numpy as np
import pandas as pd

import db

TRANSACTION_SUMS = ["transactions", "fraud_transactions", "amount", "fraud_amount"]
CASE_SUMS = ["cases", "case_amount", "detection_days_total", "detection_cases"]

FILTER_FIELDS = ("channel", "transaction_type", "merchant", "branch", "location")
CASE_ONLY_FIELDS = ("fraud_type", "case_status", "investigation_result")


class AnalysisInputError(ValueError):
    """Raised for invalid analysis parameters (bad dates, unknown fields ...)."""


# --------------------------------------------------------------------------
# Input validation
# --------------------------------------------------------------------------
def _parse_date(value, name):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise AnalysisInputError(f"{name} must be a date in YYYY-MM-DD format.") from None


def _as_list(value, split_commas=False):
    """Normalise a scalar or list into a list of non-empty values.

    Commas split a string only when asked (years: '2024,2025'). Dimension
    values are never split: locations contain commas ('Rabat, Morocco').
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    elif isinstance(value, str):
        items = value.split(",") if split_commas else [value]
    else:
        items = [value]
    return [v.strip() if isinstance(v, str) else v for v in items
            if v is not None and (not isinstance(v, str) or v.strip())]


def clean_filters(raw=None, allow_case_fields=False):
    """Validate and normalise filters coming from code or a web form.

    Accepts start_date / end_date (date or 'YYYY-MM-DD'), year (int, list or
    '2024,2025') and the dimension fields in FILTER_FIELDS (one string -
    never split, values may contain commas - or a list).
    Empty values are dropped. Raises AnalysisInputError for invalid input.
    """
    raw = dict(raw or {})
    allowed = set(FILTER_FIELDS) | {"start_date", "end_date", "year"}
    if allow_case_fields:
        allowed |= set(CASE_ONLY_FIELDS)
    unknown = set(raw) - allowed
    if unknown:
        raise AnalysisInputError(f"Unknown filter(s): {', '.join(sorted(unknown))}.")

    cleaned = {}
    start = _parse_date(raw.get("start_date"), "start_date")
    end = _parse_date(raw.get("end_date"), "end_date")
    if start and end and start > end:
        raise AnalysisInputError("start_date must be on or before end_date.")
    if start:
        cleaned["start_date"] = start
    if end:
        cleaned["end_date"] = end

    years = []
    for y in _as_list(raw.get("year"), split_commas=True):
        try:
            y = int(y)
        except (TypeError, ValueError):
            raise AnalysisInputError(f"Invalid year: {y!r}.") from None
        if not 1900 <= y <= 2100:
            raise AnalysisInputError(f"Year out of range: {y}.")
        years.append(y)
    if years:
        cleaned["year"] = sorted(set(years))

    for field in allowed - {"start_date", "end_date", "year"}:
        values = [str(v) for v in _as_list(raw.get(field))]
        if values:
            cleaned[field] = values
    return cleaned


# --------------------------------------------------------------------------
# Cleaning and derived metrics (pure pandas - no database)
# --------------------------------------------------------------------------
def _clean_numeric(df, columns):
    """Coerce measure columns to numbers; missing/invalid values become 0."""
    df = df.copy()
    for col in columns:
        if col not in df.columns:
            df[col] = 0
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
        # Negative sums/counts are invalid for these measures.
        df.loc[df[col] < 0, col] = 0
    for col in ("transactions", "fraud_transactions", "cases", "detection_cases",
                "detection_days_total"):
        if col in df.columns:
            df[col] = df[col].round().astype("int64")
    return df


def _clean_labels(df, group_by):
    df = df.copy()
    for col in group_by:
        if col in ("year",):
            df[col] = pd.to_numeric(df[col], errors="coerce").astype("Int64")
        elif col == "date":
            df[col] = pd.to_datetime(df[col], errors="coerce").dt.date
        else:
            df[col] = df[col].fillna("Unknown").astype(str).str.strip()
    return df


def _safe_ratio(numerator, denominator):
    """Element-wise numerator / denominator; NaN where the denominator is 0."""
    num = pd.to_numeric(numerator, errors="coerce")
    den = pd.to_numeric(denominator, errors="coerce")
    with np.errstate(divide="ignore", invalid="ignore"):
        result = num / den.where(den != 0)
    return result


def add_transaction_metrics(df):
    """Derive fraud_rate, fraud_rate_pct, avg_amount and fraud_amount_share."""
    df = _clean_numeric(df, TRANSACTION_SUMS)
    df["fraud_rate"] = _safe_ratio(df["fraud_transactions"], df["transactions"])
    df["fraud_rate_pct"] = df["fraud_rate"] * 100
    df["avg_amount"] = _safe_ratio(df["amount"], df["transactions"])
    df["fraud_amount_share"] = _safe_ratio(df["fraud_amount"], df["amount"])
    return df


def add_case_metrics(df):
    """Derive avg_days_to_detection and avg_case_amount."""
    df = _clean_numeric(df, CASE_SUMS)
    df["avg_days_to_detection"] = _safe_ratio(df["detection_days_total"],
                                              df["detection_cases"])
    df["avg_case_amount"] = _safe_ratio(df["case_amount"], df["cases"])
    return df


def rollup(df, by):
    """Re-aggregate an already aggregated frame with pandas (e.g. month -> year).

    Sums the additive columns and recomputes every ratio from the new sums.
    """
    by = [by] if isinstance(by, str) else list(by)
    sums = [c for c in TRANSACTION_SUMS + CASE_SUMS if c in df.columns]
    if df.empty:
        out = pd.DataFrame(columns=by + sums)
    else:
        out = df.groupby(by, dropna=False, as_index=False)[sums].sum()
    if any(c in out.columns for c in TRANSACTION_SUMS):
        out = add_transaction_metrics(out)
    if any(c in out.columns for c in CASE_SUMS):
        out = add_case_metrics(out)
    return out


def _none_if_nan(value):
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value.item() if hasattr(value, "item") else value


# --------------------------------------------------------------------------
# Public analysis functions (query SQL Server via db.py)
# --------------------------------------------------------------------------
def transaction_breakdown(group_by, filters=None, top_n=None, order_by=None):
    """Transaction metrics grouped by one or more fields.

    group_by : e.g. "channel", ["year", "transaction_type"], "merchant"
    top_n    : keep only the top N groups (ranked in SQL by `order_by`,
               default 'transactions'). Recommended for 'merchant'
               (about 25,000 members).
    """
    group_by = [group_by] if isinstance(group_by, str) else list(group_by)
    filters = clean_filters(filters)
    try:
        df = db.aggregate_transactions(group_by, filters, top_n, order_by)
    except ValueError as exc:
        raise AnalysisInputError(str(exc)) from None
    return add_transaction_metrics(_clean_labels(df, group_by))


def fraud_case_breakdown(group_by, filters=None, top_n=None, order_by=None,
                         date_basis="transaction"):
    """Fraud-case metrics grouped by one or more fields.

    Accepts the transaction fields plus fraud_type, case_status and
    investigation_result. `date_basis` decides whether year/date refer to the
    transaction date or the detection date.
    """
    group_by = [group_by] if isinstance(group_by, str) else list(group_by)
    filters = clean_filters(filters, allow_case_fields=True)
    try:
        df = db.aggregate_fraud_cases(group_by, filters, top_n, order_by, date_basis)
    except ValueError as exc:
        raise AnalysisInputError(str(exc)) from None
    return add_case_metrics(_clean_labels(df, group_by))


# --------------------------------------------------------------------------
# Dashboard
# --------------------------------------------------------------------------
DAILY_MAX_DAYS = 92   # ranges up to ~one quarter are shown per day, longer per month


def available_years(bounds):
    """Years covered by the transaction data, from its first/last date."""
    lo, hi = (bounds or {}).get("min_date"), (bounds or {}).get("max_date")
    if lo is None or hi is None:
        return []
    return list(range(lo.year, hi.year + 1))


def summarize_transactions(df):
    """Headline transaction KPIs from any frame of additive transaction sums.

    Because the inputs are additive, summing a time series gives exactly the
    same totals as an ungrouped query; the fraud rate is recomputed from the
    summed counts.
    """
    df = _clean_numeric(df if df is not None else pd.DataFrame(), TRANSACTION_SUMS)
    total = int(df["transactions"].sum())
    fraud = int(df["fraud_transactions"].sum())
    amount = float(df["amount"].sum())
    fraud_amount = float(df["fraud_amount"].sum())
    rate = fraud / total if total else None
    return {
        "total_transactions": total,
        "fraud_transactions": fraud,
        "fraud_rate": rate,
        "fraud_rate_pct": rate * 100 if rate is not None else None,
        "total_amount": amount,
        "fraud_amount": fraud_amount,
    }


def effective_date_range(filters, bounds):
    """The date window a set of filters actually covers, clipped to the data."""
    lo, hi = bounds.get("min_date"), bounds.get("max_date")
    if lo is None or hi is None:
        return None, None
    start, end = filters.get("start_date", lo), filters.get("end_date", hi)
    if filters.get("year"):
        start = max(start, date(min(filters["year"]), 1, 1))
        end = min(end, date(max(filters["year"]), 12, 31))
    return max(start, lo), min(end, hi)


def choose_time_grain(start, end, yearly_after_days=None):
    """'date' for short ranges, else 'year_month'; 'year' for ranges of at least
    `yearly_after_days` days when that is given (the Trends page)."""
    if start is None or end is None:
        return "year_month"
    days = (end - start).days
    if days < DAILY_MAX_DAYS:
        return "date"
    if yearly_after_days is not None and days >= yearly_after_days:
        return "year"
    return "year_month"


def add_period(df, grain):
    """Add a datetime 'period' column for the time grain and sort by it."""
    if df.empty:
        return df.assign(period=pd.Series(dtype="datetime64[ns]"))
    if grain == "year":
        source = df["year"].astype("Int64").astype(str) + "-01-01"
    elif grain == "year_month":
        source = df["year_month"] + "-01"
    else:
        source = df["date"]
    df = df.assign(period=pd.to_datetime(source, errors="coerce"))
    return df.dropna(subset=["period"]).sort_values("period").reset_index(drop=True)


def _partial_month_note(grain, start, end, bounds):
    """Caveat when the first/last plotted month is only partly covered."""
    if grain != "year_month" or start is None:
        return None
    notes = []
    if start.day != 1:
        notes.append(f"first month starts {start:%d %b %Y}")
    month_end = (pd.Timestamp(end) + pd.offsets.MonthEnd(0)).date()
    if end != month_end:
        notes.append(f"last month ends {end:%d %b %Y}")
    return ("Partial months: " + "; ".join(notes) + ".") if notes else None


def dashboard_data(raw_filters=None, bounds=None):
    """Everything the dashboard page shows, from two aggregate queries.

    raw_filters : dict from the web form (year, start_date, end_date, channel)
    bounds      : {"min_date", "max_date"} of the data (db.get_date_bounds())

    Returns a dict with filters, kpis, series (time grain + frame), channels
    (frame of all channels, ignoring the channel filter so the selection is
    shown in context), and flags for empty data.
    Raises AnalysisInputError for invalid filters and db.DatabaseError if the
    database is unavailable.
    """
    raw_filters = {k: v for k, v in dict(raw_filters or {}).items()
                   if k in ("year", "start_date", "end_date", "channel")}
    filters = clean_filters(raw_filters)
    bounds = bounds or {}
    start, end = effective_date_range(filters, bounds)
    grain = choose_time_grain(start, end)

    series = add_period(transaction_breakdown(grain, filters), grain)

    channel_filters = {k: v for k, v in filters.items() if k != "channel"}
    channels = transaction_breakdown("channel", channel_filters)
    if not channels.empty:
        total_fraud = channels["fraud_transactions"].sum()
        channels["fraud_share"] = _safe_ratio(channels["fraud_transactions"],
                                              pd.Series(total_fraud, index=channels.index))
        channels["selected"] = (channels["channel"].isin(filters.get("channel", []))
                                if filters.get("channel") else True)
        channels = channels.sort_values(["fraud_transactions", "channel"],
                                        ascending=[False, True]).reset_index(drop=True)

    kpis = summarize_transactions(series)
    return {
        "filters": filters,
        "kpis": kpis,
        "grain": grain,
        "series": series,
        "channels": channels,
        "range": (start, end),
        "partial_note": _partial_month_note(grain, start, end, bounds) if not series.empty else None,
        "is_empty": kpis["total_transactions"] == 0,
    }


# --------------------------------------------------------------------------
# Fraud case analysis page
# --------------------------------------------------------------------------
CASE_DATE_BASES = {"transaction": "Transaction date", "detection": "Detection date"}
CASE_PAGE_FIELDS = ("start_date", "end_date", "fraud_type", "location")
NO_MERCHANT = "No merchant"   # Dim_Merchant member -1 (cases not linked to a merchant)
TOP_MERCHANTS = 10


def case_date_basis(value):
    """Validate the date basis of the fraud-case page ('' -> 'transaction')."""
    value = (value or "transaction").strip().lower()
    if value not in CASE_DATE_BASES:
        raise AnalysisInputError("Dates must refer to the transaction or the detection date.")
    return value


def summarize_cases(df):
    """Headline fraud-case KPIs from any frame of additive case sums.

    Summing the time series gives the same totals as an ungrouped query
    (every measure is additive); the average is recomputed from the sums.
    """
    df = _clean_numeric(df if df is not None else pd.DataFrame(), CASE_SUMS)
    cases = int(df["cases"].sum())
    days_total = int(df["detection_days_total"].sum())
    detected = int(df["detection_cases"].sum())
    return {
        "fraud_cases": cases,
        "case_amount": float(df["case_amount"].sum()),
        "avg_days_to_detection": days_total / detected if detected else None,
        "detection_cases": detected,
    }


def _with_share(df, selected_field, selected_values):
    """Add each group's share of cases and a 'selected' flag (for highlighting)."""
    if df.empty:
        return df.assign(case_share=pd.Series(dtype=float), selected=pd.Series(dtype=bool))
    total = df["cases"].sum()
    df = df.assign(case_share=_safe_ratio(df["cases"], pd.Series(total, index=df.index)))
    df["selected"] = df[selected_field].isin(selected_values) if selected_values else True
    return df.sort_values(["cases", selected_field],
                          ascending=[False, True]).reset_index(drop=True)


def _partial_years(years, start, end):
    """Years in the plotted range that are only partly covered."""
    notes = []
    for y in years:
        first, last = date(int(y), 1, 1), date(int(y), 12, 31)
        if start > first and end < last:
            notes.append(f"{y} ({start:%d %b} to {end:%d %b %Y})")
        elif start > first:
            notes.append(f"{y} (from {start:%d %b %Y})")
        elif end < last:
            notes.append(f"{y} (to {end:%d %b %Y})")
    return ("Partial years: " + "; ".join(notes) + ".") if notes else None


def fraud_case_page_data(raw_filters=None, bounds=None, date_basis="transaction"):
    """Everything the Fraud Case Analysis page shows.

    raw_filters : dict from the web form (start_date, end_date, fraud_type, location)
    bounds      : {"min_date", "max_date"} of the case dates for `date_basis`
    date_basis  : 'transaction' or 'detection' - which Fact_Fraud_Case date
                  key (both reference Dim_Date) the date range and the time
                  charts use.

    All measures come from Fact_Fraud_Case (cases, NOT fraudulent
    transactions). SQL Server does the GROUP BY; pandas cleans the frames,
    derives the year totals, shares, averages and the top-merchant list.
    The fraud-type and location breakdowns ignore their own filter so the
    selection is highlighted among all groups instead of shown alone.
    """
    date_basis = case_date_basis(date_basis)
    raw_filters = {k: v for k, v in dict(raw_filters or {}).items() if k in CASE_PAGE_FIELDS}
    filters = clean_filters(raw_filters, allow_case_fields=True)
    bounds = bounds or {}
    start, end = effective_date_range(filters, bounds)
    grain = choose_time_grain(start, end)

    def breakdown(group_by, drop=None, **kwargs):
        scoped = {k: v for k, v in filters.items() if k != drop}
        return fraud_case_breakdown(group_by, scoped, date_basis=date_basis, **kwargs)

    # Cases over time (monthly, or daily for short ranges).
    series = add_period(breakdown(grain), grain)
    kpis = summarize_cases(series)

    # Amount by year: re-aggregated from the series with pandas (no extra query).
    if series.empty:
        by_year = rollup(pd.DataFrame(columns=["year"] + CASE_SUMS), "year")
    else:
        by_year = rollup(series.assign(year=series["period"].dt.year), "year")
        by_year = by_year.sort_values("year").reset_index(drop=True)
    year_note = (_partial_years(by_year["year"], start, end)
                 if start is not None and not by_year.empty else None)

    fraud_types = _with_share(breakdown("fraud_type", drop="fraud_type"),
                              "fraud_type", filters.get("fraud_type"))
    locations = _with_share(breakdown("location", drop="location"),
                            "location", filters.get("location"))

    # Merchants: ranked in SQL; the 'No merchant' member is reported separately.
    merchants = breakdown(["merchant", "merchant_category"],
                          top_n=TOP_MERCHANTS + 1, order_by="cases")
    merchants = merchants[merchants["merchant"] != NO_MERCHANT]
    merchants = _with_share(merchants, "merchant", None).head(TOP_MERCHANTS)
    if not merchants.empty:
        merchants["case_share"] = merchants["cases"] / kpis["fraud_cases"]
    no_merchant_cases = 0
    if kpis["fraud_cases"]:
        nm = fraud_case_breakdown([], dict(filters, merchant=[NO_MERCHANT]),
                                  date_basis=date_basis)
        no_merchant_cases = int(nm["cases"].sum()) if not nm.empty else 0

    return {
        "filters": filters,
        "date_basis": date_basis,
        "kpis": kpis,
        "grain": grain,
        "series": series,
        "by_year": by_year,
        "fraud_types": fraud_types,
        "locations": locations,
        "merchants": merchants,
        "no_merchant_cases": no_merchant_cases,
        "no_merchant_share": (no_merchant_cases / kpis["fraud_cases"]
                              if kpis["fraud_cases"] else None),
        "range": (start, end),
        "partial_note": (_partial_month_note(grain, start, end, bounds)
                         if not series.empty else None),
        "year_note": year_note,
        "is_empty": kpis["fraud_cases"] == 0,
    }


# --------------------------------------------------------------------------
# Trends page
# --------------------------------------------------------------------------
TREND_GRAINS = {"auto": "Automatic", "date": "Daily", "year_month": "Monthly", "year": "Yearly"}
TREND_FIELDS = ("year", "start_date", "end_date", "channel", "grain")
YEARLY_AFTER_DAYS = 3 * 365 + 1   # automatic: ranges over three years are shown per year
DAILY_LIMIT_DAYS = 366            # daily view is limited to about one year of points


def trend_grain(value):
    """Validate the requested aggregation ('' -> 'auto')."""
    value = (value or "auto").strip()
    if value not in TREND_GRAINS:
        raise AnalysisInputError("Aggregation must be automatic, daily, monthly or yearly.")
    return value


def trends_data(raw_filters=None, bounds=None, channels=None):
    """Everything the Trends page shows, from two aggregate queries.

    raw_filters : dict from the web form (year, start_date, end_date, channel, grain)
    bounds      : {"min_date", "max_date"} of Fact_Transaction (db.get_date_bounds())
    channels    : the valid channel names; an unknown channel is an input error

    SQL Server groups Fact_Transaction and Fact_Fraud_Case by the same period
    (cases by the date of their transaction, so both share one time axis).
    Pandas joins the two, keeps periods that only one side has (with zeros)
    and recomputes the fraud rate from the summed counts. Fraudulent
    transactions (is_fraud) and fraud cases (investigations) stay separate.
    """
    raw = {k: v for k, v in dict(raw_filters or {}).items() if k in TREND_FIELDS}
    requested = trend_grain(raw.pop("grain", None))
    filters = clean_filters(raw)
    bounds = bounds or {}

    years = available_years(bounds)
    missing_years = [y for y in filters.get("year", []) if years and y not in years]
    if missing_years:
        raise AnalysisInputError(f"No transactions in {', '.join(map(str, missing_years))}; "
                                 f"data covers {years[0]} to {years[-1]}.")
    if channels is not None:
        unknown = [c for c in filters.get("channel", []) if c not in channels]
        if unknown:
            raise AnalysisInputError(f"Unknown channel: {', '.join(unknown)}.")

    start, end = effective_date_range(filters, bounds)
    if requested == "auto":
        grain = choose_time_grain(start, end, YEARLY_AFTER_DAYS)
    else:
        grain = requested
        if grain == "date" and start is not None and (end - start).days >= DAILY_LIMIT_DAYS:
            raise AnalysisInputError(f"Daily aggregation is limited to {DAILY_LIMIT_DAYS} days; "
                                     "choose a shorter date range or monthly aggregation.")

    txn = transaction_breakdown(grain, filters)
    cases = fraud_case_breakdown(grain, filters, date_basis="transaction")
    merged = txn[[grain] + TRANSACTION_SUMS].merge(cases[[grain] + CASE_SUMS],
                                                    on=grain, how="outer")
    series = add_period(rollup(merged, grain), grain)

    kpis = summarize_transactions(series)
    kpis.update(summarize_cases(series))
    if series.empty or start is None:
        note = None
    elif grain == "year_month":
        note = _partial_month_note(grain, start, end, bounds)
    elif grain == "year":
        note = _partial_years(series["year"], start, end)
    else:
        note = None
    return {
        "filters": filters,
        "requested_grain": requested,
        "grain": grain,
        "series": series,
        "kpis": kpis,
        "range": (start, end),
        "partial_note": note,
        "is_empty": kpis["total_transactions"] == 0 and kpis["fraud_cases"] == 0,
    }


# --------------------------------------------------------------------------
# ETL monitoring page (reads etl.* metadata only - never runs the ETL)
# --------------------------------------------------------------------------
SUCCESS_STATUS = "Succeeded"   # the success value etl.usp_Run_ETL writes
RUN_HISTORY_LIMIT = 50
FACT_TABLES = ("Fact_Transaction", "Fact_Fraud_Case")


def format_duration(seconds):
    """82.0 -> '1 min 22 s'; None/NaN -> None."""
    if seconds is None or pd.isna(seconds):
        return None
    seconds = int(round(float(seconds)))
    if seconds < 0:
        return None
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} h {minutes} min"
    if minutes:
        return f"{minutes} min {secs} s"
    return f"{secs} s"


def _duration_seconds(start, end):
    start = pd.to_datetime(start, errors="coerce")
    end = pd.to_datetime(end, errors="coerce")
    return (end - start).dt.total_seconds() if hasattr(end, "dt") else (end - start).total_seconds()


def parse_run_id(value):
    """Validate the ?run_id= query value ('' -> None)."""
    if value is None or str(value).strip() == "":
        return None
    try:
        run_id = int(str(value).strip())
    except ValueError:
        raise AnalysisInputError("run_id must be a whole number.") from None
    if run_id < 1:
        raise AnalysisInputError("run_id must be positive.")
    return run_id


def _record(row):
    """A DataFrame row as a dict with NaN/NaT -> None (for templates)."""
    return {k: (None if (v is pd.NaT or (not isinstance(v, str) and pd.isna(v))) else v)
            for k, v in row.to_dict().items()}


def _section(errors, name, loader, default=None):
    """Load one page section; a failure is reported for that section only."""
    try:
        return loader()
    except db.DatabaseError as exc:
        errors[name] = str(exc)
        return default


def etl_monitoring_data(run_id=None):
    """Everything the ETL Monitoring page shows, from etl.* metadata.

    Only SELECTs are issued. Values are shown as the ETL logged them; nothing
    is inferred about runs that are not in etl.ETL_Run. Sections whose table
    is missing or unreadable are reported in `missing` / `errors` and the rest
    of the page still loads.
    Raises db.DatabaseError if the database cannot be reached at all and
    AnalysisInputError for an unknown run_id.
    """
    present = db.get_etl_tables_present()      # connection failure -> raises
    missing = [t for t in db.ETL_TABLES if t not in present]
    errors = {}
    data = {"present": present, "missing": missing, "errors": errors,
            "runs": pd.DataFrame(), "latest": None, "last_success": None,
            "selected_run": None, "steps": pd.DataFrame(), "rejects": pd.DataFrame(),
            "rejects_total": None, "watermarks": pd.DataFrame(), "tables": None,
            "fact_rows": None}

    if "ETL_Run" in present:
        runs = _section(errors, "runs", lambda: db.get_etl_run_history(
            RUN_HISTORY_LIMIT, with_load_log="Load_Log" in present,
            with_reject_log="Reject_Log" in present), pd.DataFrame())
        if runs is not None and not runs.empty:
            runs = runs.copy()
            runs["duration_seconds"] = _duration_seconds(runs["start_time"], runs["end_time"])
            runs["duration"] = runs["duration_seconds"].map(format_duration)
            data["runs"] = runs
            data["latest"] = _record(runs.iloc[0])
            success = _section(errors, "last_success",
                               lambda: db.get_latest_run_with_status(SUCCESS_STATUS), {})
            if success:
                success["duration"] = format_duration(
                    _duration_seconds(success["start_time"], success["end_time"]))
            data["last_success"] = {k: _none_if_nan(v) for k, v in success.items()} if success else None

            selected = runs if run_id is None else runs[runs["run_id"] == run_id]
            if selected.empty:
                raise AnalysisInputError(f"Run {run_id} is not among the latest "
                                         f"{RUN_HISTORY_LIMIT} runs in etl.ETL_Run.")
            data["selected_run"] = _record(selected.iloc[0])

    selected = data["selected_run"]
    if selected and "Load_Log" in present:
        steps = _section(errors, "steps",
                         lambda: db.get_load_log(int(selected["run_id"])), pd.DataFrame())
        if steps is not None and not steps.empty:
            steps = steps.sort_values("log_id").reset_index(drop=True)
            log_time = pd.to_datetime(steps["log_time"])
            previous = log_time.shift(1)
            previous.iloc[0] = pd.to_datetime(selected["start_time"])
            steps["step_no"] = range(1, len(steps) + 1)
            steps["seconds_since_previous"] = (log_time - previous).dt.total_seconds()
        data["steps"] = steps if steps is not None else pd.DataFrame()

    if "Reject_Log" in present:
        rejects = _section(errors, "rejects", db.get_reject_summary, pd.DataFrame())
        data["rejects"] = rejects if rejects is not None else pd.DataFrame()
        if "rejects" not in errors:
            data["rejects_total"] = int(_clean_numeric(data["rejects"], ["rejected"])
                                        ["rejected"].sum()) if not data["rejects"].empty else 0

    if "Watermark" in present:
        wm = _section(errors, "watermarks", db.get_watermark_status, pd.DataFrame())
        data["watermarks"] = wm if wm is not None else pd.DataFrame()

    counts = _section(errors, "tables", db.table_row_counts)
    if counts is not None:
        data["tables"] = summarize_tables(counts)
        if data["tables"]["total_tables"]:
            t = data["tables"]["table"]
            facts = t[(t["schema_name"] == "dbo") & t["table_name"].isin(FACT_TABLES)]
            data["fact_rows"] = dict(zip(facts["table_name"], facts["row_count"].astype(int)))
    return data


# --------------------------------------------------------------------------
# Helpers used by the ETL monitoring page
# --------------------------------------------------------------------------
def summarize_tables(df):
    """Split table row counts into dimension, fact and other tables."""
    if df.empty:
        return {"total_tables": 0, "total_rows": 0, "groups": {}}

    def classify(name):
        lower = name.lower()
        if lower.startswith("dim"):
            return "Dimension"
        if lower.startswith("fact"):
            return "Fact"
        return "Other"

    df = df.copy()
    df["row_count"] = pd.to_numeric(df["row_count"], errors="coerce").fillna(0).astype(int)
    df["table_type"] = df["table_name"].map(classify)
    groups = df.groupby("table_type")["row_count"].agg(["count", "sum"]).to_dict("index")
    return {
        "total_tables": int(len(df)),
        "total_rows": int(df["row_count"].sum()),
        "groups": groups,
        "table": df,
    }
