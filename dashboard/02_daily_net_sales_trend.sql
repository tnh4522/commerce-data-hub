-- Dashboard 2: Sales Overview — Daily Event-Day Net Sales Trend & Channel Comparison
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
    ds.event_date_vn,
    ds.channel,
    ds.paid_orders,
    ROUND(ds.merchandise_sales_cents / 100.0, 2) AS merchandise_sales_usd,
    ROUND(ds.refunds_cents / 100.0, 2) AS refunds_usd,
    ROUND(ds.event_net_sales_cents / 100.0, 2) AS event_net_sales_usd
FROM mart.bi_daily_sales ds
CROSS JOIN params p
WHERE ds.event_date_vn BETWEEN p.date_from AND p.date_to
  AND (p.channel_filter IS NULL OR ds.channel = p.channel_filter)
ORDER BY ds.event_date_vn ASC, ds.channel ASC;
