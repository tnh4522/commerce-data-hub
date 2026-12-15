-- A single row for the writer, reconciliation and BI. Only a verified pair
-- may drive a lookback or select a previous audit. Never expose raw payloads.
CREATE OR REPLACE VIEW ops.publication_guard AS
WITH latest AS (
    SELECT run_id, window_upper FROM ops.pipeline_runs
    WHERE status = 'success' ORDER BY run_id DESC LIMIT 1
), checkpoint AS (
    SELECT c.run_id AS checkpoint_run_id, c.last_successful_upper AS checkpoint_upper,
           l.run_id AS latest_run_id, l.window_upper AS latest_upper,
           CASE
               WHEN c.source_name IS NULL AND (l.run_id IS NOT NULL
                    OR EXISTS (SELECT FROM stg.orders) OR EXISTS (SELECT FROM stg.refunds)
                    OR EXISTS (SELECT FROM stg.order_items) OR EXISTS (SELECT FROM raw.accepted_versions))
                   THEN 'MISSING_CHECKPOINT'
               WHEN c.source_name IS NULL THEN NULL  -- initial load or retry after failed first attempt
               WHEN r.status IS DISTINCT FROM 'success' THEN 'INVALID_RUN'
               WHEN c.run_id IS DISTINCT FROM l.run_id THEN 'STALE_RUN'
               WHEN c.last_successful_upper IS DISTINCT FROM l.window_upper THEN 'CUTOFF_MISMATCH'
           END AS code
    FROM (VALUES ('commerce_hub')) AS src(name)
    LEFT JOIN ops.checkpoints c ON c.source_name = src.name
    LEFT JOIN ops.pipeline_runs r ON r.run_id = c.run_id
    LEFT JOIN latest l ON true
), staged AS (
    SELECT 'order' AS source_type, order_id AS source_id, updated_at, payload_hash, published_run_id
    FROM stg.orders
    UNION ALL
    SELECT 'refund', refund_id, updated_at, payload_hash, published_run_id FROM stg.refunds
), accepted AS (
    -- A superseded version must not be mistaken for the current publication.
    SELECT DISTINCT ON (source_type, source_id)
           source_type, source_id, source_updated_at, payload_hash, published_run_id
    FROM raw.accepted_versions
    ORDER BY source_type, source_id, published_run_id DESC, source_updated_at DESC
), compared AS (
    SELECT s.source_type, s.source_id, s.published_run_id, s.updated_at,
           r.window_upper AS published_upper, a.source_updated_at AS accepted_at,
           a.published_run_id AS accepted_run_id,
           CASE
               WHEN r.status IS DISTINCT FROM 'success' THEN 'STAGING_RUN'
               WHEN s.updated_at >= r.window_upper THEN 'STAGING_CUTOFF'
               WHEN a.published_run_id IS NULL THEN 'MISSING_VERSION'
               WHEN s.published_run_id <> a.published_run_id THEN 'STAGING_RUN'
               WHEN s.updated_at <> a.source_updated_at THEN 'STAGING_TIMESTAMP'
               WHEN s.payload_hash <> a.payload_hash THEN 'STAGING_HASH'
           END AS code
    FROM staged s
    LEFT JOIN ops.pipeline_runs r ON r.run_id = s.published_run_id
    LEFT JOIN accepted a USING (source_type, source_id)
), problem AS (
    SELECT * FROM compared WHERE code IS NOT NULL ORDER BY source_type, source_id LIMIT 1
), decision AS (
    SELECT c.latest_run_id, c.latest_upper,
           CASE WHEN c.code IS NOT NULL THEN to_jsonb(c)
                WHEN p.code IS NOT NULL THEN to_jsonb(p)
           END AS issue
    FROM checkpoint c LEFT JOIN problem p ON true
)
SELECT CASE WHEN issue IS NULL THEN latest_run_id END AS run_id,
       CASE WHEN issue IS NULL THEN latest_upper END AS window_upper,
       issue
FROM decision;

DO $grant$
BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'hub_reader') THEN
        GRANT SELECT ON ops.publication_guard TO hub_reader;
    END IF;
END
$grant$;
