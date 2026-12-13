-- Commerce Data Hub Schema (PostgreSQL 17)

CREATE SCHEMA IF NOT EXISTS raw;
CREATE SCHEMA IF NOT EXISTS stg;
CREATE SCHEMA IF NOT EXISTS mart;
CREATE SCHEMA IF NOT EXISTS ops;

-- Operations & Audit
CREATE TABLE IF NOT EXISTS ops.pipeline_runs (
    run_id BIGSERIAL PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    status TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed')),
    mode TEXT NOT NULL CHECK (mode IN ('incremental', 'full')),
    window_lower TIMESTAMPTZ NOT NULL,
    window_upper TIMESTAMPTZ NOT NULL,
    orders_fetched INTEGER NOT NULL DEFAULT 0,
    refunds_fetched INTEGER NOT NULL DEFAULT 0,
    new_raw_versions INTEGER NOT NULL DEFAULT 0,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS ops.checkpoints (
    source_name TEXT PRIMARY KEY,
    last_successful_upper TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    run_id BIGINT REFERENCES ops.pipeline_runs(run_id)
);

CREATE TABLE IF NOT EXISTS ops.quality_results (
    id BIGSERIAL PRIMARY KEY,
    run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(run_id),
    check_name TEXT NOT NULL,
    passed BOOLEAN NOT NULL,
    failed_count BIGINT NOT NULL,
    details TEXT,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ops.quarantine (
    id BIGSERIAL PRIMARY KEY,
    run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(run_id),
    source_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    error_code TEXT NOT NULL,
    error_message TEXT NOT NULL,
    raw_payload JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Raw Version History
CREATE TABLE IF NOT EXISTS raw.records (
    id BIGSERIAL PRIMARY KEY,
    source_type TEXT NOT NULL CHECK (source_type IN ('order', 'refund')),
    source_id TEXT NOT NULL,
    source_updated_at TIMESTAMPTZ NOT NULL,
    payload_hash TEXT NOT NULL,
    payload JSONB NOT NULL,
    first_seen_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(run_id),
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_raw_version UNIQUE (source_type, source_id, source_updated_at, payload_hash)
);

CREATE INDEX IF NOT EXISTS idx_raw_records_lookup
    ON raw.records (source_type, source_id, source_updated_at DESC);

-- Staging (Current Published State)
CREATE TABLE IF NOT EXISTS stg.orders (
    order_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    channel TEXT NOT NULL CHECK (channel IN ('web', 'marketplace')),
    status TEXT NOT NULL CHECK (status IN ('paid', 'pending', 'cancelled')),
    created_at TIMESTAMPTZ NOT NULL,
    paid_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL,
    currency TEXT NOT NULL CHECK (currency = 'USD'),
    shipping_cents BIGINT NOT NULL CHECK (shipping_cents >= 0),
    tax_cents BIGINT NOT NULL CHECK (tax_cents >= 0),
    total_cents BIGINT NOT NULL CHECK (total_cents >= 0),
    payload_hash TEXT NOT NULL,
    published_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(run_id),
    CONSTRAINT chk_orders_paid_at CHECK (
        (status = 'paid' AND paid_at IS NOT NULL AND paid_at >= created_at)
        OR (status <> 'paid' AND paid_at IS NULL)
    ),
    CONSTRAINT chk_orders_updated_at CHECK (updated_at >= created_at)
);

CREATE INDEX IF NOT EXISTS idx_stg_orders_paid_at ON stg.orders (paid_at) WHERE status = 'paid';
CREATE INDEX IF NOT EXISTS idx_stg_orders_updated_at ON stg.orders (updated_at);

CREATE TABLE IF NOT EXISTS stg.order_items (
    item_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES stg.orders(order_id) ON DELETE CASCADE,
    sku TEXT NOT NULL,
    product_name TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    unit_price_cents BIGINT NOT NULL CHECK (unit_price_cents >= 0),
    discount_cents BIGINT NOT NULL CHECK (discount_cents >= 0 AND discount_cents <= quantity * unit_price_cents),
    published_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(run_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_order_items_order_id ON stg.order_items (order_id);
CREATE INDEX IF NOT EXISTS idx_stg_order_items_sku ON stg.order_items (sku);

CREATE TABLE IF NOT EXISTS stg.refunds (
    refund_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES stg.orders(order_id),
    item_id TEXT NOT NULL REFERENCES stg.order_items(item_id),
    currency TEXT NOT NULL CHECK (currency = 'USD'),
    status TEXT NOT NULL CHECK (status IN ('succeeded', 'pending', 'failed')),
    amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
    refunded_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL CHECK (updated_at >= refunded_at),
    payload_hash TEXT NOT NULL,
    published_run_id BIGINT NOT NULL REFERENCES ops.pipeline_runs(run_id)
);

CREATE INDEX IF NOT EXISTS idx_stg_refunds_order_id ON stg.refunds (order_id);
CREATE INDEX IF NOT EXISTS idx_stg_refunds_item_id ON stg.refunds (item_id);
CREATE INDEX IF NOT EXISTS idx_stg_refunds_refunded_at ON stg.refunds (refunded_at) WHERE status = 'succeeded';

-- Grant read-only access to hub_reader if role exists
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'hub_reader') THEN
        GRANT USAGE ON SCHEMA stg, mart, ops TO hub_reader;
        GRANT SELECT ON ALL TABLES IN SCHEMA stg, mart, ops TO hub_reader;
        ALTER DEFAULT PRIVILEGES IN SCHEMA stg, mart, ops GRANT SELECT ON TABLES TO hub_reader;
    END IF;
END
$$;
