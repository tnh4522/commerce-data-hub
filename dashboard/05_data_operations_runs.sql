-- Dashboard 5: Data Operations — Pipeline Runs & Quality Checks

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
        COUNT(*) AS quarantine_count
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
    cp.last_successful_upper AS published_upper,
    FLOOR(EXTRACT(EPOCH FROM (statement_timestamp() - published.finished_at)))::bigint AS age_seconds,
    COALESCE(publication_qc.check_result, 'No evidence') AS published_checks,
    published.refunds_pending AS pending_at_sync,
    audit.check_id, audit.checked_at, audit.scope, audit.passed AS audit_passed,
    audit.checkpoint_status, audit.snapshot_status,
    audit.coverage ->> 'history' AS history_status,
    audit.source_counts #>> '{orders,pending}' AS pending_orders,
    audit.source_counts #>> '{refunds,pending}' AS pending_refunds,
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
    pr.error_message
FROM ops.pipeline_runs pr
LEFT JOIN ops.checkpoints cp ON cp.source_name = 'commerce_hub'
LEFT JOIN ops.pipeline_runs published ON published.run_id = cp.run_id AND published.status = 'success'
LEFT JOIN qc_agg publication_qc ON publication_qc.run_id = published.run_id
-- Do not let a check of another publication (even at the same cutoff) mask this one.
LEFT JOIN LATERAL (
    SELECT a.*
    FROM ops.reconciliation_runs a
    WHERE a.run_id = published.run_id AND a.window_upper = cp.last_successful_upper
    ORDER BY a.checked_at DESC, a.check_id DESC
    LIMIT 1
) audit ON true
LEFT JOIN qc_agg qc ON qc.run_id = pr.run_id
LEFT JOIN q_agg qa ON qa.run_id = pr.run_id
ORDER BY pr.run_id DESC
LIMIT 50;
