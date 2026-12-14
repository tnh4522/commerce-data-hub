-- The API only exposes the extraction window. Only the CSV has a known
-- pending count during sync. Older runs retain NULL for all three counts.
DO $migration$
BEGIN
    IF EXISTS (SELECT 1 FROM raw.schema_migrations WHERE version = 5) THEN
        RETURN;
    END IF;

    ALTER TABLE ops.pipeline_runs
        ADD COLUMN orders_published INTEGER CHECK (orders_published >= 0),
        ADD COLUMN refunds_published INTEGER CHECK (refunds_published >= 0),
        ADD COLUMN refunds_pending INTEGER CHECK (refunds_pending >= 0);

    CREATE TABLE ops.reconciliation_runs (
        check_id BIGSERIAL PRIMARY KEY,
        run_id BIGINT REFERENCES ops.pipeline_runs(run_id),
        window_upper TIMESTAMPTZ,
        checked_at TIMESTAMPTZ NOT NULL,
        scope TEXT NOT NULL,
        passed BOOLEAN NOT NULL,
        checkpoint_status TEXT NOT NULL,
        snapshot_status TEXT NOT NULL,
        coverage JSONB NOT NULL,
        source_counts JSONB NOT NULL,
        CHECK ((run_id IS NULL) = (window_upper IS NULL))
    );
    CREATE INDEX reconciliation_by_run ON ops.reconciliation_runs (run_id, checked_at DESC, check_id DESC);
    INSERT INTO raw.schema_migrations(version) VALUES (5);
END
$migration$;
