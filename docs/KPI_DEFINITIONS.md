# KPI Definitions & Analytical Contract

## 1. Timezone & Currency

- **Storage timezone**: All timestamps are normalized to UTC (`TIMESTAMPTZ`) in `raw` and `stg`.
- **Reporting timezone**: All business dates (`event_date_vn`, `paid_date_vn`) are converted to Vietnam local time (`AT TIME ZONE 'Asia/Ho_Chi_Minh'`) before casting to `DATE`.
  - Example: `2026-09-30T18:00:00Z` = `2026-10-01 01:00:00+07` -> `2026-10-01`.
- **Currency & Precision**: All monetary amounts are stored as integer cents (`BIGINT`) in `USD`. Division for AOV and rates uses `NUMERIC`.

## 2. Line & Order Formulas

```text
line_gross_cents       = quantity * unit_price_cents
line_merchandise_cents = line_gross_cents - discount_cents   (discount_cents applies to the whole line)
order_total_cents      = SUM(line_merchandise_cents) + shipping_cents + tax_cents
```

- Only orders with `status = 'paid'` contribute to sales metrics.
- Paid orders remain `status = 'paid'` after refunds; refunds are tracked independently in `stg.refunds`.
- Only refunds with `status = 'succeeded'` affect monetary totals. MVP refunds cover merchandise only (no tax/shipping refunds).

## 3. Event-Day Sales (`mart.daily_sales`)

- **Grain**: `(event_date_vn, channel, currency)`
- **Formulas**:
  - `merchandise_sales_cents`: `SUM(merchandise_cents)` of paid orders whose `paid_at` falls on `event_date_vn`.
  - `refunds_cents`: `SUM(amount_cents)` of succeeded refunds whose `refunded_at` falls on `event_date_vn`.
  - `event_net_sales_cents = merchandise_sales_cents - refunds_cents`
- **Important**: A day with refunds and zero paid orders can have negative `event_net_sales_cents`. Do **not** divide `event_net_sales_cents` by daily `paid_orders` as AOV.

## 4. Paid-Order Cohorts (`mart.daily_order_cohorts`)

- **Grain**: `(paid_date_vn, channel, currency)`
- **Formulas**:
  - `paid_orders`: Count of paid orders with `paid_at` on `paid_date_vn`.
  - `known_refunds_cents`: All succeeded refunds belonging to those cohort orders (regardless of when `refunded_at` occurred).
  - `cohort_net_sales_cents = merchandise_sales_cents - known_refunds_cents`
  - `pre_refund_aov_cents = merchandise_sales_cents / paid_orders` (`NULL` if `paid_orders = 0`)
  - `post_refund_aov_cents = cohort_net_sales_cents / paid_orders` (`NULL` if `paid_orders = 0`)
  - `refunded_order_rate = refunded_orders / paid_orders` (`NULL` if `paid_orders = 0`, where multiple refunds on one order still count as 1 refunded order)
- **Multi-day aggregation rule**: Always compute `SUM(numerator) / SUM(denominator)`, never average daily AOVs or rates.

## 5. Product Sales (`mart.product_sales`)

- **Grain**: `(paid_date_vn, channel, currency, sku)`
- The demo uses one product name per SKU across current order lines, dates and channels. A full source check compares SKU and name on each staging line and checks each product report row. The dashboard flags conflicting labels without splitting the sales total. A catalog with renames requires an explicit choice between sale-time and current labels before adoption.
- `units_sold`: Gross units sold (MVP refunds carry amount only, not returned unit quantities).
- `order_count`: Distinct `order_id` per SKU (not additive across SKUs because one order can contain multiple SKUs).

## 6. Three-Order Hand-Check Reference

| Order | Paid Date (VN) | Merchandise | Shipping + Tax | Refund |
|---|---|---:|---:|---|
| `ORD000001` | `2026-09-30` | \$18.00 | \$3.80 | \$6.00 on `2026-10-02` |
| `ORD000002` | `2026-10-01` | \$10.00 | \$0.00 | None |
| `ORD000003` | `2026-10-01` | \$20.00 | \$0.00 | None |

- **Totals**: Merchandise \$48.00, Refunds \$6.00, Net \$42.00, Header Total \$51.80.
- **Event-Day Net Sales**: `2026-09-30` = +\$18.00; `2026-10-01` = +\$30.00; `2026-10-02` = -\$6.00.
- **Cohort `2026-09-30`**: Pre-refund AOV \$18.00, Post-refund AOV \$12.00, Refunded order rate 100%.
- **Cohort `2026-10-01`**: Pre/Post-refund AOV \$15.00.
- **Overall Pre-refund AOV**: \$48.00 / 3 = \$16.00.
