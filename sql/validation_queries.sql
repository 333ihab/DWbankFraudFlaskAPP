/*
  Validation queries for the portal's analysis layer (analysis.py).
  Read-only. Run in SSMS against BankFraudDW and compare with:

      python -c "import analysis as a; print(a.summarize_transactions(a.transaction_breakdown('year')))"
      python -c "import analysis as a; print(a.summarize_cases(a.fraud_case_breakdown('year')))"
      python -c "import analysis; print(analysis.transaction_breakdown('channel'))"

  or open the Dashboard / Fraud Analysis pages: the KPI notes show exact values.

  Values observed on 2026-12-16 are noted in comments.
*/
USE BankFraudDW;

-- 1. Headline transaction KPIs
--    3,000,000 transactions | 60,000 fraudulent | fraud rate 2.00 %
SELECT SUM(CAST(transaction_count AS bigint))            AS total_transactions,
       SUM(CAST(fraudulent_transaction_count AS bigint)) AS fraud_transactions,
       CAST(SUM(CAST(fraudulent_transaction_count AS bigint)) * 100.0
            / NULLIF(SUM(CAST(transaction_count AS bigint)), 0) AS decimal(9,4)) AS fraud_rate_pct,
       SUM(amount)                                       AS total_amount,
       SUM(CASE WHEN is_fraud = 1 THEN amount ELSE 0 END) AS fraud_amount
FROM dbo.Fact_Transaction;

-- 2. Fraud case KPIs: 72,000 cases | avg 23.0 days to detection
SELECT SUM(CAST(case_count AS bigint))           AS fraud_cases,
       AVG(CAST(days_to_detection AS float))     AS avg_days_to_detection
FROM dbo.Fact_Fraud_Case;

-- 3. Why fraud cases <> fraudulent transactions:
--    cases are investigations; 12,000 are on transactions with is_fraud = 0
SELECT t.is_fraud, p.investigation_result, COUNT(*) AS cases
FROM dbo.Fact_Fraud_Case f
JOIN dbo.Fact_Transaction t        ON t.transaction_id = f.transaction_id
JOIN dbo.Dim_Fraud_Case_Profile p  ON p.fraud_profile_key = f.fraud_profile_key
GROUP BY t.is_fraud, p.investigation_result
ORDER BY t.is_fraud, p.investigation_result;

-- 4. Data-quality checks behind the calculations (all should return 0)
SELECT SUM(CASE WHEN transaction_count <> 1 THEN 1 ELSE 0 END)                        AS txn_count_not_1,
       SUM(CASE WHEN CAST(is_fraud AS int) <> fraudulent_transaction_count THEN 1 ELSE 0 END) AS fraud_flag_mismatch,
       SUM(CASE WHEN amount <= 0 THEN 1 ELSE 0 END)                                   AS non_positive_amount
FROM dbo.Fact_Transaction;

SELECT SUM(CASE WHEN case_count <> 1 THEN 1 ELSE 0 END)           AS case_count_not_1,
       SUM(CASE WHEN days_to_detection < 0 THEN 1 ELSE 0 END)     AS negative_days,
       SUM(CASE WHEN detection_date_key < transaction_date_key THEN 1 ELSE 0 END) AS detected_before_txn
FROM dbo.Fact_Fraud_Case;

-- 5. Fraud rate by year  ->  analysis.transaction_breakdown('year')
SELECT d.year,
       SUM(CAST(f.transaction_count AS bigint))            AS transactions,
       SUM(CAST(f.fraudulent_transaction_count AS bigint)) AS fraud_transactions,
       SUM(CAST(f.fraudulent_transaction_count AS bigint)) * 1.0
         / NULLIF(SUM(CAST(f.transaction_count AS bigint)), 0) AS fraud_rate
FROM dbo.Fact_Transaction f
JOIN dbo.Dim_Date d ON d.date_key = f.date_key
GROUP BY d.year ORDER BY d.year;

-- 6. Fraud by channel, filtered  ->  analysis.transaction_breakdown('channel', {'year': 2024})
SELECT ch.channel_name AS channel,
       SUM(CAST(f.transaction_count AS bigint))            AS transactions,
       SUM(CAST(f.fraudulent_transaction_count AS bigint)) AS fraud_transactions,
       SUM(CASE WHEN f.is_fraud = 1 THEN f.amount ELSE 0 END) AS fraud_amount
FROM dbo.Fact_Transaction f
JOIN dbo.Dim_Date d     ON d.date_key = f.date_key
JOIN dbo.Dim_Channel ch ON ch.channel_key = f.channel_key
WHERE d.year = 2024
GROUP BY ch.channel_name ORDER BY ch.channel_name;

-- 7. Top 10 merchants by fraudulent transactions
--    -> analysis.transaction_breakdown('merchant', top_n=10, order_by='fraud_transactions')
--    Note: merchant_key -1 = 'No merchant' (e.g. withdrawals, transfers)
SELECT TOP 10 m.merchant_name AS merchant,
       SUM(CAST(f.fraudulent_transaction_count AS bigint)) AS fraud_transactions
