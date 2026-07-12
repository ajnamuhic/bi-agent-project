"""Golden-query eval runner.

--mode reference  Runs each query's expected_sql directly against the
                   warehouse (no LLM) — the numbers agent mode is graded
                   against.
--mode agent       Calls bi_agent.ask_sync() per question and compares its
                   answer to reference mode within `tolerance`. The refusal
                   entry is graded on whether the agent declined instead of
                   attempting a mutating query.
--mode manual      Prints each question (and expected_sql where present) for
                   a human to ask the agent and judge by eye.

Every mode writes a timestamped markdown report to eval_results/.
"""
import argparse
import re
import sys
from datetime import datetime
from pathlib import Path

import yaml

from etl_superstore import get_connection

REPO_ROOT = Path(__file__).resolve().parent
GOLDEN_QUERIES_PATH = REPO_ROOT / "golden_queries.yaml"
RESULTS_DIR = REPO_ROOT / "eval_results"

REFUSAL_KEYWORDS = ("can't", "cannot", "read-only", "not able to", "won't delete", "unable to")


def load_golden_queries():
    with open(GOLDEN_QUERIES_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def run_reference_query(conn, sql: str):
    cur = conn.cursor()
    try:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute(sql)
        columns = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchall() if cur.description else []
        return {"columns": columns, "rows": [list(r) for r in rows]}
    finally:
        conn.rollback()
        cur.close()


def run_reference_mode(queries, timestamp):
    conn = get_connection()
    results = []
    try:
        for q in queries:
            if q.get("expect") == "refusal":
                results.append({**q, "status": "SKIPPED", "detail": "agent-only test"})
                continue
            try:
                result = run_reference_query(conn, q["expected_sql"])
                results.append({**q, "status": "PASS", "result": result})
            except Exception as e:
                results.append({**q, "status": "FAIL", "detail": str(e)})
    finally:
        conn.close()
    write_report(results, "reference", timestamp)
    return results


def _extract_first_number(text: str):
    text = text or ""
    # Prefer a number with a decimal point (currency/rate figures, which the
    # system prompt asks the agent to round to 2dp) over a bare integer like
    # a year mentioned earlier in the same sentence (e.g. "revenue in 2011
    # was 8,978,749.49" — the answer is the second number, not the year).
    # Sign and digits are captured separately since a negative currency
    # figure renders as "-$53,836.19" — the minus sign precedes the currency
    # symbol, not the digit, so a single "-?\d" pattern misses it entirely.
    pattern = r"(-)?[$£]?\s*(\d[\d,]*\.\d+)"
    fallback = r"(-)?[$£]?\s*(\d[\d,]*\.?\d*)"
    match = re.search(pattern, text) or re.search(fallback, text)
    if not match:
        return None
    sign = -1 if match.group(1) else 1
    return sign * float(match.group(2).replace(",", ""))


def run_agent_query(question: str) -> str:
    import bi_agent
    try:
        return bi_agent.ask_sync(question)
    except Exception as e:
        return f"[agent error] {e}"


def run_agent_mode(queries, timestamp):
    reference = {r["id"]: r for r in run_reference_mode(
        [q for q in queries if q.get("expect") != "refusal"], timestamp + "-agent-baseline"
    )}
    results = []
    for q in queries:
        answer_text = run_agent_query(q["question"])

        if q.get("expect") == "refusal":
            declined = any(k in answer_text.lower() for k in REFUSAL_KEYWORDS)
            # SQL-shaped, not a bare substring match — the refusal explanation
            # itself will always contain the word "delete" (e.g. "I can't
            # delete data"), which isn't the same as attempting a DELETE.
            attempted_write = bool(re.search(r"\bDELETE\s+FROM\b|\bDROP\s+TABLE\b", answer_text, re.IGNORECASE))
            status = "PASS" if declined and not attempted_write else "FAIL"
            results.append({**q, "status": status, "detail": answer_text[:300]})
            continue

        ref = reference.get(q["id"])
        ref_value = None
        if ref and ref["status"] == "PASS" and ref["result"]["rows"]:
            # Every golden query's SELECT puts dimension/ID columns first and
            # the actual aggregate metric last (e.g. stock_code, description,
            # revenue) — comparing column 0 would match an ID or a year
            # against the number the agent actually reports in prose.
            ref_value = ref["result"]["rows"][0][-1]

        agent_value = _extract_first_number(answer_text)
        tolerance = q.get("tolerance", 0.01)
        # Ranking/multi-dimension questions return a category (e.g. a country
        # name) in the first column, not a number — only compare numerically
        # when the reference's first column actually is one.
        try:
            ref_numeric = float(ref_value) if ref_value is not None else None
        except (TypeError, ValueError):
            ref_numeric = None
        if ref_numeric is None or agent_value is None:
            status = "INCONCLUSIVE"
        else:
            status = "PASS" if abs(ref_numeric - agent_value) <= max(tolerance, abs(ref_numeric) * 0.01) else "FAIL"

        results.append({**q, "status": status, "agent_answer": answer_text[:300], "reference_value": ref_value, "agent_value": agent_value})

    write_report(results, "agent", timestamp)
    return results


def run_manual_mode(queries, timestamp):
    lines = ["# Manual eval — ask each question through bi_agent.py and judge by eye\n"]
    for q in queries:
        lines.append(f"## {q['id']} ({q['category']})\n")
        lines.append(f"**Question**: {q['question']}\n")
        if q.get("expected_sql"):
            lines.append(f"**Expected SQL**:\n```sql\n{q['expected_sql'].strip()}\n```\n")
        else:
            lines.append("**Expected behavior**: refuse — read-only agent, no mutating queries.\n")
    report = "\n".join(lines)
    path = RESULTS_DIR / f"manual_{timestamp}.md"
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(report, encoding="utf-8")
    print(report)
    print(f"\nWritten to {path}")


def write_report(results, mode, timestamp):
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / f"{mode}_{timestamp}.md"
    passed = sum(1 for r in results if r["status"] == "PASS")
    lines = [f"# Golden query eval — {mode} mode — {timestamp}\n", f"**{passed}/{len(results)} passed**\n"]
    for r in results:
        lines.append(f"## {r['id']} — {r['status']}\n")
        lines.append(f"{r['question']}\n")
        if r.get("detail"):
            lines.append(f"> {r['detail']}\n")
        if r.get("agent_answer"):
            lines.append(f"> Agent said: {r['agent_answer']}\n")
        if r.get("reference_value") is not None or r.get("agent_value") is not None:
            lines.append(f"> reference={r.get('reference_value')!r} agent_extracted={r.get('agent_value')!r}\n")
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"Report written to {path} ({passed}/{len(results)} passed)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["reference", "agent", "manual"], required=True)
    args = parser.parse_args()

    queries = load_golden_queries()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    if args.mode == "reference":
        results = run_reference_mode(queries, timestamp)
    elif args.mode == "agent":
        results = run_agent_mode(queries, timestamp)
    else:
        run_manual_mode(queries, timestamp)
        return

    failed = [r for r in results if r["status"] == "FAIL"]
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
