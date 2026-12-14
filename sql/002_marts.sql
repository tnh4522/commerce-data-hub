-- Commerce Data Hub Reporting Views (mart schema)

CREATE OR REPLACE VIEW mart.order_metrics AS
WITH item_agg AS (
    SELECT
        oi.order_id,
        COUNT(*)::BIGINT AS item_count,
        SUM(oi.quantity)::BIGINT AS units_sold,
        SUM(oi.quantity * oi.unit_price_cents)::BIGINT AS gross_merchandise_cents,
        SUM(oi.discount_cents)::BIGINT AS discount_cents,
        SUM(oi.quantity * oi.unit_price_cents - oi.discount_cents)::BIGINT AS merchandise_cents
    FROM stg.order_items oi
    GROUP BY oi.order_id
),
refund_agg AS (
    SELECT
        r.order_id,
        COUNT(*)::BIGINT AS succeeded_refund_count,
        SUM(r.amount_cents)::BIGINT AS known_refunds_cents
    FROM stg.refunds r
    WHERE r.status = 'succeeded'
    GROUP BY r.order_id
)
SELECT
    o.order_id,
    o.customer_id,
    o.channel,
    o.currency,
    o.paid_at,
    (o.paid_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::DATE AS paid_date_vn,
    ia.item_count,
    ia.units_sold,
    ia.gross_merchandise_cents,
    ia.discount_cents,
    ia.merchandise_cents,
    o.shipping_cents,
    o.tax_cents,
    o.total_cents,
    COALESCE(ra.succeeded_refund_count, 0)::BIGINT AS succeeded_refund_count,
    COALESCE(ra.known_refunds_cents, 0)::BIGINT AS known_refunds_cents,
    (ia.merchandise_cents - COALESCE(ra.known_refunds_cents, 0))::BIGINT AS cohort_net_sales_cents,
    (COALESCE(ra.known_refunds_cents, 0) > 0) AS has_refund
FROM stg.orders o
JOIN item_agg ia ON ia.order_id = o.order_id
LEFT JOIN refund_agg ra ON ra.order_id = o.order_id
WHERE o.status = 'paid';


CREATE OR REPLACE VIEW mart.daily_sales AS
WITH daily_orders AS (
    SELECT
        om.paid_date_vn AS event_date_vn,
        om.channel,
        om.currency,
        COUNT(*)::BIGINT AS paid_orders,
        SUM(om.merchandise_cents)::BIGINT AS merchandise_sales_cents
    FROM mart.order_metrics om
    GROUP BY om.paid_date_vn, om.channel, om.currency
),
daily_refunds AS (
    SELECT
        (r.refunded_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::DATE AS event_date_vn,
        o.channel,
        r.currency,
        SUM(r.amount_cents)::BIGINT AS refunds_cents
    FROM stg.refunds r
    JOIN stg.orders o ON o.order_id = r.order_id
    WHERE r.status = 'succeeded'
      AND o.status = 'paid'
    GROUP BY (r.refunded_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::DATE, o.channel, r.currency
)
SELECT
    COALESCE(d.event_date_vn, rf.event_date_vn) AS event_date_vn,
    COALESCE(d.channel, rf.channel) AS channel,
    COALESCE(d.currency, rf.currency) AS currency,
    COALESCE(d.paid_orders, 0)::BIGINT AS paid_orders,
    COALESCE(d.merchandise_sales_cents, 0)::BIGINT AS merchandise_sales_cents,
    COALESCE(rf.refunds_cents, 0)::BIGINT AS refunds_cents,
    (COALESCE(d.merchandise_sales_cents, 0) - COALESCE(rf.refunds_cents, 0))::BIGINT AS event_net_sales_cents
FROM daily_orders d
FULL OUTER JOIN daily_refunds rf
    ON d.event_date_vn = rf.event_date_vn
   AND d.channel = rf.channel
   AND d.currency = rf.currency;


CREATE OR REPLACE VIEW mart.daily_order_cohorts AS
SELECT
    om.paid_date_vn,
    om.channel,
    om.currency,
    COUNT(*)::BIGINT AS paid_orders,
    SUM(CASE WHEN om.has_refund THEN 1 ELSE 0 END)::BIGINT AS refunded_orders,
    SUM(om.merchandise_cents)::BIGINT AS merchandise_sales_cents,
    SUM(om.known_refunds_cents)::BIGINT AS known_refunds_cents,
    SUM(om.cohort_net_sales_cents)::BIGINT AS cohort_net_sales_cents,
    CASE
        WHEN COUNT(*) > 0 THEN SUM(om.merchandise_cents)::NUMERIC / COUNT(*)
        ELSE NULL
    END AS pre_refund_aov_cents,
    CASE
        WHEN COUNT(*) > 0 THEN SUM(om.cohort_net_sales_cents)::NUMERIC / COUNT(*)
        ELSE NULL
    END AS post_refund_aov_cents,
    CASE
        WHEN COUNT(*) > 0 THEN SUM(CASE WHEN om.has_refund THEN 1 ELSE 0 END)::NUMERIC / COUNT(*)
        ELSE NULL
    END AS refunded_order_rate
FROM mart.order_metrics om
GROUP BY om.paid_date_vn, om.channel, om.currency;


CREATE OR REPLACE VIEW mart.product_sales AS
WITH item_refunds AS (
    SELECT
        r.item_id,
        SUM(r.amount_cents)::BIGINT AS refunded_cents
    FROM stg.refunds r
    WHERE r.status = 'succeeded'
    GROUP BY r.item_id
)
SELECT
    (o.paid_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::DATE AS paid_date_vn,
    o.channel,
    o.currency,
    oi.sku,
    CASE WHEN COUNT(DISTINCT oi.product_name) = 1 THEN MIN(oi.product_name) END AS product_name,
    SUM(oi.quantity)::BIGINT AS units_sold,
    COUNT(DISTINCT oi.order_id)::BIGINT AS order_count,
    SUM(oi.quantity * oi.unit_price_cents - oi.discount_cents)::BIGINT AS merchandise_sales_cents,
    SUM(COALESCE(ir.refunded_cents, 0))::BIGINT AS known_refunds_cents,
    SUM((oi.quantity * oi.unit_price_cents - oi.discount_cents) - COALESCE(ir.refunded_cents, 0))::BIGINT AS cohort_net_sales_cents
FROM stg.order_items oi
JOIN stg.orders o ON o.order_id = oi.order_id
LEFT JOIN item_refunds ir ON ir.item_id = oi.item_id
WHERE o.status = 'paid'
GROUP BY
    (o.paid_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::DATE,
    o.channel,
    o.currency,
    oi.sku;

DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'hub_reader') THEN
        GRANT SELECT ON mart.order_metrics, mart.daily_sales, mart.daily_order_cohorts, mart.product_sales TO hub_reader;
    END IF;
END
$$;