FROM dbo.Fact_Transaction f
JOIN dbo.Dim_Merchant m ON m.merchant_key = f.merchant_key
GROUP BY m.merchant_name
ORDER BY fraud_transactions DESC, m.merchant_name;

-- 8. Fraud cases by type  ->  analysis.fraud_case_breakdown('fraud_type')
SELECT p.fraud_type, COUNT(*) AS cases, AVG(CAST(f.days_to_detection AS float)) AS avg_days
FROM dbo.Fact_Fraud_Case f
JOIN dbo.Dim_Fraud_Case_Profile p ON p.fraud_profile_key = f.fraud_profile_key
GROUP BY p.fraud_type ORDER BY p.fraud_type;

-- 9. Trends page (/trends): transactions and fraud cases per period, side by side.
--    Fraud cases are placed on the date of their TRANSACTION (transaction_date_key)
--    so both series share one time axis. FULL OUTER JOIN keeps periods that only
--    one fact has. Fraud rate = fraudulent transactions / transactions per period.
--    No filters + automatic aggregation -> yearly (range > 3 years):
--      compare with /trends (every value is also in the "Trend data" table).
--    Observed 2026-12-16 (year | transactions | fraudulent | rate % | fraud amount | cases):
--      2023 | 799,975 | 16,000 | 2.0001 | 16,311,840.00 | 19,265
--      2024 | 801,952 | 16,046 | 2.0009 | 16,367,319.00 | 19,214
--      2025 | 799,930 | 15,995 | 1.9995 | 16,301,277.50 | 19,253
--      2026 | 598,143 | 11,959 | 1.9994 | 12,204,563.50 | 14,268  (data ends 30 Sep 2026)
WITH t AS (
    SELECT d.year,
           SUM(CAST(f.transaction_count AS bigint))            AS transactions,
           SUM(CAST(f.fraudulent_transaction_count AS bigint)) AS fraud_transactions,
           SUM(CASE WHEN f.is_fraud = 1 THEN f.amount ELSE 0 END) AS fraud_amount
    FROM dbo.Fact_Transaction f
    JOIN dbo.Dim_Date d ON d.date_key = f.date_key
    GROUP BY d.year),
c AS (
    SELECT d.year, SUM(CAST(f.case_count AS bigint)) AS fraud_cases
    FROM dbo.Fact_Fraud_Case f
    JOIN dbo.Dim_Date d ON d.date_key = f.transaction_date_key
    GROUP BY d.year)
SELECT COALESCE(t.year, c.year)                    AS year,
       ISNULL(t.transactions, 0)                   AS transactions,
       ISNULL(t.fraud_transactions, 0)             AS fraud_transactions,
       CAST(ISNULL(t.fraud_transactions, 0) * 100.0 / NULLIF(t.transactions, 0)
            AS decimal(9, 4))                      AS fraud_rate_pct,
       ISNULL(t.fraud_amount, 0)                   AS fraud_amount,
       ISNULL(c.fraud_cases, 0)                    AS fraud_cases
FROM t FULL OUTER JOIN c ON c.year = t.year
ORDER BY year;

-- 10. Trends with filters: year 2024, channel ATM -> monthly (12 rows)
--     compare with /trends?year=2024&channel=ATM
--     Both facts are filtered on the same channel (the channel of the transaction).
--     Observed: 2024-01 | 11,325 | 453 | 4.0000 | 448,193.50 | 507 ...
WITH t AS (
    SELECT d.year_month,
           SUM(CAST(f.transaction_count AS bigint))            AS transactions,
           SUM(CAST(f.fraudulent_transaction_count AS bigint)) AS fraud_transactions,
           SUM(CASE WHEN f.is_fraud = 1 THEN f.amount ELSE 0 END) AS fraud_amount
    FROM dbo.Fact_Transaction f
    JOIN dbo.Dim_Date d     ON d.date_key = f.date_key
    JOIN dbo.Dim_Channel ch ON ch.channel_key = f.channel_key
    WHERE d.year = 2024 AND ch.channel_name = 'ATM'
    GROUP BY d.year_month),
c AS (
    SELECT d.year_month, SUM(CAST(f.case_count AS bigint)) AS fraud_cases
    FROM dbo.Fact_Fraud_Case f
    JOIN dbo.Dim_Date d     ON d.date_key = f.transaction_date_key
    JOIN dbo.Dim_Channel ch ON ch.channel_key = f.channel_key
    WHERE d.year = 2024 AND ch.channel_name = 'ATM'
    GROUP BY d.year_month)
SELECT COALESCE(t.year_month, c.year_month)        AS year_month,
       ISNULL(t.transactions, 0)                   AS transactions,
       ISNULL(t.fraud_transactions, 0)             AS fraud_transactions,
       CAST(ISNULL(t.fraud_transactions, 0) * 100.0 / NULLIF(t.transactions, 0)
            AS decimal(9, 4))                      AS fraud_rate_pct,
       ISNULL(t.fraud_amount, 0)                   AS fraud_amount,
       ISNULL(c.fraud_cases, 0)                    AS fraud_cases
FROM t FULL OUTER JOIN c ON c.year_month = t.year_month
ORDER BY year_month;
