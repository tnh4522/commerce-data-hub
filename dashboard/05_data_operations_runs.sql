-- Dashboard 5: Data Operations — Pipeline Runs & Quality Checks

WITH qc_agg AS (
    SELECT
        qr.run_id,
        COUNT(*) FILTER (WHERE qr.passed) AS checks_passed,
        COUNT(*) FILTER (WHERE NOT qr.passed) AS checks_failed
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
    pr.mode,
    pr.window_lower,
    pr.window_upper,
    pr.started_at,
    pr.finished_at,
    ROUND(EXTRACT(EPOCH FROM (pr.finished_at - pr.started_at))::NUMERIC, 2) AS duration_seconds,
    pr.orders_fetched,
    pr.refunds_fetched,
    pr.new_raw_versions,
    COALESCE(qc.checks_passed, 0) AS checks_passed,
    COALESCE(qc.checks_failed, 0) AS checks_failed,
    COALESCE(qa.quarantine_count, 0) AS quarantine_count,
    pr.error_message
FROM ops.pipeline_runs pr
LEFT JOIN qc_agg qc ON qc.run_id = pr.run_id
LEFT JOIN q_agg qa ON qa.run_id = pr.run_id
ORDER BY pr.run_id DESC
LIMIT 50;
