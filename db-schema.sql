-- Superstore Sales star schema: dim_date, dim_customer, dim_product, dim_geography, fact_sales.
-- Idempotent (IF NOT EXISTS / ON CONFLICT DO NOTHING) — safe to run more than once.
-- Run once against a fresh database: paste into the Supabase SQL editor, or
-- `psql "$DATABASE_URL" -f db-schema.sql`.

-- Read-only role, used exclusively by mcp_server.py's DB connection.
-- etl_superstore.py connects with full admin credentials instead, so the
-- MCP server (and therefore the agent) never sees write access.
-- Replace the password below before running.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'bi_agent_readonly') THEN
        CREATE ROLE bi_agent_readonly WITH LOGIN PASSWORD 'ajnamuhic.123';
    END IF;
END
$$;

GRANT CONNECT ON DATABASE postgres TO bi_agent_readonly;
GRANT USAGE ON SCHEMA public TO bi_agent_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO bi_agent_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO bi_agent_readonly;

CREATE TABLE IF NOT EXISTS dim_date (
    date_key        INTEGER PRIMARY KEY,             -- YYYYMMDD
    full_date       DATE NOT NULL UNIQUE,
    year            SMALLINT NOT NULL,
    quarter         SMALLINT NOT NULL,
    month           SMALLINT NOT NULL,
    month_name      TEXT NOT NULL,
    day             SMALLINT NOT NULL,
    day_of_week     SMALLINT NOT NULL,                -- ISO: 1=Mon .. 7=Sun
    day_name        TEXT NOT NULL,
    is_weekend      BOOLEAN NOT NULL,
    week_of_year    SMALLINT NOT NULL
);

-- Procedurally generated to cover the full order-date range (2014-01-03 to
-- 2017-12-30) plus ship dates up to 7 days past the last order.
INSERT INTO dim_date (date_key, full_date, year, quarter, month, month_name,
                       day, day_of_week, day_name, is_weekend, week_of_year)
SELECT
    TO_CHAR(d, 'YYYYMMDD')::INT,
    d::DATE,
    EXTRACT(YEAR FROM d)::SMALLINT,
    EXTRACT(QUARTER FROM d)::SMALLINT,
    EXTRACT(MONTH FROM d)::SMALLINT,
    TRIM(TO_CHAR(d, 'Month')),
    EXTRACT(DAY FROM d)::SMALLINT,
    EXTRACT(ISODOW FROM d)::SMALLINT,
    TRIM(TO_CHAR(d, 'Day')),
    EXTRACT(ISODOW FROM d) IN (6, 7),
    EXTRACT(WEEK FROM d)::SMALLINT
FROM generate_series('2014-01-01'::date, '2018-01-10'::date, interval '1 day') AS d
ON CONFLICT (full_date) DO NOTHING;

CREATE TABLE IF NOT EXISTS dim_customer (
    customer_key   SERIAL PRIMARY KEY,
    customer_id    TEXT NOT NULL UNIQUE,               -- raw "Customer ID", e.g. CG-12520
    customer_name  TEXT NOT NULL,
    segment        TEXT NOT NULL                       -- Consumer / Corporate / Home Office
);

CREATE TABLE IF NOT EXISTS dim_product (
    product_key      SERIAL PRIMARY KEY,
    product_id       TEXT NOT NULL UNIQUE,             -- raw "Product ID"
    product_name     TEXT NOT NULL,                    -- canonicalized: most-frequent name per product_id
    category         TEXT NOT NULL,
    sub_category     TEXT NOT NULL
);

-- Independent of dim_customer: 98% of customers (780 of 793) ship to more
-- than one city, and 778 of 793 ship to more than one state — geography is
-- a fact of the order, not a static attribute of the customer.
CREATE TABLE IF NOT EXISTS dim_geography (
    geography_key  SERIAL PRIMARY KEY,
    city           TEXT NOT NULL,
    state          TEXT NOT NULL,
    postal_code    TEXT,                               -- TEXT, not INTEGER: preserves leading zeros (e.g. '06824')
    region         TEXT NOT NULL,
    country        TEXT NOT NULL,
    UNIQUE (city, state, postal_code)
);

CREATE TABLE IF NOT EXISTS fact_sales (
    sales_key       BIGSERIAL PRIMARY KEY,
    row_id          INTEGER NOT NULL UNIQUE,           -- source "Row ID" — clean natural key, doubles as idempotency key
    order_id        TEXT NOT NULL,
    product_key     INTEGER NOT NULL REFERENCES dim_product(product_key),
    customer_key    INTEGER NOT NULL REFERENCES dim_customer(customer_key),
    geography_key   INTEGER NOT NULL REFERENCES dim_geography(geography_key),
    order_date_key  INTEGER NOT NULL REFERENCES dim_date(date_key),
    ship_date_key   INTEGER NOT NULL REFERENCES dim_date(date_key),  -- role-playing dimension: same dim_date, different fact
    ship_mode       TEXT NOT NULL,
    sales           NUMERIC(12,4) NOT NULL,
    quantity        INTEGER NOT NULL,
    discount        NUMERIC(4,2) NOT NULL,
    profit          NUMERIC(12,4) NOT NULL,
    is_loss         BOOLEAN NOT NULL DEFAULT FALSE     -- profit < 0 — a real, non-obvious ~18.7% of all rows
);

CREATE INDEX IF NOT EXISTS idx_fact_sales_order_date_key  ON fact_sales(order_date_key);
CREATE INDEX IF NOT EXISTS idx_fact_sales_ship_date_key   ON fact_sales(ship_date_key);
CREATE INDEX IF NOT EXISTS idx_fact_sales_product_key     ON fact_sales(product_key);
CREATE INDEX IF NOT EXISTS idx_fact_sales_customer_key    ON fact_sales(customer_key);
CREATE INDEX IF NOT EXISTS idx_fact_sales_geography_key   ON fact_sales(geography_key);
CREATE INDEX IF NOT EXISTS idx_fact_sales_order_id        ON fact_sales(order_id);
CREATE INDEX IF NOT EXISTS idx_fact_sales_is_loss         ON fact_sales(is_loss) WHERE is_loss;
