-- Dashboard 6: Data Operations — Internal Staging vs Marts Reconciliation

WITH stg_paid AS (
    SELECT
        COUNT(*)::BIGINT AS paid_orders,
        COALESCE(SUM(o.total_cents), 0)::BIGINT AS total_order_cents,
        COALESCE(SUM(o.shipping_cents), 0)::BIGINT AS shipping_cents,
        COALESCE(SUM(o.tax_cents), 0)::BIGINT AS tax_cents
    FROM stg.orders o
    WHERE o.status = 'paid'
),
stg_items AS (
    SELECT
        COALESCE(SUM(oi.quantity * oi.unit_price_cents - oi.discount_cents), 0)::BIGINT AS merchandise_cents
    FROM stg.order_items oi
    JOIN stg.orders o ON o.order_id = oi.order_id
    WHERE o.status = 'paid'
),
stg_ref AS (
    SELECT
        COALESCE(SUM(r.amount_cents), 0)::BIGINT AS refunds_cents
    FROM stg.refunds r
    JOIN stg.orders o ON o.order_id = r.order_id
    WHERE r.status = 'succeeded'
      AND o.status = 'paid'
),
mart_daily AS (
    SELECT
        COALESCE(SUM(merchandise_sales_cents), 0)::BIGINT AS merchandise_cents,
        COALESCE(SUM(refunds_cents), 0)::BIGINT AS refunds_cents,
        COALESCE(SUM(event_net_sales_cents), 0)::BIGINT AS net_sales_cents
    FROM mart.daily_sales
),
mart_cohort AS (
    SELECT
        COALESCE(SUM(paid_orders), 0)::BIGINT AS paid_orders,
        COALESCE(SUM(merchandise_sales_cents), 0)::BIGINT AS merchandise_cents,
        COALESCE(SUM(known_refunds_cents), 0)::BIGINT AS refunds_cents,
        COALESCE(SUM(cohort_net_sales_cents), 0)::BIGINT AS net_sales_cents
    FROM mart.daily_order_cohorts
),
mart_prod AS (
    SELECT
        COALESCE(SUM(merchandise_sales_cents), 0)::BIGINT AS merchandise_cents,
        COALESCE(SUM(known_refunds_cents), 0)::BIGINT AS refunds_cents,
        COALESCE(SUM(cohort_net_sales_cents), 0)::BIGINT AS net_sales_cents
    FROM mart.product_sales
)
SELECT
    sp.paid_orders AS stg_paid_orders,
    mc.paid_orders AS cohort_paid_orders,
    (sp.paid_orders - mc.paid_orders) AS diff_paid_orders,
    si.merchandise_cents AS stg_merchandise_cents,
    md.merchandise_cents AS daily_merchandise_cents,
    mc.merchandise_cents AS cohort_merchandise_cents,
    mp.merchandise_cents AS product_merchandise_cents,
    (si.merchandise_cents - md.merchandise_cents) AS diff_daily_merchandise_cents,
    (si.merchandise_cents - mc.merchandise_cents) AS diff_cohort_merchandise_cents,
    (si.merchandise_cents - mp.merchandise_cents) AS diff_product_merchandise_cents,
    sr.refunds_cents AS stg_refunds_cents,
    md.refunds_cents AS daily_refunds_cents,
    mc.refunds_cents AS cohort_refunds_cents,
    mp.refunds_cents AS product_refunds_cents,
    (sr.refunds_cents - md.refunds_cents) AS diff_daily_refunds_cents,
    (sr.refunds_cents - mc.refunds_cents) AS diff_cohort_refunds_cents,
    (sr.refunds_cents - mp.refunds_cents) AS diff_product_refunds_cents,
    ((si.merchandise_cents - sr.refunds_cents) - md.net_sales_cents) AS diff_daily_net_cents,
    ((si.merchandise_cents - sr.refunds_cents) - mc.net_sales_cents) AS diff_cohort_net_cents,
    ((si.merchandise_cents - sr.refunds_cents) - mp.net_sales_cents) AS diff_product_net_cents
FROM stg_paid sp
CROSS JOIN stg_items si
CROSS JOIN stg_ref sr
CROSS JOIN mart_daily md
CROSS JOIN mart_cohort mc
CROSS JOIN mart_prod mp;
