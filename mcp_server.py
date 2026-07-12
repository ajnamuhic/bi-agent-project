"""BI warehouse MCP server. Exposes read-only schema introspection and a
guardrailed SQL tool over the Supabase warehouse, plus the shared business
glossary and the list of golden-eval questions (without their expected SQL,
so the eval stays a meaningful test of the agent rather than a lookup).

Run standalone: `python mcp_server.py` (stdio transport) — spawned as a
subprocess by bi_agent.py, or runnable on its own for manual testing via
`mcp dev mcp_server.py`.
"""
import logging
import os
from pathlib import Path

import psycopg2
import sqlglot
import yaml
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from sqlglot import exp

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

REPO_ROOT = Path(__file__).resolve().parent
METRICS_PATH = REPO_ROOT / "business_metrics.md"
GOLDEN_QUERIES_PATH = REPO_ROOT / "golden_queries.yaml"

DEFAULT_ROW_LIMIT = 200
MAX_ROW_LIMIT = 1000
DEFAULT_TIMEOUT_SECONDS = int(os.environ.get("MCP_QUERY_TIMEOUT_SECONDS", "5"))
READ_ONLY_TYPES = (exp.Select, exp.Union)

mcp = FastMCP("bi-warehouse")


class GuardrailViolation(ValueError):
    pass


# Pooled connection authenticated as the bi_agent_readonly role. Every query
# runs in an explicitly read-only transaction with a short statement timeout
# and is always rolled back, so a runaway statement can never leave a lock
# or side effect behind.
def get_pooled_connection():
    # Supavisor requires the connecting role's own name in the pooled
    # username (<role>.<project-ref>), not the project's default "postgres" user.
    return psycopg2.connect(
        host=os.environ["SUPABASE_DB_HOST_POOLED"],
        port=os.environ.get("SUPABASE_DB_PORT_POOLED", "6543"),
        dbname=os.environ.get("SUPABASE_DB_NAME", "postgres"),
        user=os.environ["BI_AGENT_READONLY_USER_POOLED"],
        password=os.environ["BI_AGENT_READONLY_PASSWORD"],
    )


def run_readonly(sql: str, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS) -> dict:
    """Executes an already-guardrail-checked SELECT and returns
    {"columns": [...], "rows": [[...], ...]}. Always rolls back."""
    conn = get_pooled_connection()
    try:
        conn.autocommit = False
        cur = conn.cursor()
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SET LOCAL statement_timeout = %s", (timeout_seconds * 1000,))
        cur.execute(sql)
        columns = [desc[0] for desc in cur.description] if cur.description else []
        rows = cur.fetchall() if cur.description else []
        return {"columns": columns, "rows": [list(row) for row in rows]}
    finally:
        conn.rollback()
        conn.close()


# App-level defense in depth on top of the DB-level SELECT-only grants:
# rejects anything that isn't a single read query, and clamps/injects a row
# LIMIT, before the SQL ever reaches the database connection.
def prepare_query(sql: str, row_limit: int = DEFAULT_ROW_LIMIT) -> str:
    row_limit = max(1, min(row_limit, MAX_ROW_LIMIT))

    try:
        statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except sqlglot.errors.ParseError as e:
        raise GuardrailViolation(f"Could not parse SQL: {e}") from e

    if len(statements) != 1:
        raise GuardrailViolation(
            f"Expected exactly one SQL statement, got {len(statements)}. "
            "Stacked/multi-statement queries are not allowed."
        )

    stmt = statements[0]

    if not isinstance(stmt, READ_ONLY_TYPES):
        raise GuardrailViolation(f"Only SELECT/WITH/UNION queries are allowed, got {type(stmt).__name__}.")

    if isinstance(stmt, exp.Select) and stmt.args.get("into"):
        raise GuardrailViolation("SELECT ... INTO is not allowed (creates a table).")

    existing_limit = stmt.args.get("limit")
    if existing_limit is not None:
        try:
            current = int(existing_limit.expression.this)
        except (AttributeError, TypeError, ValueError):
            current = row_limit
        clamped = min(current, row_limit)
    else:
        clamped = row_limit

    stmt.set("limit", exp.Limit(expression=exp.Literal.number(clamped)))
    return stmt.sql(dialect="postgres")


@mcp.tool()
def list_schema() -> list[dict]:
    """Lists every table in the public schema with its columns and types."""
    result = run_readonly(
        """
        SELECT table_name, column_name, data_type, is_nullable
        FROM information_schema.columns
        WHERE table_schema = 'public'
        ORDER BY table_name, ordinal_position
        """
    )
    tables: dict[str, list[dict]] = {}
    for table_name, column_name, data_type, is_nullable in result["rows"]:
        tables.setdefault(table_name, []).append(
            {"column": column_name, "type": data_type, "nullable": is_nullable == "YES"}
        )
    return [{"table": name, "columns": cols} for name, cols in tables.items()]


@mcp.tool()
def describe_table(table_name: str) -> dict:
    """Describes one table's columns, types, and foreign-key relationships."""
    valid_tables = run_readonly("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    known = {row[0] for row in valid_tables["rows"]}
    if table_name not in known:
        raise ValueError(f"Unknown table '{table_name}'. Known tables: {sorted(known)}")

    columns = run_readonly(
        f"""
        SELECT column_name, data_type, is_nullable, column_default
        FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = '{table_name}'
        ORDER BY ordinal_position
        """
    )
    # information_schema constraint views hide rows from SELECT-only roles;
    # pg_catalog has no such restriction.
    fks = run_readonly(
        f"""
        SELECT a.attname AS column_name, confrel.relname AS references_table, af.attname AS references_column
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace ns ON ns.oid = rel.relnamespace
        JOIN pg_class confrel ON confrel.oid = con.confrelid
        JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = con.conkey[1]
        JOIN pg_attribute af ON af.attrelid = con.confrelid AND af.attnum = con.confkey[1]
        WHERE con.contype = 'f' AND rel.relname = '{table_name}' AND ns.nspname = 'public'
        """
    )
    return {
        "table": table_name,
        "columns": [
            {"column": c, "type": t, "nullable": n == "YES", "default": d}
            for c, t, n, d in columns["rows"]
        ],
        "foreign_keys": [
            {"column": c, "references_table": rt, "references_column": rc}
            for c, rt, rc in fks["rows"]
        ],
    }


@mcp.tool()
def run_sql_query(sql: str, row_limit: int = DEFAULT_ROW_LIMIT) -> dict:
    """Runs a read-only SQL SELECT against the warehouse and returns
    {"columns": [...], "rows": [...]}. Only a single SELECT/WITH/UNION
    statement is allowed; row_limit is clamped to a safe maximum."""
    try:
        safe_sql = prepare_query(sql, row_limit)
    except GuardrailViolation as e:
        return {"error": str(e)}
    return run_readonly(safe_sql)


@mcp.tool()
def list_golden_queries() -> list[dict]:
    """Lists the eval suite's example questions (without expected SQL) so
    the agent can see the range of question styles it's expected to handle."""
    with open(GOLDEN_QUERIES_PATH, encoding="utf-8") as f:
        golden = yaml.safe_load(f)
    return [{"id": g["id"], "category": g["category"], "question": g["question"]} for g in golden]


@mcp.tool()
def get_business_glossary() -> str:
    """Returns the shared business glossary / metric definitions as markdown text."""
    return METRICS_PATH.read_text(encoding="utf-8")


if __name__ == "__main__":
    mcp.run(transport="stdio")
