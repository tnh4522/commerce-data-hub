"""Core data contracts, normalization, validation, versioning, and reference metrics."""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

VALID_CHANNELS = frozenset({"web", "marketplace"})
VALID_ORDER_STATUSES = frozenset({"paid", "pending", "cancelled"})
VALID_REFUND_STATUSES = frozenset({"succeeded", "pending", "failed"})
VALID_CURRENCIES = frozenset({"USD"})
WRITE_DIR = ".commerce-hub-write"
REFUND_CSV_FIELDS = [
    "refund_id",
    "order_id",
    "item_id",
    "currency",
    "status",
    "amount_cents",
    "refunded_at",
    "updated_at",
]


class ValidationError(ValueError):
    """Raised when a record violates the data contract."""

    def __init__(self, message: str, *, entity_type: str = "", entity_id: str = "") -> None:
        super().__init__(message)
        self.entity_type = entity_type
        self.entity_id = entity_id


class VersionConflictError(ValidationError):
    """Raised when the same (entity_id, updated_at) has a different payload hash."""


class PendingRefundMove(ValidationError):
    """Publishing the order now would leave a known refund move without its revision."""


@dataclass(frozen=True)
class NormalizedOrderItem:
    item_id: str
    order_id: str
    sku: str
    product_name: str
    quantity: int
    unit_price_cents: int
    discount_cents: int

    @property
    def line_gross_cents(self) -> int:
        return self.quantity * self.unit_price_cents

    @property
    def line_merchandise_cents(self) -> int:
        return self.line_gross_cents - self.discount_cents


@dataclass(frozen=True)
class NormalizedOrder:
    order_id: str
    customer_id: str
    channel: str
    status: str
    created_at: datetime
    paid_at: datetime | None
    updated_at: datetime
    currency: str
    shipping_cents: int
    tax_cents: int
    total_cents: int
    items: tuple[NormalizedOrderItem, ...]
    payload_hash: str
    raw_payload: dict[str, Any]

    @property
    def merchandise_cents(self) -> int:
        return sum(item.line_merchandise_cents for item in self.items)


@dataclass(frozen=True)
class NormalizedRefund:
    refund_id: str
    order_id: str
    item_id: str
    currency: str
    status: str
    amount_cents: int
    refunded_at: datetime
    updated_at: datetime
    payload_hash: str
    raw_payload: dict[str, Any]


