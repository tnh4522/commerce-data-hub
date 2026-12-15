"""Unit tests for Mock API pagination and HTTP client retry/error handling."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from typing import Any

from commerce_hub.http_client import ApiContractError, ApiRetryExhaustedError, OrdersApiClient
from commerce_hub.mock_api import create_server


@contextmanager
def _serve_snapshot(content: str):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "orders.json"
        path.write_text(content, encoding="utf-8")
        with create_server("127.0.0.1", 0, path) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_address[1]}"
            finally:
                server.shutdown()
                thread.join()


PAGE_SIZES = (1, 2, 499, 500, 501)
LOWER = datetime(2026, 10, 1, tzinfo=timezone.utc)
UPPER = datetime(2026, 10, 2, tzinfo=timezone.utc)


def _same_instant_orders():
    return [
        {"order_id": f"O{i:04d}", "updated_at": "2026-10-01T00:00:00Z" if i % 2 else "2026-10-01T07:00:00+07:00"}
        for i in range(1, 502)
    ]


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
    def test_501_normalized_keys_paginate_without_losing_or_rewriting_rows(self) -> None:
        rows = _same_instant_orders()
        rows[499]["order_id"] = " O0500 "
        with _serve_snapshot(json.dumps(list(reversed(rows)))) as url:
            client = OrdersApiClient(url)
            for size in PAGE_SIZES:
                with self.subTest(size=size):
                    fetched = client.fetch_orders(lower=LOWER, upper=UPPER, page_size=size)
                    self.assertEqual(fetched, rows)

    def test_boundary_conflicts_rejected_before_any_page_in_both_orders(self) -> None:
        rows = _same_instant_orders()
        changed = dict(rows[499], amount_cents=100, customer_id="private-marker")
        for pair in ([changed, rows[499]], [rows[499], changed]):
            with _serve_snapshot(json.dumps(rows[:499] + pair + rows[500:])) as url:
                for size in PAGE_SIZES:
                    with self.subTest(size=size, changed_first=pair[0] is changed):
                        with self.assertRaises(urllib.error.HTTPError) as err:
                            urllib.request.urlopen(f"{url}/orders?limit={size}", timeout=5)
                        with err.exception as response:
                            self.assertEqual(response.code, 422)
                            body = json.load(response)
                        self.assertEqual(body["code"], "VERSION_CONFLICT")
                        self.assertEqual(body["order_id"], "O0500")
                        self.assertNotIn("private-marker", str(body))

    def test_snapshot_rejection_codes_and_unhealthy_status(self) -> None:
        row = {"order_id": "A", "updated_at": "2026-10-01T00:00:00Z"}
        cases = [
            ("{", "INVALID_SNAPSHOT", None),
            ("{}", "INVALID_SNAPSHOT", None),
            ("[null]", "INVALID_SNAPSHOT", None),
            (json.dumps([dict(row, order_id=123)]), "INVALID_SNAPSHOT", None),
            (json.dumps([dict(row, updated_at="2026-10-01T00:00:00")]), "INVALID_SNAPSHOT", "A"),
            (json.dumps([dict(row, updated_at="0001-01-01T00:00:00+07:00")]), "INVALID_SNAPSHOT", "A"),
            (json.dumps([row, row]), "DUPLICATE_ORDER_ID", "A"),
            (json.dumps([row, dict(row, updated_at="2026-10-03T00:00:00Z")]), "DUPLICATE_ORDER_ID", "A"),
            (json.dumps([row, dict(row, order_id=" A ", updated_at="2026-10-01T07:00:00+07:00")]),
             "VERSION_CONFLICT", "A"),
        ]
        for content, code, oid in cases:
            with self.subTest(content=content), _serve_snapshot(content) as url:
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(url + "/health", timeout=5)
                with err.exception as response:
                    self.assertEqual(response.code, 503)
                    body = json.load(response)
                self.assertEqual((body["code"], body["order_id"]), (code, oid))
                client = OrdersApiClient(url, sleep_fn=lambda _: self.fail("Retried invalid snapshot"))
                with self.assertRaisesRegex(ApiContractError, code):
                    client.fetch_orders(lower=LOWER, upper=UPPER)

    def test_version_conflict_takes_precedence_over_duplicate_id(self) -> None:
        original = {"order_id": "A", "updated_at": "2026-10-01T00:00:00Z"}
        other_version = dict(original, updated_at="2026-10-02T00:00:00Z")
        conflict = dict(original, order_id=" A ", updated_at="2026-10-01T07:00:00+07:00")
        for rows in ([other_version, original, conflict], [conflict, other_version, original]):
            with _serve_snapshot(json.dumps(rows)) as url:
                with self.assertRaisesRegex(ApiContractError, "VERSION_CONFLICT"):
                    OrdersApiClient(url).fetch_orders(lower=LOWER, upper=UPPER)

    def _pages(self, *pages):
        responses = iter(pages)
        client = OrdersApiClient("http://example.invalid", opener=lambda *a, **kw: _FakeResponse(next(responses)))
        return client.fetch_orders(
            lower=datetime(2026, 1, 1, tzinfo=timezone.utc),
            upper=datetime(2026, 1, 2, tzinfo=timezone.utc),
            page_size=2,
        )

    def test_strict_page_shape_and_cursor(self) -> None:
        for payload in (
            [], {"orders": []}, {"orders": [], "next_cursor": "more"},
            {"orders": [None], "next_cursor": None},
            {"orders": [{"updated_at": "2026-01-01T00:00:00Z"}], "next_cursor": None},
            {"orders": [{"order_id": "A"}], "next_cursor": None},
            *({"orders": [{"order_id": "A", "updated_at": "2026-01-01T00:00:00Z"}], "next_cursor": cursor}
              for cursor in (0, False, {}, [], "", "   ")),
        ):
            with self.subTest(payload=payload), self.assertRaises(ApiContractError):
                self._pages(payload)
        self.assertEqual(self._pages({"orders": [], "next_cursor": None}), [])

    def test_exclusive_window_and_strict_order_across_pages(self) -> None:
        def order(oid, stamp="2026-01-01T00:00:00Z"):
            return {"order_id": oid, "updated_at": stamp}

        first = {"orders": [order("A"), order("B")], "next_cursor": "next"}
        last = {"orders": [order("C", "2026-01-01T07:00:00+07:00")], "next_cursor": None}
        self.assertEqual([o["order_id"] for o in self._pages(first, last)], ["A", "B", "C"])
        for stamp in ("2025-12-31T23:59:59Z", "2026-01-02T07:00:00+07:00", "2026-01-01", "invalid"):
            with self.subTest(stamp=stamp), self.assertRaises(ApiContractError):
                self._pages({"orders": [order("A", stamp)], "next_cursor": None})
        for batch in ([order("AA")], [order("C", "2026-01-01T01:00:00Z"), order("D")],
                      [order("A", "2026-01-01T02:00:00Z")]):
            with self.subTest(batch=batch), self.assertRaises(ApiContractError):
                self._pages(first, {"orders": batch, "next_cursor": None})

    def test_mock_api_keyset_pagination_no_missing_ids(self) -> None:
        orders = [
            {
                "order_id": f"ORD{i:04d}",
                "updated_at": f"2026-10-01T00:{i // 60:02d}:{i % 60:02d}Z",
            }
            for i in range(1, 26)
        ]
        with _serve_snapshot(json.dumps(orders)) as url:
            fetched = OrdersApiClient(url).fetch_orders(lower=LOWER, upper=UPPER, page_size=7)
            self.assertEqual(fetched, orders)

    def test_invalid_cursor_and_naive_window_return_bad_request(self) -> None:
        with _serve_snapshot("[]") as url:
            for query in ("cursor=e30=", "cursor=abc", "upper=2026-10-02T00:00:00"):
                with self.subTest(query=query):
                    with self.assertRaises(urllib.error.HTTPError) as err:
                        urllib.request.urlopen(f"{url}/orders?{query}", timeout=5)
                    with err.exception as response:
                        self.assertEqual(response.code, 400)

    def test_unknown_422_response_is_not_exposed_or_retried(self) -> None:
        def reject(req, **kwargs):
            raise urllib.error.HTTPError(req.full_url, 422, "Rejected", Message(), io.BytesIO(b"private-marker"))

        client = OrdersApiClient("http://example.invalid", opener=reject, sleep_fn=lambda _: self.fail("retry"))
        with self.assertRaisesRegex(ApiContractError, "HTTP 422") as caught:
            client.fetch_orders(lower=LOWER, upper=UPPER)
        self.assertNotIn("private-marker", str(caught.exception))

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
            return _FakeResponse({
                "orders": [{"order_id": "ORD1", "updated_at": "2026-01-01T01:00:00Z"}],
                "next_cursor": None,
            })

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
        pages = [
            {"orders": [{"order_id": oid, "updated_at": "2026-01-01T00:00:00Z"}], "next_cursor": "SAME"}
            for oid in ("A", "B")
        ]
        with self.assertRaisesRegex(ApiContractError, "Repeated pagination cursor"):
            self._pages(*pages)


if __name__ == "__main__":
    unittest.main()
