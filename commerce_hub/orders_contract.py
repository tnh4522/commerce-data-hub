"""Orders API keys and contract errors shared by the mock server and client."""

from datetime import datetime
from typing import Any

from commerce_hub.core import ValidationError, parse_utc_timestamp, require_non_empty_str


class ApiContractError(RuntimeError):
    """A permanent API or pagination contract failure."""


class InvalidOrderTimestamp(ApiContractError):
    """An external API returned a bad row. Keep it for raw diagnostics only."""

    def __init__(self, order: dict[str, Any], oid: str):
        super().__init__(f"Invalid updated_at for order {oid!r}")
        self.order = order
        self.order_id = oid


def order_key(order: dict[str, Any]) -> tuple[datetime, str]:
    """Normalize only the index key. Raw history hashes the original payload."""
    if not isinstance(order, dict):
        raise ApiContractError("Expected an order object")
    try:
        oid = require_non_empty_str(
            order.get("order_id"), field_name="order_id", entity_type="order", entity_id="<unknown>"
        )
    except ValidationError as exc:
        raise ApiContractError("Expected a non-empty order_id") from exc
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
