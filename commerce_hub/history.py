"""Publication history, distinct from observations in raw.records."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timezone
from typing import Any

import psycopg
from psycopg.rows import tuple_row

from commerce_hub.core import (
    NormalizedOrder, NormalizedRefund, ValidationError, VersionConflictError, canonical_payload_hash,
)


@dataclass(frozen=True)
class HistoryIssue:
    code: str
    source: str
    id: str
    updated_at: str
    published_run_id: int | None
    owner_id: str | None = None
    claimant_id: str | None = None

    def message(self) -> str:
        if self.code == "ITEM_OWNER_CONFLICT":
            reason = f"Item {self.id} belongs to {self.owner_id}, cannot assign to {self.claimant_id}"
        elif self.code == "UNVERIFIED_LEGACY":
            return f"Unverified legacy {self.source} {self.id} at {self.updated_at}"
        elif self.code == "VERSION_CONFLICT":
            reason = f"Version conflict on {self.source} {self.id}"
        else:
            return f"{self.source} {self.id!r} at publication {self.published_run_id}"
        return f"{reason} at {self.updated_at} with publication {self.published_run_id}"


def history_issues(
    conn: psycopg.Connection[Any],
    orders: list[NormalizedOrder],
    refunds: list[NormalizedRefund],
    *,
    include_legacy: bool = False,
) -> Iterator[HistoryIssue]:
    """Compare every eligible version before selecting the latest per ID."""
    if not orders and not refunds and not include_legacy:
        return
    versions = (
        ["order"] * len(orders) + ["refund"] * len(refunds),
        [o.order_id for o in orders] + [r.refund_id for r in refunds],
        [o.updated_at for o in orders] + [r.updated_at for r in refunds],
    )
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            """
            SELECT a.source_type, a.source_id, a.source_updated_at, a.published_run_id
            FROM unnest(%s::text[], %s::text[], %s::timestamptz[], %s::text[]) AS i(kind, id, ts, hash)
            JOIN raw.accepted_versions a ON (a.source_type, a.source_id, a.source_updated_at) = (i.kind, i.id, i.ts)
            WHERE a.payload_hash <> i.hash
            """,
            (*versions, [o.payload_hash for o in orders] + [r.payload_hash for r in refunds]),
        )
        for source, key, stamp, run in cur:
            yield HistoryIssue("VERSION_CONFLICT", source, key, stamp.astimezone(timezone.utc).isoformat(), run)

        items = [(item, order.updated_at) for order in orders for item in order.items]
        if items:
            cur.execute(
                """
                SELECT owner.item_id, owner.order_id, i.order_id, i.pos, owner.first_known_run_id
                FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY AS i(item_id, order_id, pos)
                JOIN raw.item_owners owner USING (item_id)
                WHERE owner.order_id <> i.order_id
                """,
                ([item.item_id for item, _ in items], [item.order_id for item, _ in items]),
            )
            for key, owner, claimant, position, run in cur:
                # Preserve the claimant's exact version without transmitting a timestamp per item.
                stamp = items[position - 1][1]
                yield HistoryIssue(
                    "ITEM_OWNER_CONFLICT", "order_item", key, stamp.astimezone(timezone.utc).isoformat(),
                    run, owner, claimant,
                )

        if include_legacy:
            # Migration 004 froze observations, not reservations. Later publication
            # of the same key supersedes this uncertainty, regardless of hash.
            cur.execute(
                """
                SELECT DISTINCT i.kind, i.id, i.ts
                FROM unnest(%s::text[], %s::text[], %s::timestamptz[]) AS i(kind, id, ts)
                JOIN raw.records r ON (r.source_type, btrim(r.source_id), r.source_updated_at) = (i.kind, i.id, i.ts)
                JOIN raw.unverified_legacy u ON u.record_id = r.id
                WHERE NOT EXISTS (
                    SELECT 1 FROM raw.accepted_versions a
                    WHERE (a.source_type, a.source_id, a.source_updated_at) = (i.kind, i.id, i.ts)
                )
                """,
                versions,
            )
            for source, key, stamp in cur:
                yield HistoryIssue("UNVERIFIED_LEGACY", source, key, stamp.astimezone(timezone.utc).isoformat(), None)


def publication_issues(
    conn: psycopg.Connection[Any], *, order_ids: list[str] | None, refund_ids: list[str] | None,
) -> Iterator[HistoryIssue]:
    """Check current publications only, after ops.publication_guard validated their accepted keys."""
    with conn.cursor(row_factory=tuple_row) as cur:
        # The first observation may have failed or been deferred. Require an
        # intact observation by publication, never a successful first run.
        # A trimmed replay can coexist with a padded legacy ID. Use the
        # earliest matching observation across both spellings.
        cur.execute("""
            WITH current_versions AS (
                SELECT 'order' AS kind, order_id AS id, updated_at, payload_hash, published_run_id
                FROM stg.orders
                WHERE %(orders)s::text[] IS NULL OR order_id = ANY(%(orders)s)
                UNION ALL
                SELECT 'refund', refund_id, updated_at, payload_hash, published_run_id FROM stg.refunds
                WHERE %(refunds)s::text[] IS NULL OR refund_id = ANY(%(refunds)s)
            )
            SELECT DISTINCT ON (v.kind, v.id) v.kind, v.id, v.updated_at, v.published_run_id, v.payload_hash,
                   p.started_at < m.applied_at AS legacy, r.first_seen_run_id, r.payload
            FROM current_versions v
            JOIN ops.pipeline_runs p ON p.run_id = v.published_run_id
            LEFT JOIN raw.schema_migrations m ON m.version = 4
            LEFT JOIN raw.records r ON r.source_type = v.kind AND btrim(r.source_id) = v.id
                AND r.source_updated_at = v.updated_at AND r.payload_hash = v.payload_hash
            ORDER BY v.kind, v.id, r.first_seen_run_id, r.id
        """, {"orders": order_ids, "refunds": refund_ids})
        for kind, key, stamp, run, digest, legacy, first, payload in cur:
            if first is None:
                code = "MISSING_RAW" if legacy is False else "UNVERIFIED_LEGACY"
            elif first > run:
                code = "RAW_AFTER_PUBLICATION"
            elif canonical_payload_hash(payload) != digest:
                code = "RAW_PAYLOAD_MISMATCH"
            else:
                continue
            yield HistoryIssue(code, kind, key, stamp.astimezone(timezone.utc).isoformat(), run)

        # A line is rewritten with its order, while the owner's first run
        # survives replacement. Retired lines need not still be in staging.
        cur.execute("""
            SELECT i.item_id, o.updated_at, i.published_run_id,
                   CASE WHEN i.published_run_id <> o.published_run_id THEN 'ITEM_RUN_MISMATCH'
                        WHEN owner.item_id IS NULL THEN 'MISSING_ITEM_OWNER'
                        WHEN owner.order_id <> i.order_id THEN 'ITEM_OWNER_MISMATCH'
                        ELSE 'ITEM_OWNER_RUN_MISMATCH' END
            FROM stg.order_items i
            JOIN stg.orders o USING (order_id)
            LEFT JOIN raw.item_owners owner USING (item_id)
            LEFT JOIN ops.pipeline_runs p ON p.run_id = owner.first_known_run_id
            WHERE (%(orders)s::text[] IS NULL OR i.order_id = ANY(%(orders)s))
              AND (i.published_run_id <> o.published_run_id
               OR owner.order_id IS DISTINCT FROM i.order_id
               OR owner.first_known_run_id > i.published_run_id
               OR p.status IS DISTINCT FROM 'success'
               OR NOT EXISTS (
                   SELECT FROM raw.accepted_versions a
                   WHERE a.source_type = 'order' AND a.source_id = i.order_id
                     AND a.published_run_id = owner.first_known_run_id
               ))
            ORDER BY i.item_id
        """, {"orders": order_ids})
        for key, stamp, run, code in cur:
            yield HistoryIssue(code, "order_item", key, stamp.astimezone(timezone.utc).isoformat(), run)


def check_history(
    conn: psycopg.Connection[Any],
    orders: list[NormalizedOrder],
    refunds: list[NormalizedRefund],
) -> None:
    for issue in history_issues(conn, orders, refunds):
        error = VersionConflictError if issue.code == "VERSION_CONFLICT" else ValidationError
        raise error(issue.message(), entity_type=issue.source, entity_id=issue.id)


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
