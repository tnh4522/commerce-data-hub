-- 14 SQL Quality Checks for Commerce Data Hub
-- Returns: (check_name TEXT, passed BOOLEAN, failed_count BIGINT, details TEXT)

WITH checks AS (
    -- 1. Every order has at least one item
    SELECT
        'orders_have_items'::TEXT AS check_name,
        COUNT(*)::BIGINT AS failed_count,
        'Orders without items'::TEXT AS details
    FROM stg.orders o
    LEFT JOIN stg.order_items oi ON oi.order_id = o.order_id
    WHERE oi.item_id IS NULL

    UNION ALL

    -- 2. Order total_cents equals sum of line merchandise + shipping + tax
    SELECT
        'orders_total_matches_lines',
        COUNT(*)::BIGINT,
        'Orders where total_cents != line merchandise + shipping + tax'
    FROM (
        SELECT
            o.order_id,
            o.total_cents,
            COALESCE(SUM(oi.quantity * oi.unit_price_cents - oi.discount_cents), 0) + o.shipping_cents + o.tax_cents AS expected_total
        FROM stg.orders o
        LEFT JOIN stg.order_items oi ON oi.order_id = o.order_id
        GROUP BY o.order_id, o.total_cents, o.shipping_cents, o.tax_cents
    ) t
    WHERE t.total_cents <> t.expected_total

    UNION ALL

    -- 3. Paid orders have valid paid_at; non-paid have NULL paid_at
    SELECT
        'paid_orders_have_paid_at',
        COUNT(*)::BIGINT,
        'Orders violating paid_at status rule'
    FROM stg.orders
    WHERE NOT (
        (status = 'paid' AND paid_at IS NOT NULL AND paid_at >= created_at)
        OR (status <> 'paid' AND paid_at IS NULL)
    )

    UNION ALL

    -- 4. An update cannot precede creation or the payment it reports
    SELECT
        'orders_timestamp_order',
        COUNT(*)::BIGINT,
        'Orders updated before creation or payment'
    FROM stg.orders
    WHERE updated_at < created_at OR updated_at < paid_at

    UNION ALL

    -- 5. Item quantities, prices, and discounts are valid
    SELECT
        'items_valid_amounts',
        COUNT(*)::BIGINT,
        'Order items with invalid quantity, price, or discount'
    FROM stg.order_items
    WHERE quantity <= 0
       OR unit_price_cents < 0
       OR discount_cents < 0
       OR discount_cents > quantity * unit_price_cents

    UNION ALL

    -- 6. Refunds reference paid orders only
    SELECT
        'refunds_reference_paid_orders',
        COUNT(*)::BIGINT,
        'Refunds referencing non-paid or missing orders'
    FROM stg.refunds r
    LEFT JOIN stg.orders o ON o.order_id = r.order_id
    WHERE o.order_id IS NULL OR o.status <> 'paid'

    UNION ALL

    -- 7. Refund item belongs to the refund order
    SELECT
        'refunds_item_belongs_to_order',
        COUNT(*)::BIGINT,
        'Refunds whose item_id does not belong to order_id'
    FROM stg.refunds r
    LEFT JOIN stg.order_items oi ON oi.item_id = r.item_id AND oi.order_id = r.order_id
    WHERE oi.item_id IS NULL

    UNION ALL

    -- 8. Refund currency matches order currency
    SELECT
        'refunds_currency_matches_order',
        COUNT(*)::BIGINT,
        'Refunds with currency mismatch against order'
    FROM stg.refunds r
    JOIN stg.orders o ON o.order_id = r.order_id
    WHERE r.currency <> o.currency

    UNION ALL

    -- 9. Refund timestamps >= payment timestamp and updated_at >= refunded_at
    SELECT
        'refunds_after_payment',
        COUNT(*)::BIGINT,
        'Refunds with refunded_at < paid_at or updated_at < refunded_at'
    FROM stg.refunds r
    JOIN stg.orders o ON o.order_id = r.order_id
    WHERE r.refunded_at < o.paid_at OR r.updated_at < r.refunded_at

    UNION ALL

    -- 10. Total succeeded refunds per item <= line merchandise sales
    SELECT
        'no_item_over_refund',
        COUNT(*)::BIGINT,
        'Items where succeeded refunds exceed line merchandise sales'
    FROM (
        SELECT
            oi.item_id,
            (oi.quantity * oi.unit_price_cents - oi.discount_cents) AS line_merch,
            COALESCE(SUM(r.amount_cents), 0) AS refunded
        FROM stg.order_items oi
        JOIN stg.refunds r ON r.item_id = oi.item_id AND r.status = 'succeeded'
        GROUP BY oi.item_id, oi.quantity, oi.unit_price_cents, oi.discount_cents
    ) x
    WHERE x.refunded > x.line_merch

    UNION ALL

    -- 11. mart.daily_sales reconciles with mart.order_metrics
    SELECT
        'mart_daily_sales_reconciles',
        CASE WHEN (
            COALESCE((SELECT SUM(merchandise_sales_cents) FROM mart.daily_sales), 0) =
            COALESCE((SELECT SUM(merchandise_cents) FROM mart.order_metrics), 0)
            AND
            COALESCE((SELECT SUM(refunds_cents) FROM mart.daily_sales), 0) =
            COALESCE((SELECT SUM(known_refunds_cents) FROM mart.order_metrics), 0)
        ) THEN 0 ELSE 1 END::BIGINT,
        'Mismatch between mart.daily_sales and mart.order_metrics'

    UNION ALL

    -- 12. mart.daily_order_cohorts reconciles with mart.order_metrics
    SELECT
        'mart_cohorts_reconciles',
        CASE WHEN (
            COALESCE((SELECT SUM(paid_orders) FROM mart.daily_order_cohorts), 0) =
            COALESCE((SELECT COUNT(*) FROM mart.order_metrics), 0)
            AND
            COALESCE((SELECT SUM(cohort_net_sales_cents) FROM mart.daily_order_cohorts), 0) =
            COALESCE((SELECT SUM(cohort_net_sales_cents) FROM mart.order_metrics), 0)
        ) THEN 0 ELSE 1 END::BIGINT,
        'Mismatch between mart.daily_order_cohorts and mart.order_metrics'

    UNION ALL

    -- 13. mart.product_sales reconciles with mart.order_metrics
    SELECT
        'mart_product_sales_reconciles',
        CASE WHEN (
            COALESCE((SELECT SUM(merchandise_sales_cents) FROM mart.product_sales), 0) =
            COALESCE((SELECT SUM(merchandise_cents) FROM mart.order_metrics), 0)
            AND
            COALESCE((SELECT SUM(known_refunds_cents) FROM mart.product_sales), 0) =
            COALESCE((SELECT SUM(known_refunds_cents) FROM mart.order_metrics), 0)
            AND NOT EXISTS (
                -- The demo catalog has exactly one label per SKU across all dates and channels.
                SELECT sku FROM (
                    SELECT sku, product_name FROM stg.order_items
                    UNION ALL
                    SELECT sku, product_name FROM mart.product_sales
                ) labels
                GROUP BY sku
                HAVING COUNT(DISTINCT product_name) <> 1 OR COUNT(product_name) <> COUNT(*)
            )
        ) THEN 0 ELSE 1 END::BIGINT,
        'Product totals differ from order metrics or SKU labels disagree'

    UNION ALL

    -- 14. No duplicate grains in mart views
    SELECT
        'no_duplicate_keys',
        (
            COALESCE((SELECT COUNT(*) - COUNT(DISTINCT order_id) FROM mart.order_metrics), 0) +
            COALESCE((
                SELECT COUNT(*) - COUNT(DISTINCT (event_date_vn, channel, currency))
                FROM mart.daily_sales
            ), 0) +
            COALESCE((
                SELECT COUNT(*) - COUNT(DISTINCT (paid_date_vn, channel, currency))
                FROM mart.daily_order_cohorts
            ), 0) +
            COALESCE((
                SELECT COUNT(*) - COUNT(DISTINCT (paid_date_vn, channel, currency, sku))
                FROM mart.product_sales
            ), 0)
        )::BIGINT,
        'Duplicate grain keys detected in mart views'
)
SELECT
    check_name,
    (failed_count = 0) AS passed,
    failed_count,
    details
FROM checks
ORDER BY check_name;
