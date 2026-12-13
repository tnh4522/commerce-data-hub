"""Unit tests for Mock API pagination and HTTP client retry/error handling."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from typing import Any

from commerce_hub.http_client import ApiContractError, ApiRetryExhaustedError, OrdersApiClient
from commerce_hub.mock_api import create_server


class _FakeResponse:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self.status = status
        self.headers = Message()
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class HttpClientTests(unittest.TestCase):
    def test_mock_api_keyset_pagination_no_missing_ids(self) -> None:
        orders = [
            {
                "order_id": f"ORD{i:04d}",
                "updated_at": f"2026-10-01T00:{i // 60:02d}:{i % 60:02d}Z",
            }
            for i in range(1, 26)
        ]
        with tempfile.TemporaryDirectory() as tmp:
            orders_path = Path(tmp) / "orders.json"
            orders_path.write_text(json.dumps(orders), encoding="utf-8")
            server = create_server("127.0.0.1", 0, orders_path)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                client = OrdersApiClient(f"http://127.0.0.1:{port}")
                fetched = client.fetch_orders(
                    lower=datetime(2026, 10, 1, 0, 0, 0, tzinfo=timezone.utc),
                    upper=datetime(2026, 10, 2, 0, 0, 0, tzinfo=timezone.utc),
                    page_size=7,
                )
                self.assertEqual(len(fetched), 25)
                self.assertEqual({o["order_id"] for o in fetched}, {f"ORD{i:04d}" for i in range(1, 26)})
            finally:
                server.shutdown()
                server.server_close()

    def test_retry_on_429_with_retry_after_then_success(self) -> None:
        sleeps: list[float] = []
        calls = 0

        def fake_opener(req: Any, timeout: float = 15.0) -> _FakeResponse:
            nonlocal calls
            calls += 1
            if calls <= 2:
                hdrs = Message()
                hdrs["Retry-After"] = "2"
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b""))
            return _FakeResponse({"orders": [{"order_id": "ORD1"}], "next_cursor": None})

        client = OrdersApiClient(
            "http://example.invalid",
            max_retries=4,
            sleep_fn=sleeps.append,
            opener=fake_opener,
        )
        orders = client.fetch_orders(
            lower=datetime(2026, 1, 1, tzinfo=timezone.utc),
            upper=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        self.assertEqual(len(orders), 1)
        self.assertEqual(sleeps, [2.0, 2.0])

    def test_retry_exhausted_raises(self) -> None:
        sleeps: list[float] = []

        def always_503(req: Any, timeout: float = 15.0) -> _FakeResponse:
            raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", Message(), io.BytesIO(b""))

        client = OrdersApiClient(
            "http://example.invalid",
            max_retries=4,
            base_delay=0.01,
            sleep_fn=sleeps.append,
            opener=always_503,
        )
        with self.assertRaises(ApiRetryExhaustedError):
            client.fetch_orders(
                lower=datetime(2026, 1, 1, tzinfo=timezone.utc),
                upper=datetime(2026, 1, 2, tzinfo=timezone.utc),
            )
        self.assertEqual(len(sleeps), 4)

    def test_non_retryable_400_fails_immediately(self) -> None:
        sleeps: list[float] = []
        calls = 0

        def bad_400(req: Any, timeout: float = 15.0) -> _FakeResponse:
            nonlocal calls
            calls += 1
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", Message(), io.BytesIO(b""))

        client = OrdersApiClient(
            "http://example.invalid",
            max_retries=4,
            sleep_fn=sleeps.append,
            opener=bad_400,
        )
        with self.assertRaises(ApiContractError):
            client.fetch_orders(
                lower=datetime(2026, 1, 1, tzinfo=timezone.utc),
                upper=datetime(2026, 1, 2, tzinfo=timezone.utc),
            )
        self.assertEqual(calls, 1)
        self.assertEqual(sleeps, [])

    def test_repeated_cursor_detected(self) -> None:
        def looping_opener(req: Any, timeout: float = 15.0) -> _FakeResponse:
            return _FakeResponse({"orders": [], "next_cursor": "SAME_CURSOR"})

        client = OrdersApiClient("http://example.invalid", opener=looping_opener)
        with self.assertRaises(ApiContractError):
            client.fetch_orders(
                lower=datetime(2026, 1, 1, tzinfo=timezone.utc),
                upper=datetime(2026, 1, 2, tzinfo=timezone.utc),
            )


if __name__ == "__main__":
    unittest.main()
