"""Order keys and snapshot rules shared by the API, client and reconciliation."""

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from commerce_hub.core import ValidationError, canonical_payload_hash, parse_utc_timestamp, require_non_empty_str


class ApiContractError(RuntimeError):
    """A permanent API or pagination contract failure."""


class InvalidOrderTimestamp(ApiContractError):
    """An external API returned a bad row. Keep it for raw diagnostics only."""

    def __init__(self, order: dict[str, Any], oid: str):
        super().__init__(f"Invalid updated_at for order {oid!r}")
        self.order = order
        self.order_id = oid


def _order_id(order: dict[str, Any]) -> str:
    if not isinstance(order, dict):
        raise ApiContractError("Expected an order object")
    try:
        return require_non_empty_str(
            order.get("order_id"), field_name="order_id", entity_type="order", entity_id="<unknown>"
        )
    except ValidationError as exc:
        raise ApiContractError("Expected a non-empty order_id") from exc


def order_key(order: dict[str, Any]) -> tuple[datetime, str]:
    """Normalize only the index key. Raw history hashes the original payload."""
    oid = _order_id(order)
    try:
        stamp = parse_utc_timestamp(
            order.get("updated_at"), field_name="updated_at", entity_type="order", entity_id=oid
        )
    except ValidationError as exc:
        raise InvalidOrderTimestamp(order, oid) from exc
    return stamp, oid


class SnapshotError(ApiContractError):
    """An invalid source snapshot rejected before pagination."""

    CODES = ("INVALID_SNAPSHOT", "DUPLICATE_ORDER_ID", "VERSION_CONFLICT")
    FIELDS = ("orders.json", "order_id", "updated_at")

    def __init__(self, code: str, order_id: str | None = None, field: str = "orders.json"):
        super().__init__(f"{code} on {field}, order_id={order_id!r}")
        self.code = code
        self.order_id = order_id
        self.field = field

    def as_dict(self) -> dict[str, str | None]:
        return {"code": self.code, "order_id": self.order_id, "field": self.field}

    def source_summary(self, rows: list[dict[str, Any]] | None) -> dict[str, int | str | None]:
        """Count valid IDs across the whole file, even after the offending row."""
        ids = set()
        for row in rows or []:
            try:
                ids.add(_order_id(row))
            except ApiContractError:
                continue
        return {
            "rows": len(rows) if rows is not None else None,
            "distinct_ids": len(ids) if rows is not None else None,
            "error_code": self.code, "order_id": self.order_id, "field": self.field,
        }


def read_order_rows(path: Path) -> list[dict[str, Any]]:
    """Read the common file shape. Change files may contain multiple versions."""
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SnapshotError("INVALID_SNAPSHOT") from exc
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise SnapshotError("INVALID_SNAPSHOT")
    return rows


def index_snapshot(orders: list[dict[str, Any]]) -> dict[tuple[datetime, str], dict[str, Any]]:
    """Validate all source keys before pagination or cutoff filtering. Keep payloads intact."""
    if not isinstance(orders, list):
        raise SnapshotError("INVALID_SNAPSHOT")
    versions = {}
    ids = set()
    duplicate = None
    for order in orders:
        try:
            stamp, oid = order_key(order)
        except InvalidOrderTimestamp as exc:
            raise SnapshotError("INVALID_SNAPSHOT", exc.order_id, "updated_at") from exc
        except ApiContractError as exc:
            field = "order_id" if isinstance(order, dict) else "orders.json"
            raise SnapshotError("INVALID_SNAPSHOT", field=field) from exc
        # A version conflict takes precedence even if another version of this ID came first.
        if oid in ids:
            previous = versions.get((stamp, oid))
            if previous is not None and canonical_payload_hash(order) != canonical_payload_hash(previous):
                raise SnapshotError("VERSION_CONFLICT", oid, "updated_at")
            duplicate = duplicate or oid
        versions[stamp, oid] = order
        ids.add(oid)
    if duplicate is not None:
        raise SnapshotError("DUPLICATE_ORDER_ID", duplicate, "order_id")
    return versions
