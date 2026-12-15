-- Apply as the owner after the marts, quality contract and guard, in the schema transaction.
-- Keep the BI projection independent of additions to the underlying tables.
CREATE OR REPLACE VIEW mart.bi_daily_sales WITH (security_barrier) AS
SELECT event_date_vn, channel, paid_orders, merchandise_sales_cents, refunds_cents, event_net_sales_cents
FROM mart.daily_sales;

CREATE OR REPLACE VIEW mart.bi_daily_order_cohorts WITH (security_barrier) AS
SELECT paid_date_vn, channel, paid_orders, refunded_orders, merchandise_sales_cents,
       known_refunds_cents, cohort_net_sales_cents
FROM mart.daily_order_cohorts;

CREATE OR REPLACE VIEW mart.bi_product_sales WITH (security_barrier) AS
SELECT paid_date_vn, channel, sku, product_name, units_sold, merchandise_sales_cents,
       known_refunds_cents, cohort_net_sales_cents
FROM mart.product_sales;

CREATE OR REPLACE VIEW mart.bi_operations WITH (security_barrier) AS
WITH qc_agg AS (
    SELECT
        qr.run_id,
        COUNT(*) FILTER (WHERE qr.passed) AS checks_passed,
        COUNT(*) FILTER (WHERE NOT qr.passed) AS checks_failed,
        CASE
            WHEN bool_or(NOT qr.passed) THEN 'Failed'
            WHEN array_agg(qr.check_name ORDER BY qr.check_name) <>
                 ARRAY(SELECT check_name FROM ops.quality_checks_v1 ORDER BY check_name)
              OR bool_or(qr.failed_count <> 0 OR COALESCE(qr.details, '') !~ '[^[:space:]]')
                THEN 'Incomplete'
            ELSE COUNT(*) || '/' || COUNT(*) || ' passed'
        END AS check_result
    FROM ops.quality_results qr
    GROUP BY qr.run_id
),
q_agg AS (
    SELECT
        q.run_id,
        COUNT(*) AS quarantine_count,
        MAX(CASE WHEN q.error_code IN (
            'EXTRACT_ERROR', 'INVALID_SNAPSHOT', 'DUPLICATE_ORDER_ID', 'VERSION_CONFLICT',
            'PUBLICATION_ERROR', 'WINDOW_ERROR', 'VALIDATION_ERROR', 'NORMALIZE_ERROR',
            'PENDING_REFUND_MOVE', 'RAW_ERROR', 'PUBLISH_ERROR', 'READ_SQL_ERROR',
            'QUALITY_CONTRACT_ERROR', 'QUALITY_CHECK_FAILED', 'INTERRUPTED'
        ) THEN q.error_code ELSE 'OTHER' END) AS error_code
    FROM ops.quarantine q
    GROUP BY q.run_id
)
SELECT
    pr.run_id,
    pr.status,
    published.run_id AS published_run_id,
    published.finished_at AS published_at,
    COALESCE(qa.quarantine_count, 0) AS quarantine_count,
    qc.checks_passed,
    qc.checks_failed,
    COALESCE(qc.check_result, CASE WHEN pr.status = 'success' THEN 'No evidence' ELSE 'Not run' END) AS check_result,
    published.window_lower AS published_lower,
    cp.window_upper AS published_upper,
    cp.issue->>'code' AS publication_error,
    FLOOR(EXTRACT(EPOCH FROM (statement_timestamp() - published.finished_at)))::bigint AS age_seconds,
    COALESCE(publication_qc.check_result, 'No evidence') AS published_checks,
    published.refunds_pending AS pending_at_sync,
    audit.check_id, audit.checked_at,
    CASE WHEN audit.scope IN ('snapshot', 'changes', 'incomplete', 'sql_only') THEN audit.scope END AS scope,
    audit.passed AS audit_passed,
    CASE WHEN audit.checkpoint_status IN ('PASS','FAIL','UNKNOWN') THEN audit.checkpoint_status END AS checkpoint_status,
    CASE WHEN audit.snapshot_status IN ('CURRENT','PENDING','DRIFT','UNKNOWN') THEN audit.snapshot_status END AS snapshot_status,
    CASE WHEN audit.coverage->>'history' IN ('PASS','FAIL','SKIP','UNKNOWN')
         THEN audit.coverage->>'history' END AS history_status,
    CASE WHEN audit.source_counts #>> '{orders,pending}' ~ '^[0-9]+$'
         THEN audit.source_counts #>> '{orders,pending}' END AS pending_orders,
    CASE WHEN audit.source_counts #>> '{refunds,pending}' ~ '^[0-9]+$'
         THEN audit.source_counts #>> '{refunds,pending}' END AS pending_refunds,
    pr.orders_published, pr.refunds_published, pr.refunds_pending,
    pr.mode,
    pr.window_lower,
    pr.window_upper,
    pr.started_at,
    pr.finished_at,
    ROUND(EXTRACT(EPOCH FROM (pr.finished_at - pr.started_at))::NUMERIC, 2) AS duration_seconds,
    pr.orders_fetched,
    pr.refunds_fetched,
    pr.new_raw_versions,
    qa.error_code
