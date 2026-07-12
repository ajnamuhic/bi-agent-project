"""Loads data/superstore.csv into the Supabase star schema defined in
db-schema.sql, via idempotent batched inserts. Entry point: run_etl()."""
import logging
import os

import pandas as pd
import psycopg2
from psycopg2.extras import execute_values
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

CSV_PATH = "data/superstore.csv"
ENCODING = "cp1252"  # fails as UTF-8 — the file has non-ASCII bytes (e.g. names with accents)
EXPECTED_RAW_ROWS = 9994
DATE_FORMAT = "%m/%d/%Y"
DIM_DATE_FROM = pd.Timestamp("2014-01-01")
DIM_DATE_TO = pd.Timestamp("2018-01-10")

EXPECTED_COUNTS = {
    "fact_sales": 9994,
    "dim_customer": 793,
    "dim_product": 1862,
    "dim_geography": 632,
}


def get_connection():
    """Full-access Supabase connection for DDL/bulk loads. Uses the Session
    Pooler host (see .env.example) rather than the true direct db.<ref>.supabase.co
    host, since that host is IPv6-only on many Supabase projects."""
    return psycopg2.connect(
        host=os.environ["SUPABASE_DB_HOST_DIRECT"],
        port=os.environ.get("SUPABASE_DB_PORT_DIRECT", "5432"),
        dbname=os.environ.get("SUPABASE_DB_NAME", "postgres"),
        user=os.environ.get("SUPABASE_DB_USER", "postgres"),
        password=os.environ["SUPABASE_DB_PASSWORD"],
    )


def insert_batches(cur, query, data, batch_size=1000, table_name=""):
    total = len(data)
    if total == 0:
        logging.info("No data to insert into %s.", table_name)
        return
    for i in range(0, total, batch_size):
        batch = data[i:i + batch_size]
        execute_values(cur, query, batch)
        logging.info("Inserted %d/%d rows into %s", min(i + batch_size, total), total, table_name)


def extract_csv() -> pd.DataFrame:
    df = pd.read_csv(CSV_PATH, encoding=ENCODING)
    if len(df) != EXPECTED_RAW_ROWS:
        raise ValueError(f"Extracted {len(df)} rows, expected {EXPECTED_RAW_ROWS} — refusing to proceed")
    return df


def mode_or_first(series: pd.Series):
    return series.mode().iat[0]


