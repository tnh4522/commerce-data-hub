"""Publication history, distinct from observations in raw.records."""

from typing import Any

import psycopg

from commerce_hub.core import NormalizedOrder, NormalizedRefund, ValidationError, VersionConflictError


def check_history(
    conn: psycopg.Connection[Any],
    orders: list[NormalizedOrder],
    refunds: list[NormalizedRefund],
) -> None:
    """Check all eligible inputs, including those a newer snapshot will supersede."""
    for source, records in (("order", orders), ("refund", refunds)):
        if not records:
            continue
        ids = [r.order_id if isinstance(r, NormalizedOrder) else r.refund_id for r in records]
        conflict = conn.execute(
            """
            SELECT a.source_id, a.source_updated_at, a.published_run_id
            FROM unnest(%s::text[], %s::timestamptz[], %s::text[]) AS incoming(id, ts, hash)
            JOIN raw.accepted_versions a ON a.source_type = %s AND a.source_id = incoming.id
                AND a.source_updated_at = incoming.ts
            WHERE a.payload_hash <> incoming.hash
            LIMIT 1
            """,
            (ids, [r.updated_at for r in records], [r.payload_hash for r in records], source),
        ).fetchone()
        if conflict:
            entity_id, updated_at, previous_run = conflict
            raise VersionConflictError(
                f"Version conflict on {source} {entity_id} at {updated_at.isoformat()} "
                f"with publication {previous_run}",
                entity_type=source, entity_id=entity_id,
            )

    items = [item for order in orders for item in order.items]
    if not items:
        return
    mismatch = conn.execute(
        """
        SELECT owner.item_id, owner.order_id, incoming.order_id
        FROM unnest(%s::text[], %s::text[]) AS incoming(item_id, order_id)
        JOIN raw.item_owners owner USING (item_id)
        WHERE owner.order_id <> incoming.order_id
        LIMIT 1
        """,
        ([item.item_id for item in items], [item.order_id for item in items]),
    ).fetchone()
    if mismatch:
        item_id, owner, claimant = mismatch
        raise ValidationError(
            f"Item {item_id} belongs to {owner}, cannot assign to {claimant}",
            entity_type="order_item", entity_id=item_id,
        )


def record_publication(cur: psycopg.Cursor, run_id: int, *, orders: bool, refunds: bool) -> None:
    """Record only versions actually published under the session's single-writer lock."""
    if orders:
        cur.execute(
            """
            INSERT INTO raw.accepted_versions
            SELECT 'order', order_id, updated_at, payload_hash, published_run_id
            FROM stg.orders WHERE published_run_id = %s
            """,
            (run_id,),
        )
        cur.execute(
            """
            INSERT INTO raw.item_owners
            SELECT item_id, order_id, published_run_id
            FROM stg.order_items WHERE published_run_id = %s
            ON CONFLICT (item_id) DO NOTHING
            """,
            (run_id,),
        )
    if refunds:
        cur.execute(
            """
            INSERT INTO raw.accepted_versions
            SELECT 'refund', refund_id, updated_at, payload_hash, published_run_id
            FROM stg.refunds WHERE published_run_id = %s
            """,
            (run_id,),
        )
