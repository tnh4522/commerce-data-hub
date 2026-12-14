"""Mock Orders API using Python standard library with keyset pagination."""

from __future__ import annotations

import base64
import json
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from commerce_hub.core import canonical_payload_hash, parse_utc_timestamp
from commerce_hub.orders_contract import ApiContractError, InvalidOrderTimestamp, SnapshotError, order_key


def _parse_iso(value: str) -> datetime:
    return parse_utc_timestamp(value, field_name="timestamp", entity_type="query", entity_id="orders")


def encode_cursor(updated_at: str, order_id: str) -> str:
    raw = json.dumps({"updated_at": updated_at, "order_id": order_id}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
    data = json.loads(raw)
    try:
        return order_key(data)
    except ApiContractError as exc:
        raise ValueError("Invalid orders cursor") from exc


class OrdersSnapshotStore:
    """Immutable in-memory snapshot of orders sorted by (updated_at, order_id)."""

    def __init__(self, orders: list[dict[str, Any]]) -> None:
        indexed: list[tuple[datetime, str, dict[str, Any]]] = []
        if not isinstance(orders, list):
            raise SnapshotError("INVALID_SNAPSHOT")
        # A repeated key can disappear behind a keyset cursor. Validate the
        # entire snapshot, including rows outside the current request window.
        seen: dict[str, tuple[datetime, dict[str, Any]]] = {}
        for order in orders:
            try:
                dt, oid = order_key(order)
            except InvalidOrderTimestamp as exc:
                raise SnapshotError("INVALID_SNAPSHOT", exc.order_id, "updated_at") from exc
            except ApiContractError as exc:
                field = "order_id" if isinstance(order, dict) else "orders.json"
                raise SnapshotError("INVALID_SNAPSHOT", field=field) from exc
            if oid in seen:
                previous_dt, previous = seen[oid]
                if dt == previous_dt and canonical_payload_hash(order) != canonical_payload_hash(previous):
                    raise SnapshotError("VERSION_CONFLICT", oid, "updated_at")
                raise SnapshotError("DUPLICATE_ORDER_ID", oid, "order_id")
            seen[oid] = dt, order
            indexed.append((dt, oid, order))
        indexed.sort(key=lambda item: (item[0], item[1]))
        self._items = indexed

    @classmethod
    def from_file(cls, path: Path) -> "OrdersSnapshotStore":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise SnapshotError("INVALID_SNAPSHOT") from exc
        return cls(data)

    @property
    def count(self) -> int:
        return len(self._items)

    def query(
        self,
        *,
        lower: datetime | None = None,
        upper: datetime | None = None,
        cursor: str | None = None,
        limit: int = 500,
    ) -> tuple[list[dict[str, Any]], str | None]:
        cursor_key: tuple[datetime, str] | None = None
        if cursor:
            cursor_key = decode_cursor(cursor)

        matched: list[dict[str, Any]] = []
        last_dt: datetime | None = None
        last_id: str | None = None
        has_more = False

        for dt, oid, order in self._items:
            if lower is not None and dt < lower:
                continue
            if upper is not None and dt >= upper:
                continue
            if cursor_key is not None and (dt, oid) <= cursor_key:
                continue
            if len(matched) < limit:
                matched.append(order)
                last_dt = dt
                last_id = oid
            else:
                has_more = True
                break

        next_cursor: str | None = None
        if has_more and last_dt is not None and last_id is not None:
            next_cursor = encode_cursor(last_dt.isoformat(), last_id)
        return matched, next_cursor


def make_handler(store: OrdersSnapshotStore | None, problem: dict[str, Any] | None = None) -> type[BaseHTTPRequestHandler]:
    class MockOrdersHandler(BaseHTTPRequestHandler):
        server_version = "CommerceMockAPI/0.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if headers:
                for k, v in headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path not in {"/health", "/orders"}:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            if problem is not None:
                status = HTTPStatus.SERVICE_UNAVAILABLE if parsed.path == "/health" else HTTPStatus.UNPROCESSABLE_ENTITY
                self._send_json(status, problem)
                return
            if store is None:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Missing orders.json; restart after restoring it"})
                return
            if parsed.path == "/health":
                self._send_json(HTTPStatus.OK, {"status": "ok", "orders": store.count})
                return

            params = parse_qs(parsed.query)
            try:
                lower = _parse_iso(params["lower"][0]) if "lower" in params else None
                upper = _parse_iso(params["upper"][0]) if "upper" in params else None
                cursor = params["cursor"][0] if "cursor" in params else None
                limit_raw = int(params["limit"][0]) if "limit" in params else 500
                if limit_raw < 1 or limit_raw > 5000:
                    raise ValueError("limit must be between 1 and 5000")
                orders, next_cursor = store.query(lower=lower, upper=upper, cursor=cursor, limit=limit_raw)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid window, cursor or limit"})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "orders": orders,
                    "next_cursor": next_cursor,
                },
            )

    return MockOrdersHandler


def create_server(host: str, port: int, orders_path: Path) -> ThreadingHTTPServer:
    try:
        handler = make_handler(OrdersSnapshotStore.from_file(orders_path))
    except FileNotFoundError:
        handler = make_handler(None)
    except SnapshotError as exc:
        handler = make_handler(None, exc.as_dict())
    return ThreadingHTTPServer((host, port), handler)


def serve_forever(host: str, port: int, data_dir: Path) -> None:
    orders_path = data_dir / "orders.json"
    server = create_server(host, port, orders_path)
    print(f"Mock Orders API listening on http://{host}:{port} (orders={orders_path})")
    try:
        server.serve_forever()
    finally:
        server.server_close()
