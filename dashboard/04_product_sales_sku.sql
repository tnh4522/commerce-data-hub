-- Dashboard 4: Orders & Products — SKU Breakdown (Paid-Order Cohort)
-- Note: units_sold is gross sold units (MVP refunds have amount only, not returned units).
-- Note: order_count per SKU is not additive across SKUs (one order may contain multiple SKUs).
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
    ps.sku,
    CASE WHEN COUNT(DISTINCT ps.product_name) = 1 AND COUNT(ps.product_name) = COUNT(*)
         THEN MIN(ps.product_name) ELSE 'Conflicting names' END AS product_name,
    SUM(ps.units_sold)::BIGINT AS units_sold,
    ROUND(SUM(ps.merchandise_sales_cents) / 100.0, 2) AS merchandise_sales_usd,
    ROUND(SUM(ps.known_refunds_cents) / 100.0, 2) AS known_refunds_usd,
    ROUND(SUM(ps.cohort_net_sales_cents) / 100.0, 2) AS cohort_net_sales_usd
FROM mart.bi_product_sales ps
CROSS JOIN params p
WHERE ps.paid_date_vn BETWEEN p.date_from AND p.date_to
  AND (p.channel_filter IS NULL OR ps.channel = p.channel_filter)
GROUP BY ps.sku
ORDER BY cohort_net_sales_usd DESC, ps.sku ASC;
