"""Resilient HTTP client with finite retry, Retry-After, and keyset pagination checks."""

from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Callable

from commerce_hub.core import ValidationError, parse_utc_timestamp

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
NON_RETRYABLE_STATUS_CODES = frozenset({400, 401, 403, 404})


class ApiContractError(RuntimeError):
    """Raised on non-retryable HTTP 4xx contract/auth errors or invalid pagination."""


class InvalidOrderTimestamp(ApiContractError):
    """Keep the rejected order for raw diagnostics without accepting its page."""

    def __init__(self, order: dict[str, Any], reason: str):
        super().__init__(reason)
        self.order = order


class ApiRetryExhaustedError(RuntimeError):
    """Raised when finite retries are exhausted on transient errors."""


def _compute_backoff(
    attempt: int,
    *,
    base_delay: float = 0.5,
    max_delay: float = 30.0,
    retry_after: str | None = None,
    rng: random.Random | None = None,
) -> float:
    if retry_after is not None:
        try:
            ra = float(retry_after.strip())
            if ra >= 0:
                return min(ra, max_delay)
        except ValueError:
            pass
    rand = rng or random
    exp = min(max_delay, base_delay * (2**attempt))
    jitter = rand.uniform(0, exp * 0.25)
    return min(max_delay, exp + jitter)


class OrdersApiClient:
    """Paginated client for the Orders API."""

    def __init__(
        self,
        base_url: str,
        *,
        max_retries: int = 4,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
        timeout: float = 15.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.timeout = timeout
        self._sleep = sleep_fn
        self._opener = opener or urllib.request.urlopen

    def _get_json(self, url: str) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(url, method="GET")
            try:
                with self._opener(req, timeout=self.timeout) as resp:
                    status = getattr(resp, "status", 200)
                    body = resp.read().decode("utf-8")
                    if status >= 400:
                        raise urllib.error.HTTPError(url, status, "HTTP error", resp.headers, None)
                    return json.loads(body)
            except urllib.error.HTTPError as exc:
                code = exc.code
                if code in NON_RETRYABLE_STATUS_CODES or code not in RETRYABLE_STATUS_CODES:
                    raise ApiContractError(f"Non-retryable HTTP {code} from {url}") from exc
                last_error = exc
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if attempt < self.max_retries:
                    delay = _compute_backoff(
                        attempt,
                        base_delay=self.base_delay,
                        max_delay=self.max_delay,
                        retry_after=retry_after,
                    )
                    self._sleep(delay)
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                last_error = exc
                if attempt < self.max_retries:
                    delay = _compute_backoff(
                        attempt,
                        base_delay=self.base_delay,
                        max_delay=self.max_delay,
                    )
                    self._sleep(delay)

        raise ApiRetryExhaustedError(
            f"Exhausted {self.max_retries} retries calling {url}: {last_error}"
        ) from last_error

    def fetch_orders(
        self,
        *,
        lower: datetime,
        upper: datetime,
        page_size: int = 500,
    ) -> list[dict[str, Any]]:
        """Fetch all orders in [lower, upper) using keyset pagination."""
        all_orders: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        seen_order_ids: set[str] = set()
        cursor: str | None = None
        last_key: tuple[datetime, str] | None = None

        while True:
            params: dict[str, str] = {
                "lower": lower.isoformat(),
                "upper": upper.isoformat(),
                "limit": str(page_size),
            }
            if cursor is not None:
                params["cursor"] = cursor
            query = urllib.parse.urlencode(params)
            url = f"{self.base_url}/orders?{query}"

            payload = self._get_json(url)
            if not isinstance(payload, dict) or "next_cursor" not in payload:
                raise ApiContractError("Expected an orders page with an explicit next_cursor")
            next_cursor = payload["next_cursor"]
            if next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor.strip()):
                raise ApiContractError("next_cursor must be a non-empty string or null")
            page_orders = payload.get("orders")
            if not isinstance(page_orders, list):
                raise ApiContractError("API response missing 'orders' list")
            if not page_orders and next_cursor is not None:
                raise ApiContractError("Empty orders page cannot advance the cursor")

            for order in page_orders:
                if not isinstance(order, dict):
                    raise ApiContractError("Expected an order object")
                oid = order.get("order_id")
                if not isinstance(oid, str) or not oid.strip():
                    raise ApiContractError("Expected a non-empty order_id")
                oid = oid.strip()
                if oid in seen_order_ids:
                    raise ApiContractError(f"Duplicate order_id {oid!r} returned across pages")
                try:
                    updated_at = parse_utc_timestamp(
                        order.get("updated_at"), field_name="updated_at", entity_type="order", entity_id=oid
                    )
                except ValidationError as exc:
                    raise InvalidOrderTimestamp(order, f"Invalid updated_at for order {oid!r}: {exc}") from exc
                if not lower <= updated_at < upper:
                    raise ApiContractError(f"Order {oid!r} updated at {updated_at} outside [{lower}, {upper})")
                key = (updated_at, oid)
                if last_key is not None and key <= last_key:
                    raise ApiContractError(f"Orders out of sequence at {key}, previous key {last_key}")
                last_key = key
                seen_order_ids.add(oid)
                all_orders.append(order)

            if next_cursor is None:
                break
            if next_cursor in seen_cursors:
                raise ApiContractError(f"Repeated pagination cursor detected: {next_cursor}")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        return all_orders
