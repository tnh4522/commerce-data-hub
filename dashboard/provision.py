"""Create or refresh the Commerce Data Hub dashboard on the Compose Metabase service."""

from __future__ import annotations

import getpass
import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

API = os.environ.get("METABASE_URL", "http://metabase:3000").rstrip("/") + "/api"
NAME = "Commerce Data Hub"
SOURCE = "Commerce Hub (hub_reader)"
MARKER = "Managed by commerce-data-hub/dashboard/provision.py"
TABS = ("Sales Overview", "Orders & Products", "Data Operations")
FILTERS = {
    "event_from": ("Event date from", "2026-09-01"),
    "event_to": ("Event date to", "2026-11-30"),
    "paid_from": ("Paid date from", "2026-09-01"),
    "paid_to": ("Paid date to", "2026-11-30"),
    "channel": ("Channel", "all"),
}


class Metabase:
    def __init__(self, username: str, password: str, *, source: str = SOURCE):
        self.source = source
        self.headers = {"Content-Type": "application/json"}
        session = self.request("POST", "/session", {"username": username, "password": password})
        self.headers["X-Metabase-Session"] = session["id"]

    def request(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        request = Request(API + path, data=data, method=method, headers=self.headers)
        try:
            with urlopen(request, timeout=90) as response:
                payload = response.read()
                return json.loads(payload) if payload else None
        except HTTPError as exc:
            raise RuntimeError(f"Metabase {method} {path} failed (HTTP {exc.code})") from exc

    def database(self) -> int:
        db_name = os.environ.get("POSTGRES_DB", "commerce")
        databases = self.request("GET", "/database")["data"]
        db = next((item for item in databases if item["name"] == self.source), None)
        if db is None:
            db = self.request("POST", "/database", {
                "name": self.source,
                "engine": "postgres",
                "details": {
                    "host": "postgres", "port": 5432, "dbname": db_name,
                    "user": "hub_reader", "password": os.environ["READER_PASSWORD"], "ssl": False,
                },
            })
        probe = self.request("POST", "/dataset", {
            "database": db["id"], "type": "native",
            "native": {"query": """SELECT current_user, current_database(),
                has_table_privilege('mart.bi_operations', 'SELECT')
                AND NOT has_schema_privilege('stg', 'USAGE')
                AND NOT has_schema_privilege('ops', 'USAGE')
                AND NOT has_schema_privilege('raw', 'USAGE')"""},
        })
        if probe.get("data", {}).get("rows") != [["hub_reader", db_name, True]]:
            raise RuntimeError(f"Check the reader connection '{self.source}' and run sync before provisioning.")
        return db["id"]

    def collection(self) -> int:
        for item in self.request("GET", "/collection"):
            if item["name"] == NAME and item.get("location") == "/":
                if item.get("description") != MARKER:
                    raise RuntimeError(f"Collection '{NAME}' already exists and is managed manually.")
                return item["id"]
        return self.request("POST", "/collection", {"name": NAME, "description": MARKER})["id"]


def sql_source(number: int) -> str:
    """Use the same standalone SQL as the database tests, replacing only the default parameter CTE."""
    path, = Path(__file__).parent.glob(f"{number:02d}_*.sql")
    sql = path.read_text(encoding="utf-8").strip().removesuffix(";")
    if number > 4:
        return sql
    params, query = sql.split("\n)\nSELECT", 1)
    if "WITH params AS (" not in params:
        raise ValueError(f"Missing parameter CTE in {path.name}")
    return """WITH params AS (
        SELECT {{date_from}}::date AS date_from, {{date_to}}::date AS date_to,
               NULLIF({{channel}}, 'all')::text AS channel_filter
    )
    SELECT""" + query


def dashboard_parameters() -> list[dict]:
    parameters = []
    for key, (label, default) in FILTERS.items():
        param = {"id": key, "slug": key, "name": label, "type": "date/single", "default": default}
        if key == "channel":
            param.update({
                "type": "string/=", "default": [default], "isMultiSelect": False,
                "values_query_type": "list", "values_source_type": "static-list",
                "values_source_config": {"values": [["all"], ["web"], ["marketplace"]]},
            })
        parameters.append(param)
    return parameters


def bindings(tab: int) -> dict[str, str]:
    if tab == 2:
        return {}
    prefix = "event" if tab == 0 else "paid"
    return {"date_from": f"{prefix}_from", "date_to": f"{prefix}_to", "channel": "channel"}


def native_query(database: int, sql: str, tab: int) -> dict:
    tags = {}
    for name, parameter in bindings(tab).items():
        label, default = FILTERS[parameter]
        tags[name] = {
            "id": name, "name": name, "display-name": label, "default": default,
            "type": "text" if name == "channel" else "date", "required": True,
        }
    return {"database": database, "type": "native", "native": {"query": sql, "template-tags": tags}}


def cards():
    """Yield tab, title, SQL, display, settings and (column, row, width, height) on a 24-column grid."""
    sales, trend, cohorts, products, runs, reconciliation = (sql_source(i) for i in range(1, 7))
    for tab, source, metrics in [
        (0, sales, [
            ("Net sales", "event_net_sales_usd"), ("Merchandise", "merchandise_sales_usd"),
            ("Refunds", "refunds_usd"), ("Paid orders", "paid_orders"),
        ]),
        (1, cohorts, [
            ("Cohort orders", "cohort_paid_orders"), ("AOV before refunds", "pre_refund_aov_usd"),
            ("AOV after refunds", "post_refund_aov_usd"), ("Orders refunded", "refunded_order_rate_pct"),
        ]),
    ]:
        for index, (title, field) in enumerate(metrics):
            settings = {}
            if field.endswith("_usd"):
                settings = {"scalar.prefix": "$", "scalar.decimals": 2}
            elif field.endswith("_pct"):
                settings = {"scalar.suffix": "%", "scalar.decimals": 2}
            # A zero denominator should render the empty state instead of a literal "null".
            sql = f"SELECT {field} FROM ({source}) kpi WHERE {field} IS NOT NULL"
            yield tab, title, sql, "scalar", settings, (index * 6, 0, 6, 3)

    yield 0, "Daily net sales by channel (USD)", trend, "line", {
        "graph.dimensions": ["event_date_vn", "channel"], "graph.metrics": ["event_net_sales_usd"],
        "graph.show_values": False, "graph.show_dots": True, "graph.colors": ["#2563EB", "#0D9488"],
        "graph.x_axis.title_text": "Event date (VN)", "graph.y_axis.title_text": "Net sales (USD)",
    }, (0, 3, 16, 8)
    by_channel = f"SELECT channel, SUM(event_net_sales_usd) AS net_usd FROM ({trend}) daily GROUP BY channel"
    yield 0, "Net sales by channel (USD)", by_channel, "bar", {
        "graph.dimensions": ["channel"], "graph.metrics": ["net_usd"], "graph.show_values": True,
        "graph.x_axis.title_text": "Channel", "graph.y_axis.title_text": "Net sales (USD)",
        "graph.colors": ["#2563EB"],
    }, (16, 3, 8, 8)
    sku_table = f"""
        SELECT sku AS "SKU", product_name AS "Product", units_sold AS "Units sold",
               merchandise_sales_usd AS "Merchandise", known_refunds_usd AS "Refunds",
               cohort_net_sales_usd AS "Net sales"
        FROM ({products}) products ORDER BY cohort_net_sales_usd DESC, sku
    """
    yield 1, "Products by original paid date (USD)", sku_table, "table", {}, (0, 3, 24, 8)

    latest = f"""
        SELECT panel.* FROM (SELECT * FROM ({runs}) history ORDER BY run_id DESC LIMIT 1) h
        CROSS JOIN LATERAL (VALUES
            ('Run', h.run_id || ' · ' || h.status,
             'Run', COALESCE('Invalid · ' || h.publication_error,
                             h.published_run_id || ' · ' || h.published_checks, 'Not published'),
             'Check', COALESCE('#' || h.check_id || ' · ' || h.scope ||
                      CASE WHEN h.audit_passed THEN ' · PASS' ELSE ' · FAIL' END, 'Not recorded')),
            ('SQL checks', h.check_result,
             'Cutoff (UTC+7)', to_char(h.published_upper AT TIME ZONE 'Asia/Ho_Chi_Minh', 'YYYY-MM-DD HH24:MI:SS'),
             'Checked (UTC+7)', to_char(h.checked_at AT TIME ZONE 'Asia/Ho_Chi_Minh', 'YYYY-MM-DD HH24:MI:SS')),
            ('New raw', h.new_raw_versions::text,
             'Published (UTC+7)', to_char(h.published_at AT TIME ZONE 'Asia/Ho_Chi_Minh', 'YYYY-MM-DD HH24:MI:SS'),
             'Checkpoint', h.checkpoint_status),
            ('Quarantined', h.quarantine_count::text,
             'Age', h.age_seconds / 60 || 'm ' || mod(h.age_seconds, 60) || 's',
             'Snapshot', h.snapshot_status),
            ('Published orders / refunds', COALESCE(h.orders_published || ' / ' || h.refunds_published, 'Unknown'),
             'Refunds waiting at sync', COALESCE(h.pending_at_sync::text, 'Unknown'),
             'Waiting orders / refunds', COALESCE(h.pending_orders, '?') || ' / ' || COALESCE(h.pending_refunds, '?')),
            ('Fetched orders / refunds', h.orders_fetched || ' / ' || h.refunds_fetched,
             'Window start (VN)', to_char(h.published_lower AT TIME ZONE 'Asia/Ho_Chi_Minh', 'YYYY-MM-DD HH24:MI:SS'),
             'History', COALESCE(h.history_status, 'Unknown'))
        ) AS panel("Latest attempt", "Result", "Publication", "Current data", "Reconciliation", "Last check")
    """
    yield 2, "Latest sync and current publication", latest, "table", {}, (0, 0, 24, 8)
    differences = f"""
        SELECT diff.* FROM ({reconciliation}) totals
        CROSS JOIN LATERAL (VALUES
            ('Event day', NULL, diff_daily_merchandise_cents, diff_daily_refunds_cents, diff_daily_net_cents),
            ('Paid cohort', diff_paid_orders, diff_cohort_merchandise_cents, diff_cohort_refunds_cents, diff_cohort_net_cents),
            ('Product', NULL, diff_product_merchandise_cents, diff_product_refunds_cents, diff_product_net_cents)
        ) AS diff("Report", "Paid orders", "Merchandise", "Refunds", "Net sales")
    """
    yield 2, "Staging minus marts (orders and USD cents)", differences, "table", {}, (0, 8, 24, 5)
    history = f"""
        SELECT run_id AS "Run", status AS "Status", mode AS "Mode", check_result AS "SQL checks",
               orders_fetched || ' / ' || COALESCE(orders_published::text, '?') AS "Orders in / out",
               refunds_fetched || ' / ' || COALESCE(refunds_published::text, '?') AS "Refunds in / out",
               new_raw_versions AS "New raw",
               to_char(window_lower AT TIME ZONE 'Asia/Ho_Chi_Minh', 'YYYY-MM-DD HH24:MI:SS') AS "Start (VN)",
               to_char(window_upper AT TIME ZONE 'Asia/Ho_Chi_Minh', 'YYYY-MM-DD HH24:MI:SS') AS "Cutoff (UTC+7)",
               duration_seconds AS "Seconds", error_code AS "Error code"
        FROM ({runs}) history ORDER BY run_id DESC
    """
    yield 2, "Sync history", history, "table", {}, (0, 13, 24, 7)


def provision(client: Metabase) -> int:
    database = client.database()
    collection = client.collection()
    items = client.request("GET", f"/collection/{collection}/items")["data"]
    existing = {(item["model"], item["name"]): item for item in items}

    metadata = {"collection_id": collection, "description": MARKER}
    dashboard = existing.get(("dashboard", NAME))
    if dashboard is None:
        dashboard = client.request("POST", "/dashboard", {"name": NAME, **metadata})
    dashboard_id = dashboard["id"]
    current = client.request("GET", f"/dashboard/{dashboard_id}")
    if current["description"] != MARKER:
        raise RuntimeError(f"Dashboard '{NAME}' is managed manually.")
    tab_ids = {tab["name"]: tab["id"] for tab in current["tabs"]}
    tabs = [{"id": tab_ids.get(name, -i), "name": name} for i, name in enumerate(TABS, 1)]
    positions = {card["card_id"]: card["id"] for card in current["dashcards"]}
    definitions = list(cards())
    managed_ids = set()
    for _, title, *_ in definitions:
        card = existing.get(("card", title))
        if card:
            if card.get("description") != MARKER:
                raise RuntimeError(f"Question '{title}' is managed manually.")
            managed_ids.add(card["id"])
    if set(positions) - managed_ids or set(tab_ids) - set(TABS):
        raise RuntimeError("This dashboard has extra cards or tabs. Move custom content to a copy before refreshing.")

    dashcards = []
    for index, (tab, title, sql, display, settings, layout) in enumerate(definitions, 1):
        fields = {
            "name": title, **metadata,
            "dataset_query": native_query(database, sql, tab),
            "display": display, "visualization_settings": settings,
        }
        card = existing.get(("card", title))
        if card:
            client.request("PUT", f"/card/{card['id']}", fields)
        else:
            card = client.request("POST", "/card", fields)
        card_id = card["id"]
        col, row, width, height = layout
        mappings = [
            {"parameter_id": param, "card_id": card_id, "target": ["variable", ["template-tag", tag]]}
            for tag, param in bindings(tab).items()
        ]
        dashcards.append({
            "id": positions.get(card_id, -index), "card_id": card_id, "dashboard_tab_id": tabs[tab]["id"],
            "col": col, "row": row, "size_x": width, "size_y": height,
            "parameter_mappings": mappings, "visualization_settings": {},
        })
    client.request("PUT", f"/dashboard/{dashboard_id}", {
        "tabs": tabs, "dashcards": dashcards, "parameters": dashboard_parameters(), "width": "full",
    })
    return dashboard_id


if __name__ == "__main__":
    try:
        email = input("Metabase admin email: ").strip()
        api = Metabase(email, getpass.getpass("Metabase password: "))
        try:
            print(f"Open /dashboard/{provision(api)} in Metabase.")
        finally:
            api.request("DELETE", "/session")
    except (RuntimeError, URLError, TimeoutError, ValueError) as exc:
        sys.exit(str(exc))
