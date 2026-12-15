-- Dashboard 3: Orders & Products — Paid-Order Cohort KPIs
-- Ratios use SUM(numerator)/SUM(denominator), never average of daily ratios.
-- For Metabase, replace the constants in params CTE with:
--   {{date_from}}::date AS date_from,
--   {{date_to}}::date AS date_to,
--   NULLIF({{channel}}, 'all')::text AS channel_filter

WITH params AS (
    SELECT
        '2026-09-01'::date AS date_from,
        '2026-11-30'::date AS date_to,
        NULLIF('all', 'all')::text AS channel_filter
)
SELECT
    COALESCE(SUM(c.paid_orders), 0)::BIGINT AS cohort_paid_orders,
    COALESCE(SUM(c.refunded_orders), 0)::BIGINT AS refunded_orders,
    ROUND(COALESCE(SUM(c.merchandise_sales_cents), 0) / 100.0, 2) AS cohort_merchandise_sales_usd,
    ROUND(COALESCE(SUM(c.known_refunds_cents), 0) / 100.0, 2) AS cohort_known_refunds_usd,
    ROUND(COALESCE(SUM(c.cohort_net_sales_cents), 0) / 100.0, 2) AS cohort_net_sales_usd,
    CASE
        WHEN SUM(c.paid_orders) > 0
        THEN ROUND((SUM(c.merchandise_sales_cents)::NUMERIC / SUM(c.paid_orders)) / 100.0, 2)
        ELSE NULL
    END AS pre_refund_aov_usd,
    CASE
        WHEN SUM(c.paid_orders) > 0
        THEN ROUND((SUM(c.cohort_net_sales_cents)::NUMERIC / SUM(c.paid_orders)) / 100.0, 2)
        ELSE NULL
    END AS post_refund_aov_usd,
    CASE
        WHEN SUM(c.paid_orders) > 0
        THEN ROUND((SUM(c.refunded_orders)::NUMERIC / SUM(c.paid_orders)) * 100.0, 2)
        ELSE NULL
    END AS refunded_order_rate_pct
FROM mart.bi_daily_order_cohorts c
CROSS JOIN params p
WHERE c.paid_date_vn BETWEEN p.date_from AND p.date_to
  AND (p.channel_filter IS NULL OR c.channel = p.channel_filter);