FROM ops.pipeline_runs pr
CROSS JOIN ops.publication_guard cp
LEFT JOIN ops.pipeline_runs published ON published.run_id = cp.run_id
LEFT JOIN qc_agg publication_qc ON publication_qc.run_id = published.run_id
-- Do not let a check of another publication (even at the same cutoff) mask this one.
LEFT JOIN LATERAL (
    SELECT a.check_id, a.checked_at, a.scope, a.passed, a.checkpoint_status, a.snapshot_status,
           a.coverage, a.source_counts
    FROM ops.reconciliation_runs a
    WHERE a.run_id = published.run_id AND a.window_upper = cp.window_upper
    ORDER BY a.checked_at DESC, a.check_id DESC
    LIMIT 1
) audit ON true
LEFT JOIN qc_agg qc ON qc.run_id = pr.run_id
LEFT JOIN q_agg qa ON qa.run_id = pr.run_id
ORDER BY pr.run_id DESC
LIMIT 50;

CREATE OR REPLACE VIEW mart.bi_reconciliation WITH (security_barrier) AS
WITH stg_paid AS (
    SELECT
        COUNT(*)::BIGINT AS paid_orders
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

DO $access$
BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'hub_reader') THEN
        -- Undo grants inherited from earlier releases, including on future objects
        -- created by this schema owner. Do not give BI access to operational tables.
        ALTER DEFAULT PRIVILEGES IN SCHEMA stg, mart, ops REVOKE SELECT ON TABLES FROM hub_reader;
        REVOKE ALL ON ALL TABLES IN SCHEMA stg, mart, ops, raw FROM hub_reader;
        REVOKE ALL ON SCHEMA stg, mart, ops, raw FROM hub_reader;
        GRANT USAGE ON SCHEMA mart TO hub_reader;
        GRANT SELECT ON mart.bi_daily_sales, mart.bi_daily_order_cohorts, mart.bi_product_sales,
                        mart.bi_operations, mart.bi_reconciliation TO hub_reader;
    END IF;

    -- Optional NOLOGIN group for read-only CLI checks. No write or audit privileges.
    IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'hub_checker') THEN
        GRANT USAGE ON SCHEMA stg, mart, ops, raw TO hub_checker;
        GRANT SELECT ON stg.orders, stg.order_items, stg.refunds, mart.order_metrics, mart.daily_sales,
                        mart.daily_order_cohorts, mart.product_sales, ops.publication_guard,
                        raw.accepted_versions, raw.item_owners, raw.unverified_legacy,
                        raw.records, raw.schema_migrations TO hub_checker;
        GRANT SELECT (run_id, status, started_at) ON ops.pipeline_runs TO hub_checker;
    END IF;
END
$access$;
