# Superstore Sales — BI Agent

An AI agent that answers natural-language questions against a US retail sales dataset (9,994 rows, 2014–2017) warehoused in Supabase Postgres, exposed via a custom Model Context Protocol (MCP) server, with results visualized in Apache Superset dashboards.

Ask questions in plain English → get SQL-generated answers from a real data warehouse.

## Stack

- **PostgreSQL** (Supabase) — star schema data warehouse
- **Python** — ETL, MCP server, BI agent
- **GitHub Models (`openai/gpt-4o-mini`)** — natural language to SQL, via GitHub's free OpenAI-compatible inference API
- **Apache Superset** — dashboards

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env           # fill in Supabase, GitHub, and Superset credentials
```

Place the raw CSV at `data/superstore.csv`. Paste `db-schema.sql` into the Supabase SQL editor (or `psql "$DATABASE_URL" -f db-schema.sql`) once, against a fresh database — replace the placeholder password in its `bi_agent_readonly` role first.

## Usage

**1. Load data (run once)**
```bash
python etl_superstore.py
```

**2. Ask business questions**
```bash
python bi_agent.py
```
`bi_agent.py` spawns `mcp_server.py` as a real MCP subprocess and drives it through a tool-use loop against GitHub Models — it's a standalone script, no IDE session required.

**3. Dashboards**
```bash
docker compose up -d
# open http://localhost:8088  (admin / admin, or whatever SUPERSET_ADMIN_PASSWORD you set)
```
Connect Superset to the Supabase warehouse (Settings → Database Connections) using the `bi_agent_readonly` credentials, then build the dataset/charts/dashboard through the UI.

**4. Verify (optional)**
```bash
python test_agent.py --mode reference   # golden queries direct against the warehouse, no LLM
python test_agent.py --mode agent       # golden queries through bi_agent.py, compared
```

## Project structure

```
data/superstore.csv               raw CSV (gitignored)
db-schema.sql                     star schema DDL: dim_date/customer/product/geography, fact_sales, read-only role
etl_superstore.py                 ETL: CSV → Supabase star schema, plus a raw-vs-warehouse sales reconciliation check
mcp_server.py                     FastMCP server exposing read-only, guardrailed SQL tools over the warehouse
bi_agent.py                       BI agent (natural language → SQL), standalone via GitHub Models + a real MCP client session
golden_queries.yaml                eval question set (question + expected SQL)
test_agent.py                       --mode reference (no LLM) / --mode agent (calls bi_agent.py) / --mode manual
business_metrics.md                shared metric definitions (revenue, margin_pct, aov, loss_rate, ...)
Dockerfile                         apache/superset:latest + psycopg2-binary installed into the app's own environment
docker-compose.yml                 single Superset container, SQLite metadata store persisted in a named volume
```
