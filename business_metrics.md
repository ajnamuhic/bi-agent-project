# Business Glossary / Metric Definitions

This is the one place metric definitions are defined. It's mirrored as Superset Saved Metrics and handed to the agent through the MCP `get_business_glossary` tool, so the dashboards and the natural-language agent always describe the business the same way.

Every metric below is computed over `fact_sales` unless stated otherwise.

| Metric | Definition | SQL sketch |
|---|---|---|
| `revenue` | Total sales | `SUM(sales)` |
| `profit` | Total profit (can be negative) | `SUM(profit)` |
| `margin_pct` | Profit as a share of sales | `100.0 * SUM(profit) / NULLIF(SUM(sales), 0)` |
| `orders` | Distinct orders | `COUNT(DISTINCT order_id)` |
| `aov` | Average order value | `AVG` of per-order `SUM(sales)` |
| `units_sold` | Total units shipped | `SUM(quantity)` |
| `active_customers` | Distinct customers with at least one order | `COUNT(DISTINCT customer_key)` |
| `loss_rate` | Share of order-lines sold at a loss | `COUNT(*) FILTER (WHERE is_loss) / COUNT(*)` |
| `avg_discount` | Average line-item discount rate | `AVG(discount)` |
| `avg_ship_days` | Average days between order and shipment | `AVG(ship_date_key - order_date_key)` (via `dim_date.full_date`, not the integer keys directly) |

## Dimension notes

- **`is_loss`** (`profit < 0`): affects a real, non-obvious ~18.7% of order lines. This isn't a data-quality issue — these sales genuinely lose money, typically from heavy discounting on low-margin categories (see the Furniture finding below).
- **`dim_geography`** is kept separate from `dim_customer`: 780 of 793 customers (98%) ship to more than one city, and 778 of 793 ship to more than one state. Country is always `"United States"` here, but the column stays for schema completeness and future datasets.
- **`dim_product.product_id`**: 32 product IDs cover genuinely different products, not spelling variants (e.g. `FUR-BO-10002213` is used for both a bookcase and an unrelated library shelf unit). `product_name` takes the most-frequent name per ID, so treat it as approximate rather than authoritative for those 32 IDs.
- **`postal_code`** is stored as `TEXT`, zero-padded to 5 characters. The source CSV's integer typing had silently stripped the leading zero from 449 New England ZIP codes (e.g. `06824` became `6824`).

## Known finding: Furniture is barely profitable

Furniture brings in revenue comparable to Office Supplies (~$742K vs. ~$719K) but holds only a 2.5% margin, against ~17% for both Office Supplies and Technology. A revenue-only view hides this entirely — it only surfaces once `margin_pct` is broken out per category.
