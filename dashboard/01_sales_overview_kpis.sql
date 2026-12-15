-- Dashboard 1: Sales Overview — Event-Day KPIs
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
    COALESCE(SUM(ds.paid_orders), 0)::BIGINT AS paid_orders,
    ROUND(COALESCE(SUM(ds.merchandise_sales_cents), 0) / 100.0, 2) AS merchandise_sales_usd,
    ROUND(COALESCE(SUM(ds.refunds_cents), 0) / 100.0, 2) AS refunds_usd,
    ROUND(COALESCE(SUM(ds.event_net_sales_cents), 0) / 100.0, 2) AS event_net_sales_usd
FROM mart.bi_daily_sales ds
CROSS JOIN params p
WHERE ds.event_date_vn BETWEEN p.date_from AND p.date_to
  AND (p.channel_filter IS NULL OR ds.channel = p.channel_filter);