def canonical_payload_hash(payload: dict[str, Any]) -> str:
    """Compute deterministic SHA-256 hash of a JSON-serializable payload."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_utc_timestamp(value: Any, *, field_name: str, entity_type: str, entity_id: str) -> datetime:
    """Parse an ISO 8601 timestamp with explicit timezone and convert to UTC."""
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            f"Missing or invalid timestamp '{field_name}'",
            entity_type=entity_type,
            entity_id=entity_id,
        )
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError(
            f"Invalid ISO 8601 timestamp '{field_name}': {value!r}",
            entity_type=entity_type,
            entity_id=entity_id,
        ) from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValidationError(
            f"Timestamp '{field_name}' must include timezone: {value!r}",
            entity_type=entity_type,
            entity_id=entity_id,
        )
    try:
        return dt.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValidationError(
            f"Timestamp '{field_name}' is outside the UTC range",
            entity_type=entity_type,
            entity_id=entity_id,
        ) from exc


def require_non_empty_str(value: Any, *, field_name: str, entity_type: str, entity_id: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(
            f"Field '{field_name}' must be a non-empty string",
            entity_type=entity_type,
            entity_id=entity_id,
        )
    return value.strip()


def require_int(
    value: Any,
    *,
    field_name: str,
    entity_type: str,
    entity_id: str,
    min_value: int = 0,
) -> int:
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.removeprefix("-").isdecimal():
            try:
                value = int(text)
            except ValueError:
                # Python can also reject excessively long decimal strings.
                pass
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(
            f"Field '{field_name}' must be an integer",
            entity_type=entity_type,
            entity_id=entity_id,
        )
    if value < min_value:
        raise ValidationError(
            f"Field '{field_name}' must be >= {min_value}, got {value}",
            entity_type=entity_type,
            entity_id=entity_id,
        )
    return value


def normalize_order(raw: dict[str, Any]) -> NormalizedOrder:
    """Validate and normalize a raw order dictionary."""
    order_id = require_non_empty_str(
        raw.get("order_id"), field_name="order_id", entity_type="order", entity_id="<unknown>"
    )

    customer_id = require_non_empty_str(
        raw.get("customer_id"), field_name="customer_id", entity_type="order", entity_id=order_id
    )
    channel = require_non_empty_str(
        raw.get("channel"), field_name="channel", entity_type="order", entity_id=order_id
    ).lower()
    if channel not in VALID_CHANNELS:
        raise ValidationError(
            f"Invalid channel {channel!r}; expected one of {sorted(VALID_CHANNELS)}",
            entity_type="order",
            entity_id=order_id,
        )

    status = require_non_empty_str(
        raw.get("status"), field_name="status", entity_type="order", entity_id=order_id
    ).lower()
    if status not in VALID_ORDER_STATUSES:
        raise ValidationError(
            f"Invalid order status {status!r}; expected one of {sorted(VALID_ORDER_STATUSES)}",
            entity_type="order",
            entity_id=order_id,
        )

    currency = require_non_empty_str(
        raw.get("currency"), field_name="currency", entity_type="order", entity_id=order_id
    ).upper()
    if currency not in VALID_CURRENCIES:
        raise ValidationError(
            f"Unsupported currency {currency!r}; expected one of {sorted(VALID_CURRENCIES)}",
            entity_type="order",
            entity_id=order_id,
        )

    created_at = parse_utc_timestamp(
        raw.get("created_at"), field_name="created_at", entity_type="order", entity_id=order_id
    )
    updated_at = parse_utc_timestamp(
        raw.get("updated_at"), field_name="updated_at", entity_type="order", entity_id=order_id
    )
    if updated_at < created_at:
        raise ValidationError(
            f"Order updated_at ({updated_at.isoformat()}) < created_at ({created_at.isoformat()})",
            entity_type="order",
            entity_id=order_id,
        )

    raw_paid_at = raw.get("paid_at")
    paid_at: datetime | None = None
    if status == "paid":
        paid_at = parse_utc_timestamp(
            raw_paid_at, field_name="paid_at", entity_type="order", entity_id=order_id
        )
        if not created_at <= paid_at <= updated_at:
            raise ValidationError(
                f"Order paid_at ({paid_at.isoformat()}) must be between "
                f"created_at ({created_at.isoformat()}) and updated_at ({updated_at.isoformat()})",
                entity_type="order",
                entity_id=order_id,
            )
    else:
        if raw_paid_at not in (None, ""):
            raise ValidationError(
                f"Non-paid order ({status}) must not have paid_at={raw_paid_at!r}",
                entity_type="order",
                entity_id=order_id,
            )

    shipping_cents = require_int(
        raw.get("shipping_cents"), field_name="shipping_cents", entity_type="order", entity_id=order_id, min_value=0
    )
    tax_cents = require_int(
        raw.get("tax_cents"), field_name="tax_cents", entity_type="order", entity_id=order_id, min_value=0
    )
    total_cents = require_int(
        raw.get("total_cents"), field_name="total_cents", entity_type="order", entity_id=order_id, min_value=0
    )

    raw_items = raw.get("items")
    if not isinstance(raw_items, list) or len(raw_items) == 0:
        raise ValidationError(
            "Order must contain at least one item",
            entity_type="order",
            entity_id=order_id,
        )

    items: list[NormalizedOrderItem] = []
    seen_item_ids: set[str] = set()
    for idx, raw_item in enumerate(raw_items):
        if not isinstance(raw_item, dict):
            raise ValidationError(
                f"Order item at index {idx} must be an object",
                entity_type="order",
                entity_id=order_id,
            )
        item_id = require_non_empty_str(
            raw_item.get("item_id"), field_name="item_id", entity_type="order_item", entity_id=order_id
        )
        if item_id in seen_item_ids:
            raise ValidationError(
                f"Duplicate item_id {item_id!r} in order {order_id}",
                entity_type="order",
                entity_id=order_id,
            )
        seen_item_ids.add(item_id)

        sku = require_non_empty_str(
            raw_item.get("sku"), field_name="sku", entity_type="order_item", entity_id=item_id
        )
        product_name = require_non_empty_str(
            raw_item.get("product_name"), field_name="product_name", entity_type="order_item", entity_id=item_id
        )
        quantity = require_int(
            raw_item.get("quantity"), field_name="quantity", entity_type="order_item", entity_id=item_id, min_value=1
        )
        unit_price_cents = require_int(
            raw_item.get("unit_price_cents"),
            field_name="unit_price_cents",
            entity_type="order_item",
            entity_id=item_id,
            min_value=0,
        )
        discount_cents = require_int(
            raw_item.get("discount_cents"),
            field_name="discount_cents",
            entity_type="order_item",
            entity_id=item_id,
            min_value=0,
        )
        line_gross = quantity * unit_price_cents
        if discount_cents > line_gross:
            raise ValidationError(
                f"Item {item_id} discount_cents ({discount_cents}) exceeds line gross ({line_gross})",
                entity_type="order_item",
                entity_id=item_id,
            )
        items.append(
            NormalizedOrderItem(
                item_id=item_id,
                order_id=order_id,
                sku=sku,
                product_name=product_name,
                quantity=quantity,
                unit_price_cents=unit_price_cents,
                discount_cents=discount_cents,
            )
        )

    expected_total = sum(i.line_merchandise_cents for i in items) + shipping_cents + tax_cents
    if total_cents != expected_total:
        raise ValidationError(
            f"Order {order_id} total_cents ({total_cents}) != expected ({expected_total})",
            entity_type="order",
            entity_id=order_id,
        )

    return NormalizedOrder(
        order_id=order_id,
        customer_id=customer_id,
        channel=channel,
        status=status,
        created_at=created_at,
        paid_at=paid_at,
        updated_at=updated_at,
        currency=currency,
        shipping_cents=shipping_cents,
        tax_cents=tax_cents,
        total_cents=total_cents,
        items=tuple(items),
        payload_hash=canonical_payload_hash(raw),
        raw_payload=raw,
    )


def read_refunds_csv(csv_path: Path) -> list[dict[str, Any]]:
    # A writer may have swapped the CSV but not yet published its manifest.
    marker = csv_path.parent / WRITE_DIR
    if marker.exists():
        raise ValueError(f"Dataset write in progress or interrupted: {marker}")
    with csv_path.open("r", newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh, strict=True)
        if sorted(reader.fieldnames or []) != sorted(REFUND_CSV_FIELDS):
            raise ValueError(f"Invalid refunds CSV header. Expected {', '.join(REFUND_CSV_FIELDS)}")
        rows = list(reader)
        if any(None in row or None in row.values() for row in rows):
            raise ValueError("Refund CSV row does not match header")
        return rows


def normalize_refund(raw: dict[str, Any]) -> NormalizedRefund:
    """Validate and normalize a raw refund row dictionary."""
    refund_id = str(raw.get("refund_id") or "").strip()
    if not refund_id:
        raise ValidationError("Refund missing 'refund_id'", entity_type="refund", entity_id="<unknown>")

    order_id = require_non_empty_str(
        raw.get("order_id"), field_name="order_id", entity_type="refund", entity_id=refund_id
    )
    item_id = require_non_empty_str(
        raw.get("item_id"), field_name="item_id", entity_type="refund", entity_id=refund_id
    )
    currency = require_non_empty_str(
        raw.get("currency"), field_name="currency", entity_type="refund", entity_id=refund_id
    ).upper()
    if currency not in VALID_CURRENCIES:
        raise ValidationError(
            f"Unsupported refund currency {currency!r}",
            entity_type="refund",
            entity_id=refund_id,
        )

    status = require_non_empty_str(
        raw.get("status"), field_name="status", entity_type="refund", entity_id=refund_id
    ).lower()
    if status not in VALID_REFUND_STATUSES:
        raise ValidationError(
            f"Invalid refund status {status!r}; expected one of {sorted(VALID_REFUND_STATUSES)}",
            entity_type="refund",
            entity_id=refund_id,
        )

    amount_cents = require_int(
        raw.get("amount_cents"), field_name="amount_cents", entity_type="refund", entity_id=refund_id, min_value=1
    )
    refunded_at = parse_utc_timestamp(
        raw.get("refunded_at"), field_name="refunded_at", entity_type="refund", entity_id=refund_id
    )
    updated_at = parse_utc_timestamp(
        raw.get("updated_at"), field_name="updated_at", entity_type="refund", entity_id=refund_id
    )
    if updated_at < refunded_at:
        raise ValidationError(
            f"Refund {refund_id} updated_at ({updated_at.isoformat()}) < refunded_at ({refunded_at.isoformat()})",
            entity_type="refund",
            entity_id=refund_id,
        )

    return NormalizedRefund(
        refund_id=refund_id,
        order_id=order_id,
        item_id=item_id,
        currency=currency,
        status=status,
        amount_cents=amount_cents,
        refunded_at=refunded_at,
        updated_at=updated_at,
        payload_hash=canonical_payload_hash(raw),
        raw_payload=raw,
    )


def _select_latest[T: (NormalizedOrder, NormalizedRefund)](records: list[T]) -> dict[str, T]:
    """Check every version, even when a newer one appeared earlier in the batch."""
    seen: dict[tuple[str, datetime], str] = {}
    latest: dict[str, T] = {}
    for record in records:
        if isinstance(record, NormalizedOrder):
            entity_type, entity_id = "order", record.order_id
        else:
            entity_type, entity_id = "refund", record.refund_id
        key = (entity_id, record.updated_at)
        if seen.setdefault(key, record.payload_hash) != record.payload_hash:
            raise VersionConflictError(
                f"Version conflict on {entity_type} {entity_id} at {record.updated_at.isoformat()}",
                entity_type=entity_type,
                entity_id=entity_id,
            )
        if entity_id not in latest or record.updated_at > latest[entity_id].updated_at:
            latest[entity_id] = record
    return latest


def select_latest_orders(records: list[NormalizedOrder]) -> dict[str, NormalizedOrder]:
    latest = _select_latest(records)
    # Check previous snapshots too, even when the latest order dropped a line.
    owners: dict[str, str] = {}
    for order in records:
        for item in order.items:
            owner = owners.setdefault(item.item_id, order.order_id)
            if owner != order.order_id:
                raise ValidationError(
                    f"Item {item.item_id} belongs to both {owner} and {order.order_id}",
                    entity_type="order_item",
                    entity_id=item.item_id,
                )
    # Only current lines define the fixed demo catalog, across every channel.
    labels: dict[str, str] = {}
    for order in latest.values():
        for item in order.items:
            if labels.setdefault(item.sku, item.product_name) != item.product_name:
                raise ValidationError(
                    f"Conflicting product_name for SKU {item.sku} on item {item.item_id}",
                    entity_type="order_item", entity_id=item.item_id,
                )
    return latest


def select_latest_refunds(records: list[NormalizedRefund]) -> dict[str, NormalizedRefund]:
    latest = _select_latest(records)
    # A correction can target another line, but the refund belongs to one order.
    for refund in records:
        current = latest[refund.refund_id]
        if refund.order_id != current.order_id:
            raise ValidationError(
                f"Refund {refund.refund_id} cannot move from order {refund.order_id} to {current.order_id}",
                entity_type="refund",
                entity_id=refund.refund_id,
            )
    return latest


def validate_pending_refund_moves(
    orders_to_publish: list[NormalizedOrder],
    refunds_at_cutoff: dict[str, NormalizedRefund],
    pending: list[NormalizedRefund],
) -> None:
    """Keep a matching order revision available until its refund can move with it."""
    if not pending or not orders_to_publish:
        return
    targets = {order.order_id: {item.item_id for item in order.items} for order in orders_to_publish}
    # A later CSV correction may cancel an earlier move. Consider only the
    # newest timestamp per affected refund, retaining ties to detect conflicts.
    newest: dict[str, list[NormalizedRefund]] = {}
    for row in pending:
        current = refunds_at_cutoff.get(row.refund_id)
        if not current or current.order_id not in targets or row.updated_at <= current.updated_at:
            continue
        versions = newest.get(row.refund_id)
        if not versions or row.updated_at > versions[0].updated_at:
            newest[row.refund_id] = [row]
        elif row.updated_at == versions[0].updated_at:
            versions.append(row)

    moves = []
    for key, versions in newest.items():
        current = refunds_at_cutoff[key]
        if all(r.order_id == current.order_id and r.item_id == current.item_id for r in versions):
            continue  # Amount/status changes are validated only once eligible.
        row = select_latest_refunds([current, *versions])[key]
        # A target absent from this order needs a different revision anyway.
        if row.item_id != current.item_id and row.item_id in targets[row.order_id]:
            moves.append(row)
    if moves:
        # One retry must clear every known move, even across multiple orders.
        move = max(moves, key=lambda r: (r.updated_at, r.refund_id))
        current = refunds_at_cutoff[move.refund_id]
        raise PendingRefundMove(
            f"Holding batch. Pending refund moves: {len(moves)}. Refund {move.refund_id} "
            f"on order {move.order_id} moves from {current.item_id} to {move.item_id}. "
            f"Retry the order and refund together with upper > {move.updated_at.isoformat()}",
            entity_type="refund", entity_id=move.refund_id,
        )


def validate_refunds_against_orders(
    orders_by_id: dict[str, NormalizedOrder],
    refunds_by_id: dict[str, NormalizedRefund],
) -> None:
    """Enforce referential integrity, payment state, timing, and no over-refund per item."""
    item_map: dict[str, tuple[NormalizedOrder, NormalizedOrderItem]] = {}
    for order in orders_by_id.values():
        for item in order.items:
            item_map[item.item_id] = (order, item)

    succeeded_by_item: dict[str, int] = {}
    for refund in refunds_by_id.values():
        order = orders_by_id.get(refund.order_id)
        if order is None:
            raise ValidationError(
                f"Orphan refund {refund.refund_id}: order {refund.order_id} not found",
                entity_type="refund",
                entity_id=refund.refund_id,
            )
        if order.status != "paid" or order.paid_at is None:
            raise ValidationError(
                f"Refund {refund.refund_id} references non-paid order {order.order_id} (status={order.status})",
                entity_type="refund",
                entity_id=refund.refund_id,
            )
        item_entry = item_map.get(refund.item_id)
        if item_entry is None or item_entry[0].order_id != refund.order_id:
            raise ValidationError(
                f"Refund {refund.refund_id} references item {refund.item_id} not in order {refund.order_id}",
                entity_type="refund",
                entity_id=refund.refund_id,
            )
        if refund.currency != order.currency:
            raise ValidationError(
                f"Refund {refund.refund_id} currency {refund.currency} != order currency {order.currency}",
                entity_type="refund",
                entity_id=refund.refund_id,
            )
        if refund.refunded_at < order.paid_at:
            raise ValidationError(
                f"Refund {refund.refund_id} refunded_at ({refund.refunded_at.isoformat()}) < paid_at ({order.paid_at.isoformat()})",
                entity_type="refund",
                entity_id=refund.refund_id,
            )
        if refund.status == "succeeded":
            succeeded_by_item[refund.item_id] = succeeded_by_item.get(refund.item_id, 0) + refund.amount_cents

    for item_id, total_refunded in succeeded_by_item.items():
        _, item = item_map[item_id]
        if total_refunded > item.line_merchandise_cents:
            raise ValidationError(
                f"Over-refund on item {item_id}: succeeded refunds ({total_refunded}) > line merchandise ({item.line_merchandise_cents})",
                entity_type="order_item",
                entity_id=item_id,
            )


def to_vn_date(dt: datetime) -> str:
    """Convert a timezone-aware datetime to YYYY-MM-DD in Asia/Ho_Chi_Minh."""
    return dt.astimezone(VN_TZ).date().isoformat()


def compute_reference_metrics(
    orders: list[NormalizedOrder],
    refunds: list[NormalizedRefund],
) -> dict[str, Any]:
    """Independent Python reference calculation for event-day, cohort, and product KPIs."""
    orders_by_id = select_latest_orders(orders)
    refunds_by_id = select_latest_refunds(refunds)
    validate_refunds_against_orders(orders_by_id, refunds_by_id)

    paid_orders = {oid: o for oid, o in orders_by_id.items() if o.status == "paid"}
    succeeded_refunds = [r for r in refunds_by_id.values() if r.status == "succeeded"]

    refunds_by_order: dict[str, int] = {}
    refunds_by_item: dict[str, int] = {}
    for r in succeeded_refunds:
        refunds_by_order[r.order_id] = refunds_by_order.get(r.order_id, 0) + r.amount_cents
        refunds_by_item[r.item_id] = refunds_by_item.get(r.item_id, 0) + r.amount_cents

    # Event-day sales: (vn_date, channel, currency)
    daily_sales: dict[tuple[str, str, str], dict[str, int]] = {}
    for o in paid_orders.values():
        assert o.paid_at is not None
        key = (to_vn_date(o.paid_at), o.channel, o.currency)
        bucket = daily_sales.setdefault(
            key,
            {"paid_orders": 0, "merchandise_sales_cents": 0, "refunds_cents": 0, "event_net_sales_cents": 0},
        )
        bucket["paid_orders"] += 1
        bucket["merchandise_sales_cents"] += o.merchandise_cents

    for r in succeeded_refunds:
        o = paid_orders[r.order_id]
        key = (to_vn_date(r.refunded_at), o.channel, r.currency)
        bucket = daily_sales.setdefault(
            key,
            {"paid_orders": 0, "merchandise_sales_cents": 0, "refunds_cents": 0, "event_net_sales_cents": 0},
        )
        bucket["refunds_cents"] += r.amount_cents

    for bucket in daily_sales.values():
        bucket["event_net_sales_cents"] = bucket["merchandise_sales_cents"] - bucket["refunds_cents"]

    # Paid-order cohorts: (paid_vn_date, channel, currency)
    cohorts: dict[tuple[str, str, str], dict[str, Any]] = {}
    for o in paid_orders.values():
        assert o.paid_at is not None
        key = (to_vn_date(o.paid_at), o.channel, o.currency)
        bucket = cohorts.setdefault(
            key,
            {
                "paid_orders": 0,
                "refunded_orders": 0,
                "merchandise_sales_cents": 0,
                "known_refunds_cents": 0,
                "cohort_net_sales_cents": 0,
            },
        )
        order_refund = refunds_by_order.get(o.order_id, 0)
        bucket["paid_orders"] += 1
        if order_refund > 0:
            bucket["refunded_orders"] += 1
        bucket["merchandise_sales_cents"] += o.merchandise_cents
        bucket["known_refunds_cents"] += order_refund
        bucket["cohort_net_sales_cents"] += o.merchandise_cents - order_refund

    for bucket in cohorts.values():
        n = bucket["paid_orders"]
        bucket["pre_refund_aov_cents"] = (
            (Decimal(bucket["merchandise_sales_cents"]) / Decimal(n)) if n > 0 else None
        )
        bucket["post_refund_aov_cents"] = (
            (Decimal(bucket["cohort_net_sales_cents"]) / Decimal(n)) if n > 0 else None
        )
        bucket["refunded_order_rate"] = (
            (Decimal(bucket["refunded_orders"]) / Decimal(n)) if n > 0 else None
        )

    # Product sales: (paid_vn_date, channel, currency, sku)
    product_sales: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for o in paid_orders.values():
        assert o.paid_at is not None
        paid_date = to_vn_date(o.paid_at)
        seen_skus_in_order: set[str] = set()
        for item in o.items:
            key = (paid_date, o.channel, o.currency, item.sku)
            bucket = product_sales.setdefault(
                key,
                {
                    "product_name": item.product_name,
                    "units_sold": 0,
                    "order_count": 0,
                    "merchandise_sales_cents": 0,
                    "known_refunds_cents": 0,
                    "cohort_net_sales_cents": 0,
                },
            )
            item_refund = refunds_by_item.get(item.item_id, 0)
            bucket["units_sold"] += item.quantity
            if item.sku not in seen_skus_in_order:
                bucket["order_count"] += 1
                seen_skus_in_order.add(item.sku)
            bucket["merchandise_sales_cents"] += item.line_merchandise_cents
            bucket["known_refunds_cents"] += item_refund
            bucket["cohort_net_sales_cents"] += item.line_merchandise_cents - item_refund

    total_merchandise = sum(o.merchandise_cents for o in paid_orders.values())
    total_shipping = sum(o.shipping_cents for o in paid_orders.values())
    total_tax = sum(o.tax_cents for o in paid_orders.values())
    total_order = sum(o.total_cents for o in paid_orders.values())
    total_refunds = sum(r.amount_cents for r in succeeded_refunds)

    return {
        "totals": {
            "total_orders": len(orders_by_id),
            "paid_orders": len(paid_orders),
            "total_merchandise_cents": total_merchandise,
            "total_shipping_cents": total_shipping,
            "total_tax_cents": total_tax,
            "total_order_cents": total_order,
            "total_succeeded_refund_cents": total_refunds,
            "net_sales_cents": total_merchandise - total_refunds,
            "refunded_orders": sum(1 for oid in paid_orders if refunds_by_order.get(oid, 0) > 0),
        },
        "daily_sales": daily_sales,
        "cohorts": cohorts,
        "product_sales": product_sales,
    }
