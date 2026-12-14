"""Synthetic dataset generator for orders, refunds CSV, late arrivals, and manifest."""

from __future__ import annotations

import csv
import json
import os
import random
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from commerce_hub.core import (
    REFUND_CSV_FIELDS,
    WRITE_DIR,
    compute_reference_metrics,
    normalize_order,
    normalize_refund,
    parse_utc_timestamp,
    read_refunds_csv,
)

DATA_FILES = ("orders.json", "refunds.csv", "manifest.json")


class RecoveryRequired(OSError):
    """An interrupted publication needs its backups kept for recovery."""


@contextmanager
def _workspace(directory: Path) -> Iterator[Path]:
    # Exclusive directory creation serializes cooperating writers. Staging on
    # the same filesystem also lets us publish without cross-device copies.
    work = directory / WRITE_DIR
    try:
        work.mkdir()
    except FileExistsError as exc:
        raise RecoveryRequired(f"Write in progress or interrupted. Inspect {work} before retrying.") from exc
    try:
        yield work
    except RecoveryRequired:
        raise
    except BaseException:
        shutil.rmtree(work)
        raise
    else:
        shutil.rmtree(work)


CATALOG: list[tuple[str, str, int]] = [
    ("SKU-001", "Wireless Mechanical Keyboard", 8900),
    ("SKU-002", "Ergonomic Vertical Mouse", 4500),
    ("SKU-003", "USB-C Multiport Hub", 3200),
    ("SKU-004", "27-inch 4K Monitor Stand", 5400),
    ("SKU-005", "Noise-Cancelling Headphones", 14900),
    ("SKU-006", "Laptop Sleeve 14-inch", 2400),
    ("SKU-007", "Desk Mat Wool Felt", 1900),
    ("SKU-008", "Webcam 1080p Pro", 6500),
    ("SKU-009", "LED Monitor Light Bar", 3800),
    ("SKU-010", "Portable SSD 1TB", 9500),
    ("SKU-011", "Braided USB-C Cable 2m", 1200),
    ("SKU-012", "Aluminum Laptop Riser", 4100),
    ("SKU-013", "Bluetooth Speaker Mini", 3600),
    ("SKU-014", "Smart Plug 2-Pack", 2200),
    ("SKU-015", "Blue Light Glasses", 2800),
    ("SKU-016", "Microphone Boom Arm", 4900),
    ("SKU-017", "Condenser USB Mic", 7900),
    ("SKU-018", "Cable Management Tray", 2600),
    ("SKU-019", "GaN Fast Charger 65W", 3500),
    ("SKU-020", "Travel Tech Organizer", 2900),
]


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_dataset(
    output_dir: Path,
    *,
    num_orders: int = 10_000,
    seed: int = 20261213,
    start_date: datetime | None = None,
) -> dict[str, Any]:
    """Publish a verified dataset without replacing any existing file."""
    output_dir.mkdir(parents=True, exist_ok=True)
    with _workspace(output_dir) as work:
        existing = [name for name in DATA_FILES if os.path.lexists(output_dir / name)]
        if existing:
            raise FileExistsError(
                f"Refusing to overwrite {', '.join(existing)} in {output_dir}. "
                "Use an empty directory: python -m commerce_hub generate --data-dir data-new"
            )
        orders, refunds = _generate_rows(num_orders, seed, start_date)
        (work / "orders.json").write_text(json.dumps(orders, indent=2), encoding="utf-8")
        manifest = _stage_refunds(work, work / "orders.json", orders, refunds, seed=seed)
        published = []
        try:
            for name in DATA_FILES:
                # Unlike replace(), link() fails even if a file appears after preflight.
                os.link(work / name, output_dir / name)
                published.append(name)
        except BaseException:
            for name in reversed(published):
                target = output_dir / name
                if target.exists() and target.samefile(work / name):
                    target.unlink()
            raise
        return manifest


