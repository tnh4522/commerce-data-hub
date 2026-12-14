-- Run as the pipeline owner in the schema transaction, under the writer lock.
CREATE TABLE IF NOT EXISTS raw.schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

DO $migration$
BEGIN
    IF EXISTS (SELECT 1 FROM raw.schema_migrations WHERE version = 4) THEN
        RETURN;
    END IF;

    CREATE TABLE raw.accepted_versions (
        source_type TEXT NOT NULL CHECK (source_type IN ('order', 'refund')),
        source_id TEXT NOT NULL,
        source_updated_at TIMESTAMPTZ NOT NULL,
        payload_hash TEXT NOT NULL,
        published_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(run_id),
        PRIMARY KEY (source_type, source_id, source_updated_at)
    );

    -- No FK to current items. Ownership survives removal from an order snapshot.
    CREATE TABLE raw.item_owners (
        item_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL,
        first_known_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(run_id)
    );

    -- Staging proves publication. A raw row's first run may have failed or
    -- deferred that version, even when the run itself was successful.
    INSERT INTO raw.accepted_versions
    SELECT 'order', order_id, updated_at, payload_hash, published_run_id FROM stg.orders
    UNION ALL
    SELECT 'refund', refund_id, updated_at, payload_hash, published_run_id FROM stg.refunds;

    INSERT INTO raw.item_owners
    SELECT item_id, order_id, published_run_id FROM stg.order_items;

    -- Freeze the list at upgrade time. Do not reclassify it on future syncs.
    CREATE TABLE raw.unverified_legacy (
        record_id BIGINT PRIMARY KEY REFERENCES raw.records(id)
    );
    INSERT INTO raw.unverified_legacy
    SELECT r.id FROM raw.records r
    WHERE NOT EXISTS (
        SELECT 1 FROM raw.accepted_versions a
        WHERE a.source_type = r.source_type AND a.source_id = btrim(r.source_id)
          AND a.source_updated_at = r.source_updated_at AND a.payload_hash = r.payload_hash
    );

    -- Legacy timestamps are preserved verbatim, including old synthetic cutoffs.
    ALTER TABLE raw.records ALTER COLUMN source_updated_at DROP NOT NULL;
    CREATE UNIQUE INDEX uq_raw_missing_timestamp
        ON raw.records (source_type, source_id, payload_hash) WHERE source_updated_at IS NULL;
    CREATE TABLE raw.invalid_observations (
        run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(run_id),
        record_id BIGINT NOT NULL REFERENCES raw.records(id),
        observed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (record_id, run_id)
    );
    INSERT INTO raw.schema_migrations(version) VALUES (4);
END
$migration$;