def run_etl():
    logging.info("Starting ETL process...")

    df = extract_csv()
    df = df.rename(columns={
        "Row ID": "row_id", "Order ID": "order_id", "Order Date": "order_date",
        "Ship Date": "ship_date", "Ship Mode": "ship_mode", "Customer ID": "customer_id",
        "Customer Name": "customer_name", "Segment": "segment", "Country": "country",
        "City": "city", "State": "state", "Postal Code": "postal_code", "Region": "region",
        "Product ID": "product_id", "Category": "category", "Sub-Category": "sub_category",
        "Product Name": "product_name", "Sales": "sales", "Quantity": "quantity",
        "Discount": "discount", "Profit": "profit",
    })

    # Postal codes came in as int64, silently dropping the leading zero on
    # every New England ZIP (e.g. "06824" -> 6824) — 449 rows affected.
    df["postal_code"] = df["postal_code"].astype(str).str.zfill(5)

    df["order_date"] = pd.to_datetime(df["order_date"], format=DATE_FORMAT)
    df["ship_date"] = pd.to_datetime(df["ship_date"], format=DATE_FORMAT)

    out_of_range = df[(df["order_date"] < DIM_DATE_FROM) | (df["ship_date"] > DIM_DATE_TO)]
    if not out_of_range.empty:
        raise ValueError(f"{len(out_of_range)} rows fall outside dim_date's generated range — extend it first")

    df["is_loss"] = df["profit"] < 0

    fact = df[[
        "row_id", "order_id", "product_id", "customer_id", "city", "state", "postal_code",
        "order_date", "ship_date", "ship_mode", "sales", "quantity", "discount", "profit", "is_loss",
    ]].copy()
    expected_rev = float(fact["sales"].sum())

    conn = get_connection()
    cur = conn.cursor()

    try:
        customers = df.groupby("customer_id").agg(
            customer_name=("customer_name", mode_or_first),
            segment=("segment", mode_or_first),
        ).reset_index()
        insert_batches(cur, """
            INSERT INTO dim_customer (customer_id, customer_name, segment)
            VALUES %s
            ON CONFLICT (customer_id) DO NOTHING
        """, customers[["customer_id", "customer_name", "segment"]].values.tolist(), table_name="dim_customer")

        # 32 Product IDs map to genuinely different products in this dataset
        # (not just casing/typo drift), so the name picked here is the
        # most-frequent one per ID, not a guaranteed match.
        products = df.groupby("product_id").agg(
            product_name=("product_name", mode_or_first),
            category=("category", mode_or_first),
            sub_category=("sub_category", mode_or_first),
        ).reset_index()
        insert_batches(cur, """
            INSERT INTO dim_product (product_id, product_name, category, sub_category)
            VALUES %s
            ON CONFLICT (product_id) DO NOTHING
        """, products[["product_id", "product_name", "category", "sub_category"]].values.tolist(),
            table_name="dim_product")

        # Independent of customer, since 98% of customers (780/793) ship to
        # more than one city.
        geo = df[["city", "state", "postal_code", "region", "country"]].drop_duplicates()
        insert_batches(cur, """
            INSERT INTO dim_geography (city, state, postal_code, region, country)
            VALUES %s
            ON CONFLICT (city, state, postal_code) DO NOTHING
        """, geo.values.tolist(), table_name="dim_geography")

        conn.commit()

        # dim_date is pre-populated by db-schema.sql
        cur.execute("SELECT customer_key, customer_id FROM dim_customer")
        customer_map = {row[1]: row[0] for row in cur.fetchall()}
        cur.execute("SELECT product_key, product_id FROM dim_product")
        product_map = {row[1]: row[0] for row in cur.fetchall()}
        cur.execute("SELECT geography_key, city, state, postal_code FROM dim_geography")
        geo_map = {(row[1], row[2], row[3]): row[0] for row in cur.fetchall()}
        cur.execute("SELECT date_key, full_date FROM dim_date")
        date_map = {row[1]: row[0] for row in cur.fetchall()}

        fact["customer_key"] = fact["customer_id"].map(customer_map)
        fact["product_key"] = fact["product_id"].map(product_map)
        fact["geography_key"] = fact.apply(lambda r: geo_map.get((r["city"], r["state"], r["postal_code"])), axis=1)
        fact["order_date_key"] = fact["order_date"].dt.date.map(date_map)
        fact["ship_date_key"] = fact["ship_date"].dt.date.map(date_map)

        key_cols = ["customer_key", "product_key", "geography_key", "order_date_key", "ship_date_key"]
        missing_fk = fact[fact[key_cols].isna().any(axis=1)]
        if not missing_fk.empty:
            raise ValueError(f"{len(missing_fk)} fact rows failed surrogate-key resolution — aborting load")

        fact_data = [
            (
                int(r.row_id), str(r.order_id), int(r.product_key), int(r.customer_key),
                int(r.geography_key), int(r.order_date_key), int(r.ship_date_key), str(r.ship_mode),
                float(r.sales), int(r.quantity), float(r.discount), float(r.profit), bool(r.is_loss),
            )
            for r in fact.itertuples(index=False)
        ]

        logging.info("Total rows to insert into fact_sales: %d", len(fact_data))
        insert_batches(cur, """
            INSERT INTO fact_sales (
                row_id, order_id, product_key, customer_key, geography_key,
                order_date_key, ship_date_key, ship_mode, sales, quantity,
                discount, profit, is_loss
            )
            VALUES %s
            ON CONFLICT (row_id) DO NOTHING
        """, fact_data, table_name="fact_sales")

        conn.commit()
        logging.info("ETL process completed successfully.")

        verify_load(cur, expected_rev)

    except Exception:
        conn.rollback()
        logging.exception("ETL failed, rolled back")
        raise
    finally:
        cur.close()
        conn.close()


def verify_load(cur, expected_rev: float):
    """Reconciliation check: row counts AND total sales computed from the
    raw file must match what actually landed in the warehouse post-load —
    catches silent data loss that a row count alone could miss."""
    mismatches = []
    for table, expected in EXPECTED_COUNTS.items():
        cur.execute(f"SELECT COUNT(*) FROM {table}")
        actual = cur.fetchone()[0]
        status = "OK" if actual == expected else "MISMATCH"
        if actual != expected:
            mismatches.append(table)
        logging.info("  %-15s actual=%-8d expected=%-8d %s", table, actual, expected, status)

    cur.execute("SELECT SUM(sales) FROM fact_sales")
    actual_rev = float(cur.fetchone()[0])
    revenue_ok = abs(actual_rev - expected_rev) < 0.01
    if not revenue_ok:
        mismatches.append("fact_sales.sales")
    logging.info("  %-15s actual=%-12.2f expected=%-12.2f %s", "sales", actual_rev, expected_rev,
                 "OK" if revenue_ok else "MISMATCH")

    if mismatches:
        raise SystemExit(f"Data validation mismatch in: {', '.join(mismatches)}")


if __name__ == "__main__":
    run_etl()
