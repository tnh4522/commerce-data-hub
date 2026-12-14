"""Opt-in end-to-end checks for the disposable Compose project in scripts/demo.ps1."""

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from commerce_hub.pipeline import run_sync
from dashboard.provision import API, NAME, SOURCE, TABS, Metabase, cards, provision
from tests.test_integration_db import _ApiServerContext

EMAIL = "demo@example.com"
LATEST = "Latest sync and current publication"
DIFF = "Staging minus marts (orders and USD cents)"


def expect(actual, expected):
    if actual != expected:
        raise AssertionError(f"Expected {expected!r}, got {actual!r}")


def wait_for_metabase():
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        try:
            with urlopen(f"{API}/health", timeout=5) as response:
                if json.load(response).get("status") == "ok":
                    return
        except (URLError, TimeoutError):
            pass
        time.sleep(3)
    raise RuntimeError("Metabase did not become healthy")


def bootstrap(password):
    """First-run setup only. Never take over a configured instance."""
    with urlopen(f"{API}/session/properties", timeout=30) as response:
        token = json.load(response).get("setup-token")
    if not token:
        raise RuntimeError("Expected an empty Metabase application database")
    body = {
        "token": token,
        "user": {"first_name": "Hub", "last_name": "Demo", "email": EMAIL, "password": password},
        "prefs": {"site_name": NAME, "allow_tracking": False},
    }
    with urlopen(Request(f"{API}/setup", data=json.dumps(body).encode(),
                         headers={"Content-Type": "application/json"}), timeout=90) as response:
        json.load(response)


def inventory(client, dashboard_id):
    collection = client.collection()
    items = client.request("GET", f"/collection/{collection}/items")["data"]
    expect(sorted((item["model"], item["name"]) for item in items),
           sorted([("dashboard", NAME)] + [("card", title) for _, title, *_ in cards()]))
    board = client.request("GET", f"/dashboard/{dashboard_id}")
    expect([t["name"] for t in board["tabs"]], list(TABS))
    expect(len(board["dashcards"]), 14)
    positions = {d["card"]["name"]: d for d in board["dashcards"]}
    for tab, title, *_ in cards():
        expect(positions[title]["dashboard_tab_id"], board["tabs"][tab]["id"])
    return board


def identities(board):
    return {
        "dashboard": board["id"],
        "tabs": [t["id"] for t in board["tabs"]],
        "cards": sorted([d["card_id"], d["id"]] for d in board["dashcards"]),
    }


def refresh(client):
    first = inventory(client, provision(client))
    second = inventory(client, provision(client))
    expect(identities(second), identities(first))
    print(f"Dashboard {second['id']}: 3 tabs, 14 cards, stable IDs after two provisions")
    return second


def query(client, board, title, channel="all", start="2026-09-01", end="2026-11-30"):
    card, = [d for d in board["dashcards"] if d["card"]["name"] == title]
    values = {"event_from": start, "event_to": end, "paid_from": start, "paid_to": end, "channel": [channel]}
    types = {p["id"]: p["type"] for p in board["parameters"]}
    parameters = []
    for binding in card["parameter_mappings"]:
        key = binding["parameter_id"]
        parameters.append({"id": key, "type": types[key], "target": binding["target"], "value": values[key]})
    result = client.request(
        "POST", f"/dashboard/{board['id']}/dashcard/{card['id']}/card/{card['card_id']}/query",
        {"parameters": parameters, "ignore_cache": True},
    )
    if result.get("status") != "completed":
        raise RuntimeError(f"{title}: {result.get('error', result.get('status'))}")
    return result["data"]["rows"]


def verify_fixture(client):
    data = Path("/app/fixtures")
    with _ApiServerContext(data / "three_orders_orders.json") as api:
        run_sync("postgresql://hub_admin:hub_admin_password@postgres:5432/commerce_fixture",
                 api.base_url, data, refunds_csv_path=data / "three_orders_refunds.csv",
                 upper_override=datetime(2026, 10, 5, tzinfo=timezone.utc))
    board = refresh(client)
    for channel, net, count in [("all", 42, 3), ("web", 22, 2), ("marketplace", 20, 1)]:
        results = {title: query(client, board, title, channel) for tab, title, *_ in cards() if tab != 2}
        expect(results["Net sales"], [[net]])
        expect(results["Cohort orders"], [[count]])
        expect(sum(row[-1] for row in results["Products by original paid date (USD)"]), net)
        expect(sum(row[-1] for row in results["Daily net sales by channel (USD)"]), net)
        expect(sum(row[-1] for row in results["Net sales by channel (USD)"]), net)
    expect(query(client, board, "Net sales", start="2026-10-02", end="2026-10-02"), [[-6]])
    expect(query(client, board, "AOV after refunds", start="2026-09-30", end="2026-09-30"), [[12]])
    for title in ("AOV before refunds", "AOV after refunds", "Orders refunded", "Daily net sales by channel (USD)"):
        expect(query(client, board, title, start="2026-09-01", end="2026-09-01"), [])
    expect(query(client, board, LATEST)[0][5], "Not recorded")
    print("Fixture passed via Metabase: all, web, marketplace, refund -6 USD, AOV 12 USD, empty range")

def verify_demo(client, stage):
    state = Path("/app/data/dashboard-ids.json")
    if stage == "failure":
        board = refresh(client)
        state.write_text(json.dumps(identities(board)), encoding="utf-8")
    else:
        saved = json.loads(state.read_text(encoding="utf-8"))
        board = inventory(client, saved["dashboard"])
        expect(identities(board), saved)
    failed = stage == "failure"
    published = 3 if failed else 5
    latest = query(client, board, LATEST)
    expect(latest[0][1], "4 · failed" if failed else "5 · success")
    expect(latest[0][3], f"{published} · 14/14 passed")
    expect(latest[1][1], "Not run" if failed else "14/14 passed")
    expect(latest[3][1], "1" if failed else "0")
    expect(latest[2][5], "PASS")
    expect(latest[3][5], "CURRENT")
    expect(latest[4][5], "0 / 0")
    differences = query(client, board, DIFF)
    expect(sorted(row[0] for row in differences), ["Event day", "Paid cohort", "Product"])
    for name, orders, *amounts in differences:
        expect(orders, 0 if name == "Paid cohort" else None)
        expect(amounts, [0, 0, 0])
    expect(query(client, board, "Net sales"), [[862501.5]])
    expect(query(client, board, "Paid orders"), [[8509]])
    expect(query(client, board, "AOV after refunds"), [[101.36]])
    history = query(client, board, "Sync history")
    expect([row[0] for row in history], list(range(4 if failed else 5, 0, -1)))
    print(f"Dashboard {board['id']} ({stage}): publication {published}, net 862501.50 USD, three reports match")


def main(stage):
    expect(API, "http://metabase:3000/api")
    password = os.environ["HUB_DEMO_PASSWORD"]
    wait_for_metabase()
    if stage == "setup":
        bootstrap(password)
        return
    fixture = stage == "fixture"
    if fixture:
        os.environ["POSTGRES_DB"] = "commerce_fixture"
    client = Metabase(EMAIL, password, source=SOURCE + " fixture" if fixture else SOURCE)
    try:
        if fixture:
            verify_fixture(client)
        else:
            verify_demo(client, stage)
    finally:
        client.request("DELETE", "/session")


if __name__ == "__main__":
    main(sys.argv[1])