def _generate_rows(num_orders: int, seed: int, start_date: datetime | None) -> tuple[list[dict], list[dict]]:
    rng = random.Random(seed)

    base_start = start_date or datetime(2026, 9, 1, 0, 0, 0, tzinfo=timezone.utc)
    orders: list[dict[str, Any]] = []
    refunds: list[dict[str, Any]] = []

    item_seq = 1
    refund_seq = 1

    for idx in range(1, num_orders + 1):
        order_id = f"ORD{idx:06d}"
        customer_id = f"CUST{rng.randint(1, max(100, num_orders // 4)):05d}"
        channel = "web" if rng.random() < 0.62 else "marketplace"

        roll = rng.random()
        if roll < 0.85:
            status = "paid"
        elif roll < 0.93:
            status = "pending"
        else:
            status = "cancelled"

        # Spread across 60 days, including UTC late-evening hours (17:00-23:59Z)
        day_offset = rng.randint(0, 59)
        hour = rng.randint(0, 23)
        minute = rng.randint(0, 59)
        second = rng.randint(0, 59)
        created_at = base_start + timedelta(days=day_offset, hours=hour, minutes=minute, seconds=second)

        if status == "paid":
            paid_at_dt = created_at + timedelta(minutes=rng.randint(1, 45))
            paid_at: str | None = _iso(paid_at_dt)
            updated_at_dt = paid_at_dt + timedelta(minutes=rng.randint(0, 30))
        else:
            paid_at_dt = None
            paid_at = None
            updated_at_dt = created_at + timedelta(minutes=rng.randint(5, 180))

        num_items = rng.choices([1, 2, 3, 4], weights=[55, 28, 12, 5])[0]
        chosen_skus = rng.sample(CATALOG, k=num_items)
        items: list[dict[str, Any]] = []
        merchandise_sum = 0

        for sku, product_name, unit_price in chosen_skus:
            qty = rng.choices([1, 2, 3], weights=[75, 20, 5])[0]
            line_gross = qty * unit_price
            discount = 0
            if rng.random() < 0.22:
                discount = min(line_gross, rng.choice([200, 300, 500, 1000]))
            line_merch = line_gross - discount
            merchandise_sum += line_merch

            items.append(
                {
                    "item_id": f"ITM{item_seq:07d}",
                    "sku": sku,
                    "product_name": product_name,
                    "quantity": qty,
                    "unit_price_cents": unit_price,
                    "discount_cents": discount,
                }
            )
            item_seq += 1

        shipping_cents = 0 if merchandise_sum >= 10000 else rng.choice([0, 499, 799])
        tax_cents = round(merchandise_sum * 0.08)
        total_cents = merchandise_sum + shipping_cents + tax_cents

        order_dict: dict[str, Any] = {
            "order_id": order_id,
            "customer_id": customer_id,
            "channel": channel,
            "status": status,
            "created_at": _iso(created_at),
            "paid_at": paid_at,
            "updated_at": _iso(updated_at_dt),
            "currency": "USD",
            "shipping_cents": shipping_cents,
            "tax_cents": tax_cents,
            "total_cents": total_cents,
            "items": items,
        }
        orders.append(order_dict)

        # Generate refunds for ~10% of paid orders
        if status == "paid" and paid_at_dt is not None and rng.random() < 0.10:
            target_item = rng.choice(items)
            max_refundable = (
                target_item["quantity"] * target_item["unit_price_cents"] - target_item["discount_cents"]
            )
            if max_refundable > 0:
                # Some partial refunds, some full line refunds
                if rng.random() < 0.5 and max_refundable >= 200:
                    amount = max(100, (max_refundable // 2 // 100) * 100)
                else:
                    amount = max_refundable
                refund_status = rng.choices(["succeeded", "pending", "failed"], weights=[82, 10, 8])[0]
                refund_delay = timedelta(days=rng.randint(1, 14), hours=rng.randint(0, 23))
                refunded_at_dt = paid_at_dt + refund_delay
                ref_updated_dt = refunded_at_dt + timedelta(minutes=rng.randint(1, 60))
                refunds.append(
                    {
                        "refund_id": f"REF{refund_seq:06d}",
                        "order_id": order_id,
                        "item_id": target_item["item_id"],
                        "currency": "USD",
                        "status": refund_status,
                        "amount_cents": amount,
                        "refunded_at": _iso(refunded_at_dt),
                        "updated_at": _iso(ref_updated_dt),
                    }
                )
                refund_seq += 1

    return orders, refunds


def _write_refunds_csv(path: Path, refunds: list[dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=REFUND_CSV_FIELDS)
        writer.writeheader()
        for row in refunds:
            writer.writerow(row)


def build_manifest(orders: list[dict[str, Any]], refunds: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute control totals manifest from raw orders and refunds."""
    norm_orders = [normalize_order(o) for o in orders]
    norm_refunds = [normalize_refund(r) for r in refunds]
    metrics = compute_reference_metrics(norm_orders, norm_refunds)
    totals = metrics["totals"]
    return {
        "generated_at": _iso(datetime.now(timezone.utc)),
        "order_count": totals["total_orders"],
        "paid_order_count": totals["paid_orders"],
        "refund_row_count": len(refunds),
        "refunded_order_count": totals["refunded_orders"],
        "total_merchandise_cents": totals["total_merchandise_cents"],
        "total_shipping_cents": totals["total_shipping_cents"],
        "total_tax_cents": totals["total_tax_cents"],
        "total_order_cents": totals["total_order_cents"],
        "total_succeeded_refund_cents": totals["total_succeeded_refund_cents"],
        "net_sales_cents": totals["net_sales_cents"],
    }


def _read_verified(orders_path: Path, directory: Path) -> tuple[list[dict], list[dict]]:
    orders = json.loads(orders_path.read_text(encoding="utf-8"))
    if not isinstance(orders, list) or not all(isinstance(order, dict) for order in orders):
        raise ValueError("Invalid orders.json")
    refunds = read_refunds_csv(directory / "refunds.csv")
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Invalid manifest.json")
    parse_utc_timestamp(
        manifest.get("generated_at"), field_name="generated_at", entity_type="manifest", entity_id="manifest.json"
    )
    for name, value in build_manifest(orders, refunds).items():
        if name != "generated_at" and (type(manifest.get(name)) is not int or manifest[name] != value):
            raise ValueError(f"manifest.json does not match the dataset: {name}")
    return orders, refunds


def _stage_refunds(work: Path, orders_path: Path, orders: list[dict], refunds: list[dict],
                   *, seed: int | None = None) -> dict:
    _write_refunds_csv(work / "refunds.csv", refunds)
    manifest = build_manifest(orders, refunds)
    # Only a pristine export can be reproduced from one seed.
    if seed is not None:
        manifest["seed"] = seed
    (work / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    _read_verified(orders_path, work)
    return manifest


def append_late_refunds(
    data_dir: Path,
    *,
    count: int = 5,
    seed: int = 9999,
) -> list[dict[str, Any]]:
    """Append late-arriving succeeded refunds to refunds.csv and update manifest.json."""
    with _workspace(data_dir) as work:
        for name in DATA_FILES:
            path = data_dir / name
            if not path.exists():
                raise FileNotFoundError(f"Missing dataset file: {path}")
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Expected a regular dataset file: {path}")
        orders_path = data_dir / "orders.json"
        previous = work / "previous"
        previous.mkdir()
        for name in ("refunds.csv", "manifest.json"):
            shutil.copy2(data_dir / name, previous / name)
        orders, refunds = _read_verified(orders_path, previous)
        added = _append_rows(orders, refunds, count, seed)
        if not added:
            return []
        _stage_refunds(work, orders_path, orders, refunds)

        # Each replacement is atomic, but the pair is not. Publish manifest last.
        os.replace(work / "refunds.csv", data_dir / "refunds.csv")
        try:
            os.replace(work / "manifest.json", data_dir / "manifest.json")
        except BaseException:
            try:
                os.replace(previous / "refunds.csv", data_dir / "refunds.csv")
            except OSError as exc:
                raise RecoveryRequired(f"Rollback failed. Restore both files from {previous}") from exc
            raise
        return added


def _append_rows(orders: list[dict], refunds: list[dict], count: int, seed: int) -> list[dict]:

    refunded_by_item: dict[str, int] = {}
    max_ref_num = 0
    for r in refunds:
        if r["refund_id"].startswith("REF") and r["refund_id"][3:].isdigit():
            max_ref_num = max(max_ref_num, int(r["refund_id"][3:]))
        if r["status"] == "succeeded":
            refunded_by_item[r["item_id"]] = refunded_by_item.get(r["item_id"], 0) + int(r["amount_cents"])

    rng = random.Random(seed)
    paid_orders = [o for o in orders if o["status"] == "paid"]
    rng.shuffle(paid_orders)

    added: list[dict[str, Any]] = []
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)

    for order in paid_orders:
        if len(added) >= count:
            break
        paid_at_dt = datetime.fromisoformat(order["paid_at"].replace("Z", "+00:00"))
        for item in order["items"]:
            line_merch = item["quantity"] * item["unit_price_cents"] - item["discount_cents"]
            remaining = line_merch - refunded_by_item.get(item["item_id"], 0)
            if remaining >= 200:
                amount = min(remaining, max(100, remaining // 2))
                max_ref_num += 1
                # Refund event happened 5 days after paid_at, but updated_at is now (late arrival)
                refunded_at_dt = paid_at_dt + timedelta(days=5)
                updated_at_dt = max(now_utc, refunded_at_dt + timedelta(minutes=5))
                new_refund = {
                    "refund_id": f"REF{max_ref_num:06d}",
                    "order_id": order["order_id"],
                    "item_id": item["item_id"],
                    "currency": order["currency"],
                    "status": "succeeded",
                    "amount_cents": str(amount),
                    "refunded_at": _iso(refunded_at_dt),
                    "updated_at": _iso(updated_at_dt),
                }
                refunds.append(new_refund)
                added.append(new_refund)
                refunded_by_item[item["item_id"]] = refunded_by_item.get(item["item_id"], 0) + amount
                break

    return added
