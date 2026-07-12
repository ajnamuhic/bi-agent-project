"""Superstore Sales BI Agent: turns a plain-English question into a SQL-backed answer.

Runs as a standalone script. It launches mcp_server.py as an MCP subprocess over
stdio and drives it through a tool-calling loop against GitHub Models (a free,
OpenAI-compatible inference endpoint tied to a GitHub account rather than a paid
API key). That means `python bi_agent.py` works on its own, with no IDE or agent
session required.
"""
import asyncio
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from openai import AsyncOpenAI
from tabulate import tabulate

load_dotenv()

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

MODEL = os.environ.get("GITHUB_MODEL", "openai/gpt-4o-mini")
GITHUB_MODELS_BASE_URL = "https://models.github.ai/inference"
REPO_ROOT = Path(__file__).resolve().parent
SERVER_SCRIPT = str(REPO_ROOT / "mcp_server.py")

SYSTEM_PROMPT = """You are a read-only BI analyst for the Superstore Sales warehouse: US retail
order-line transactions dated 2014-01-03 through 2017-12-30.

SCHEMA
- fact_sales: row_id (natural key from the source file), order_id,
  product_key -> dim_product, customer_key -> dim_customer,
  geography_key -> dim_geography, order_date_key -> dim_date,
  ship_date_key -> dim_date (two separate foreign keys into the same date
  table — one for when the order was placed, one for when it shipped),
  ship_mode, sales, quantity, discount, profit, is_loss.
- dim_customer: customer_key, customer_id, customer_name, segment
  (Consumer / Corporate / Home Office).
- dim_product: product_key, product_id, product_name, category, sub_category.
- dim_geography: geography_key, city, state, postal_code (text, zero-padded),
  region, country. Kept separate from dim_customer — see the caveats below.
- dim_date: date_key (YYYYMMDD), full_date, year, quarter, month, month_name,
  day, day_of_week (ISO, 1=Monday), day_name, is_weekend, week_of_year.
Use describe_table or list_schema when you need exact column types.

BUSINESS GLOSSARY
Call get_business_glossary for the official definitions of revenue, profit,
margin_pct, orders, aov, units_sold, active_customers, loss_rate,
avg_discount, and avg_ship_days. Use those definitions exactly as given —
don't derive your own formula for a metric that's already defined there.

DATA CAVEATS — apply these, don't just acknowledge them:
- Location belongs to the order, not the customer. 98% of customers ship to
  more than one city, so a customer never maps to a single location — join
  through fact_sales.geography_key whenever a question is about location.
- is_loss (profit < 0) is a real outcome, not bad data: roughly 18.7% of all
  order lines lose money, mostly on heavily discounted Furniture. Never drop
  these silently when totaling sales or profit.
- product_name is the most common name seen for a given product_id, not a
  guaranteed one-to-one label — 32 product IDs in this data actually cover
  more than one distinct product. When precision about a single product
  matters, aggregate by category/sub_category instead.
- dim_date is referenced twice: order_date_key for "when was it ordered,"
  and both order_date_key and ship_date_key, joined as separate aliases,
  for anything about shipping time.

WRITING SQL
1. Get every number from run_sql_query — never guess or estimate a figure
   you could look up.
2. Join to dimension tables through their *_key surrogate columns, not by
   assuming a natural-key match.
3. Questions touching both order and ship dates need dim_date joined twice,
   under two aliases — one FK can't cover both roles.
4. Only SELECT/WITH/UNION statements will run; the guardrails block anything
   else before it reaches the database. If asked to change data, say
   directly that you're read-only and can't.
5. row_limit defaults to 200 and maxes out at 1000 — aggregate or paginate
   large results instead of quietly truncating them and calling it complete.

ANSWERING
Lead with the number or table, then add a short note on what was filtered or
joined if it changes how the answer should be read (e.g. "excludes
loss-making lines" or "Furniture only"). Report currency to 2 decimal places
in USD."""


def _mcp_tool_to_openai_tool(tool) -> dict:
    return {
        "type": "function",
        "function": {"name": tool.name, "description": tool.description or "", "parameters": tool.inputSchema},
    }


def _print_if_tabular(content_text: str) -> None:
    """run_sql_query returns {"columns": [...], "rows": [...]}; render that as a
    table so the console shows the actual query result, not just the agent's
    closing sentence."""
    try:
        payload = json.loads(content_text)
    except json.JSONDecodeError:
        return
    if isinstance(payload, dict) and "columns" in payload and "rows" in payload and payload["rows"]:
        print(tabulate(payload["rows"], headers=payload["columns"], tablefmt="grid"))


async def ask(question: str, session: ClientSession, tools: list, client: AsyncOpenAI) -> str:
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": question}]

    while True:
        response = await client.chat.completions.create(model=MODEL, messages=messages, tools=tools)
        message = response.choices[0].message

        if not message.tool_calls:
            return message.content or ""

        messages.append({
            "role": "assistant",
            "content": message.content,
            "tool_calls": [
                {"id": tc.id, "type": "function", "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                for tc in message.tool_calls
            ],
        })
        for tc in message.tool_calls:
            args = json.loads(tc.function.arguments or "{}")
            print(f"[MCP] {tc.function.name}({args})")
            result = await session.call_tool(tc.function.name, args)
            content_text = "\n".join(block.text for block in result.content if hasattr(block, "text"))
            _print_if_tabular(content_text)
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": content_text})


async def run(question: str | None = None) -> str | None:
    """Launches mcp_server.py over stdio. Answers a single question and returns
    it as a string when one is given, otherwise starts an interactive CLI loop."""
    server_params = StdioServerParameters(command=sys.executable, args=[SERVER_SCRIPT], cwd=str(REPO_ROOT))
    client = AsyncOpenAI(api_key=os.environ["GITHUB_TOKEN"], base_url=GITHUB_MODELS_BASE_URL)

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = [_mcp_tool_to_openai_tool(t) for t in (await session.list_tools()).tools]

            if question is not None:
                return await ask(question, session, tools, client)

            print("Superstore Sales BI Agent — type 'exit' to quit\n")
            while True:
                q = input("Ask a question: ").strip()
                if q.lower() in ("exit", "quit", ""):
                    break
                print(f"\nQuestion: {q}\n")
                print(await ask(q, session, tools, client))
                print()
            return None


def ask_sync(question: str) -> str:
    """One-shot entry point used by test_agent.py's agent mode."""
    return asyncio.run(run(question))


if __name__ == "__main__":
    asyncio.run(run())
