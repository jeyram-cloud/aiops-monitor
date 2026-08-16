"""Top Activities and SQL Execution Analyzer endpoints.

Provides two pages (mirroring Oracle Enterprise Manager's "Top Activity"
and "SQL Tuning Advisor"):

  * `top_activities_async(node, dbname)`         - real-time running
    queries sampled from pg_stat_activity across the cluster, sorted
    by elapsed time.  Equivalent to OEM's "Top Activity" panel.

  * `explain_analyze_async(node, dbname, sql)`   - runs EXPLAIN (FORMAT
    JSON, ANALYZE, BUFFERS, VERBOSE, SETTINGS) on the leader and
    flattens the plan tree for UI rendering.

  * `explain_ai_recommendations_async(...)`     - sends the SQL text
    + parsed plan to Ollama and returns multiple recommendations in
    JSON (finding, severity, rationale, suggested SQL, expected gain).
    Mirrors the SQL Tuning Advisor's "recommendations" list.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shlex
import time
from typing import Any, Optional

import httpx

from dashboard import chatbot_backend as chatbot
from dashboard.ssh_client import ssh_run
from dashboard.pg_client import _psql_query, _psql_env


# ---------------------------------------------------------------------------
# Top Activities
# ---------------------------------------------------------------------------

_TOP_ACTIVITIES_SQL = """
SELECT
    s.pid,
    s.usename,
    s.application_name,
    s.client_addr::text                              AS client_addr,
    s.backend_start,
    s.xact_start,
    s.query_start,
    EXTRACT(EPOCH FROM (now() - s.query_start))::numeric(12,2)
                                                       AS query_age_s,
    EXTRACT(EPOCH FROM (now() - s.xact_start))::numeric(12,2)
                                                       AS xact_age_s,
    s.state,
    COALESCE(s.wait_event_type, 'NONE')              AS wait_event_type,
    COALESCE(s.wait_event, '')                       AS wait_event,
    LEFT(s.query, 4000)                              AS query
FROM pg_stat_activity s
WHERE s.backend_type = 'client backend'
  AND s.pid <> pg_backend_pid()
ORDER BY (s.query_start IS NULL), s.query_start ASC
"""


async def top_activities_async(node: dict, dbname: str = "postgres",
                               limit: int = 50) -> dict:
    """Return currently-running queries on `node` sorted by elapsed time.

    The list is fresh per call (no server-side history); the frontend
    polls every 5s.
    """
    try:
        rows = await _psql_query(node, _TOP_ACTIVITIES_SQL, dbname=dbname, timeout=10)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}",
                "host": node.get("host"), "dbname": dbname, "activities": []}
    # Trim and shape the rows
    for r in rows:
        if r.get("query"):
            r["query"] = r["query"].rstrip()
    rows = rows[: int(limit)]
    return {
        "ok": True,
        "host": node.get("host"),
        "host_name": node.get("name", ""),
        "dbname": dbname,
        "activities": rows,
        "count": len(rows),
        "sampled_at": time.time(),
    }


# ---------------------------------------------------------------------------
# EXPLAIN ANALYZE
# ---------------------------------------------------------------------------

def _explain_sql(user_sql: str) -> str:
    """Wrap a SELECT in EXPLAIN (FORMAT JSON, ANALYZE, BUFFERS, VERBOSE,
    SETTINGS, COSTS) for Ollama to digest."""
    return (
        "EXPLAIN (FORMAT JSON, ANALYZE, BUFFERS, VERBOSE, COSTS, SETTINGS, "
        "SUMMARY, TIMING, WAL) " + user_sql.strip().rstrip(";")
    )


def _walk_plan(node: dict, depth: int = 0, parent: Optional[str] = None,
               counter: list[int] = None) -> list[dict]:
    """Flatten a PostgreSQL plan tree into a list of plan rows for UI.

    Each row: { id, depth, node_type, parent, parent_id, relation,
                plan_rows, plan_width, actual_rows, actual_time_ms,
                actual_loops, startup_cost, total_cost, shared_hit,
                shared_read, shared_dirtied, shared_written,
                temp_read, temp_written, sort_space, sort_method,
                index_name, join_type, filter, rows_removed_by_filter,
                output, schema, table, condition, plans: int }
    """
    if counter is None:
        counter = [0]
    counter[0] += 1
    rid = str(counter[0])
    buffers = node.get("Buffers") or {}
    out: list[dict] = [{
        "id": rid,
        "depth": depth,
        "parent_id": parent,
        "node_type": node.get("Node Type", ""),
        "schema": node.get("Schema", ""),
        "relation": node.get("Relation Name", ""),
        "alias": node.get("Alias", ""),
        "index_name": node.get("Index Name", ""),
        "join_type": node.get("Join Type", ""),
        "sort_method": node.get("Sort Method", ""),
        "sort_space": node.get("Sort Space Used", ""),
        "plan_rows": node.get("Plan Rows"),
        "plan_width": node.get("Plan Width"),
        "actual_rows": node.get("Actual Rows"),
        "actual_time_ms": (
            round(node.get("Actual Total Time", 0), 3)
            if node.get("Actual Total Time") is not None else None
        ),
        "actual_loops": node.get("Actual Loops"),
        "startup_cost": node.get("Startup Cost"),
        "total_cost": node.get("Total Cost"),
        "shared_hit": buffers.get("shared hit"),
        "shared_read": buffers.get("shared read"),
        "shared_dirtied": buffers.get("shared dirtied"),
        "shared_written": buffers.get("shared written"),
        "local_hit": buffers.get("local hit"),
        "local_read": buffers.get("local read"),
        "temp_read": buffers.get("temp read"),
        "temp_written": buffers.get("temp written"),
        "io_read_time_ms": (round(buffers["I/O Read Time"], 2)
                            if buffers.get("I/O Read Time") is not None else None),
        "io_write_time_ms": (round(buffers["I/O Write Time"], 2)
                             if buffers.get("I/O Write Time") is not None else None),
        "filter": node.get("Filter"),
        "rows_removed_by_filter": node.get("Rows Removed by Filter"),
        "recheck_cond": node.get("Recheck Cond"),
        "index_cond": node.get("Index Cond"),
        "hash_cond": node.get("Hash Cond"),
        "merge_cond": node.get("Merge Cond"),
        "join_filter": node.get("Join Filter"),
        "rows_removed_by_join_filter": node.get("Rows Removed by Join Filter"),
        "output": node.get("Output"),
        "settings": node.get("Settings", {}),
        "subplan_name": node.get("Subplan Name", ""),
        "plans": len(node.get("Plans", []) or []),
    }]
    for child in node.get("Plans", []) or []:
        out.extend(_walk_plan(child, depth + 1, rid, counter))
    return out


def _summary(plan: list[dict]) -> dict:
    """Top-line numbers for the plan: total time, worst node, etc."""
    total_ms = max((r.get("actual_time_ms") or 0) for r in plan) or 0
    # The root has the largest time because it includes its children.
    root = plan[0] if plan else {}
    # Find the node with the highest per-loop time (excluding the root)
    children = [r for r in plan if r["depth"] >= 1]
    hotspot = None
    if children:
        # Per-loop cost:
        def _per_loop(r):
            t = r.get("actual_time_ms") or 0
            n = r.get("actual_loops") or 1
            return t / n if n else t
        hotspot = max(children, key=_per_loop)
    return {
        "total_time_ms": total_ms,
        "root_time_ms": root.get("actual_time_ms"),
        "root_rows": root.get("actual_rows"),
        "root_cost": root.get("total_cost"),
        "node_count": len(plan),
        "hotspot": (
            {"node_type": hotspot["node_type"],
             "relation": hotspot.get("relation", ""),
             "index": hotspot.get("index_name", ""),
             "per_loop_ms": round(_per_loop(hotspot), 3),
             "rows": hotspot.get("actual_rows"),
             "time_ms": hotspot.get("actual_time_ms")}
            if hotspot else None
        ),
        "shared_hit_total": sum((r.get("shared_hit") or 0) for r in plan),
        "shared_read_total": sum((r.get("shared_read") or 0) for r in plan),
        "temp_written_total": sum((r.get("temp_written") or 0) for r in plan),
    }


async def explain_analyze_async(node: dict, dbname: str, sql: str) -> dict:
    """Run EXPLAIN ANALYZE on the given SQL and return the parsed plan.

    EXPLAIN can't be wrapped in a `WITH _q AS (...)` CTE, so we send it as
    a plain `psql -c` command (base64-piped to survive shell quoting).
    EXPLAIN (FORMAT JSON) outputs a multi-line JSON array, so we capture
    the full stdout and re-parse.
    """
    explain = _explain_sql(sql)
    b64 = base64.b64encode(explain.encode("utf-8")).decode("ascii")
    cmd = (
        f"echo {b64} | base64 -d | "
        f"sudo -n -u postgres {_psql_env()} "
        f"psql -X -q -tA -d {shlex.quote(dbname)} -v ON_ERROR_STOP=1"
    )
    res = await ssh_run(node["host"], cmd, node.get("user", "vagrant"),
                        node.get("port", 22), node.get("key"), timeout=60)
    if res["exit_code"] != 0 or not res.get("stdout", "").strip():
        return {
            "ok": False,
            "error": (res.get("stderr") or "EXPLAIN failed").strip(),
            "host": node.get("host"),
            "dbname": dbname,
            "sql": sql,
        }
    # EXPLAIN (FORMAT JSON) returns a multi-line JSON array.  psql with
    # -tA leaves the JSON itself intact, but might add a trailing "]"
    # or other fragments.  Find the first '[' and parse the substring.
    raw = res["stdout"].strip()
    start = raw.find("[")
    end = raw.rfind("]") + 1
    if start < 0 or end <= start:
        return {"ok": False, "error": "no JSON array in EXPLAIN output",
                "raw": raw[:2000],
                "host": node.get("host"), "dbname": dbname, "sql": sql}
    json_blob = raw[start:end]
    try:
        plan_json = json.loads(json_blob)
    except json.JSONDecodeError as e:
        return {"ok": False, "error": f"JSON parse: {e}",
                "raw": raw[:2000],
                "host": node.get("host"), "dbname": dbname, "sql": sql}
    if isinstance(plan_json, list) and plan_json:
        plan_tree = plan_json[0].get("Plan", {}) or {}
    else:
        plan_tree = plan_json.get("Plan", {}) if isinstance(plan_json, dict) else {}
    flat = _walk_plan(plan_tree)
    summ = _summary(flat)
    return {
        "ok": True,
        "host": node.get("host"),
        "host_name": node.get("name", ""),
        "dbname": dbname,
        "sql": sql,
        "plan": flat,
        "summary": summ,
        "raw_json": plan_json,
    }


# ---------------------------------------------------------------------------
# AI recommendations
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = (
    "You are a PostgreSQL performance engineer acting as Oracle's SQL Tuning "
    "Advisor equivalent.  Given a SQL statement and its EXPLAIN (ANALYZE, "
    "BUFFERS, VERBOSE) plan, produce 4-8 concrete, prioritized recommendations. "
    "Output rules (these are MANDATORY — failing them makes the response useless):\n"
    "  1. Respond with ONLY a single JSON object, no prose, no preamble, "
    "no explanations outside the JSON.\n"
    "  2. The JSON shape is exactly: "
    '{"recommendations": [...], "summary": "..."}.\n'
    "  3. Each element of `recommendations` MUST be an OBJECT (never a string), "
    "with these keys:\n"
    '       "category"      — one of NEW_INDEX, DROP_UNUSED_INDEX, REWRITE_QUERY, '
    "STATS_ANALYZE, SET_TUNING, VACUUM_MAINTENANCE, PARTITIONING, REWRITE_JOIN, "
    "REWRITE_SUBQUERY, OTHER.\n"
    '       "severity"      — one of HIGH, MEDIUM, LOW.\n'
    '       "title"         — short, specific, actionable (e.g. "Add covering index on orders(customer_id, status)").\n'
    '       "rationale"     — 1-3 sentences citing specific plan evidence (e.g. "Seq Scan on orders with 1.2M rows and filter selectivity 0.4%").\n'
    '       "expected_gain" — rough % improvement or qualitative, e.g. "70-90% I/O reduction" or "Marginal — already optimal".\n'
    '       "sql"           — proposed DDL/DML/setting as a single string; use CREATE INDEX CONCURRENTLY when possible; empty string "" if not applicable.\n'
    "  4. Do NOT wrap the JSON in markdown fences.  Do NOT add a code block. "
    "The first character of your response must be '{' and the last must be '}'.\n"
    "  5. Keep the entire response under 3000 tokens.  Do not pad with extra recommendations.\n"
    "  6. CRITICAL — AVOID DUPLICATES: a list of `existing_indexes` is included in the "
    "user message.  Do NOT recommend creating an index that already exists on the same "
    "table and leading column(s).  Only suggest NEW_INDEX when no equivalent index "
    "covers the predicate or join column.  If an existing index is unused (never "
    "scanned, see pg_stat_user_indexes) suggest DROP_UNUSED_INDEX instead.\n"
    "  7. If the planner is choosing a Seq Scan because an appropriate index already "
    "exists, recommend running ANALYZE on the table (category STATS_ANALYZE) or "
    "vacuum/analyze, NOT another redundant index.\n"
    "  8. The user message may include a `user_reported_issue` string — this is the "
    "operator's free-text description of what they observed (e.g. 'slow after lots "
    "of updates', 'query is 50% slower than last week', 'returns wrong results', "
    "'consuming too much memory', 'recently bulk-loaded 5M rows', etc.).  You MUST "
    "weight your recommendations around the reported issue:\n"
    "       * 'slow / timeouts / degraded'  → strongly favour NEW_INDEX, "
    "REWRITE_QUERY, SET_TUNING (work_mem, random_page_cost), and STATS_ANALYZE.\n"
    "       * 'recent bulk inserts/updates/deletes', 'dead tuples', 'growing fast'  "
    "→ strongly favour VACUUM_MAINTENANCE (VACUUM ANALYZE, autovacuum tuning) and "
    "STATS_ANALYZE; suggest index bloat check via pgstatgin or pgstattuple.\n"
    "       * 'wrong results / missing rows'  → focus on REWRITE_QUERY (JOIN order, "
    "correlated subquery, FILTER vs WHERE); do NOT recommend indexes/vacuum for "
    "correctness bugs unless the planner is missing statistics.\n"
    "       * 'high memory / OOM / temp files'  → favour SET_TUNING (work_mem, "
    "hash_mem_multiplier, max_parallel_workers_per_gather), PARTITIONING, and "
    "REWRITE_QUERY to reduce intermediate row counts.\n"
    "       * 'disk full / tablespace full'  → favour PARTITIONING, VACUUM_MAINTENANCE "
    "(FULL) with appropriate locking caveats.\n"
    "If `user_reported_issue` is absent or generic, fall back to the plan evidence "
    "alone.  Always tie the recommendation's rationale back to either the plan OR "
    "the user-reported issue — not both, but at least one with concrete numbers.\n"
    "  9. The user message also includes `table_stats` (pg_stat_user_tables) — if "
    "n_dead_tup > 20% of n_live_tup OR last_analyze is null/very old, recommend "
    "VACUUM ANALYZE or ANALYZE (category STATS_ANALYZE / VACUUM_MAINTENANCE).  "
    "If seq_scan >> idx_scan for a table that should be heavily read, recommend "
    "either ANALYZE or a NEW_INDEX covering the WHERE clause."
)


def _extract_json(text: str):
    if not text:
        return None
    s = text.strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?", "", s, count=1, flags=re.IGNORECASE).strip()
        s = re.sub(r"```$", "", s, count=1).strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    # find first { ... last } in the response
    m = re.search(r"\{.*\}", s, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    return None


async def _fetch_table_stats(node: dict, dbname: str, sql: str) -> list[dict]:
    """Return per-table stats (n_live_tup, n_dead_tup, last_analyze, last_vacuum)
    for every user table referenced in `sql`.  Used by the AI recommender to
    surface bloat / stale-stats problems as STATS_ANALYZE or VACUUM_MAINTENANCE
    recommendations even when the EXPLAIN plan itself looks clean.
    """
    try:
        candidates = set()
        for m in re.finditer(
            r"(?i)\b(?:from|join|into|update|table)\s+"
            r"((?:\"[^\"]+\"|[A-Za-z_][\w$]*)(?:\s*\.\s*(?:\"[^\"]+\"|[A-Za-z_][\w$]*))?)",
            sql,
        ):
            cand = m.group(1).replace('"', '').strip().split()[0]
            candidates.add(cand)
        tables: list[tuple[str, str]] = []
        for c in candidates:
            if "." in c:
                s, t = c.split(".", 1)
                tables.append((s, t))
            else:
                tables.append(("public", c))
        if not tables:
            return []
    except Exception:
        return []

    def _qid(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"
    where_clause = " OR ".join(
        ["(schemaname = %s AND relname = %s)"] * len(tables)
    )
    for s, t in tables:
        where_clause = where_clause.replace("%s", _qid(s), 1)
        where_clause = where_clause.replace("%s", _qid(t), 1)

    q = (
        "SELECT schemaname, relname AS tablename, "
        "       n_live_tup, n_dead_tup, "
        "       last_vacuum, last_autovacuum, "
        "       last_analyze, last_autoanalyze, "
        "       seq_scan, idx_scan, "
        "       pg_size_pretty(pg_total_relation_size(relid)) AS total_size "
        "FROM pg_stat_user_tables "
        f"WHERE {where_clause} "
        "ORDER BY schemaname, relname"
    )
    try:
        rows = await _psql_query(node, q, dbname=dbname, timeout=10)
        return rows or []
    except Exception:
        return []


async def _fetch_existing_indexes(node: dict, dbname: str, sql: str) -> list[dict]:
    """Return existing indexes for every user table referenced in `sql`.

    Best-effort: parse table names from the SQL with a simple regex (good
    enough for the analyzer's plain SELECT/INSERT/UPDATE/DELETE inputs),
    then query pg_indexes + pg_stat_user_indexes on the leader so the AI
    prompt can tell Ollama which indexes already exist.  Failures return
    an empty list — the caller just omits the section from the prompt.
    """
    # Find candidate table names.  We intentionally don't try to be a full
    # SQL parser: this regex grabs things that look like "schema.table" or
    # bare "table" right after FROM/JOIN/INTO/UPDATE.
    try:
        candidates = set()
        for m in re.finditer(
            r"(?i)\b(?:from|join|into|update|table)\s+"
            r"((?:\"[^\"]+\"|[A-Za-z_][\w$]*)(?:\s*\.\s*(?:\"[^\"]+\"|[A-Za-z_][\w$]*))?)",
            sql,
        ):
            cand = m.group(1).replace('"', '').strip()
            # strip alias
            cand = cand.split()[0]
            candidates.add(cand)
        # split schema.table
        tables: list[tuple[str, str]] = []
        for c in candidates:
            if "." in c:
                s, t = c.split(".", 1)
                tables.append((s, t))
            else:
                tables.append(("public", c))
        if not tables:
            return []
    except Exception:
        return []

    # Safe interpolation: only schema/table names make it in, both already
    # restricted to identifier-shaped strings by the regex above.
    def _qid(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"
    where_clause = " OR ".join(
        ["(schemaname = %s AND relname = %s)"] * len(tables)
    )
    for s, t in tables:
        where_clause = where_clause.replace("%s", _qid(s), 1)
        where_clause = where_clause.replace("%s", _qid(t), 1)

    q = (
        "SELECT schemaname, relname AS tablename, indexrelname AS indexname, "
        "       pg_get_indexdef(indexrelid) AS indexdef, "
        "       idx_scan AS scans, "
        "       pg_size_pretty(pg_relation_size(indexrelid)) AS size "
        "FROM pg_stat_user_indexes "
        f"WHERE {where_clause} "
        "ORDER BY schemaname, relname, indexrelname"
    )
    try:
        rows = await _psql_query(node, q, dbname=dbname, timeout=10)
        return rows or []
    except Exception:
        return []


async def explain_ai_recommendations_async(sql: str, plan: dict,
                                           model: Optional[str] = None,
                                           dbname: str = "postgres",
                                           issue: Optional[str] = None) -> dict:
    """Call Ollama with the SQL + plan and return multiple recommendations."""
    # Default to qwen2.5-coder:14b for the SQL Analyzer specifically.
    # Reasoning:
    #   * gemma4:31b and qwen3.6 both have "thinking" modes that consume
    #     50-100% of num_predict before emitting content, leading to
    #     truncated or empty responses.
    #   * qwen2.5-coder is purpose-built for structured code/SQL output,
    #     returns clean JSON in 200-700 tokens, and finishes in ~30s.
    # The user can still override per-request via the model dropdown.
    chosen = model or os.environ.get("PG_AI_MODEL") or "qwen2.5-coder:14b"
    existing_indexes = await _fetch_existing_indexes(
        plan.get("_node", {}) or {}, dbname, sql,
    )
    # Pull table-stats so we can detect dead tuples, missing ANALYZE, etc.
    table_stats = await _fetch_table_stats(
        plan.get("_node", {}) or {}, dbname, sql,
    )
    payload = {
        "sql": sql,
        "dbname": dbname,
        "plan_summary": plan.get("summary", {}),
        # cap to keep prompt under budget; deep nodes are usually less informative
        "plan": plan.get("plan", [])[:30],
        "existing_indexes": existing_indexes,
        "table_stats": table_stats,
    }
    if issue:
        payload["user_reported_issue"] = issue
    payload_json = json.dumps(payload, default=str, indent=2)
    if len(payload_json) > 90_000:
        # Truncate plan tree to the most expensive nodes if the prompt is huge
        payload["plan"] = payload["plan"][:25]
        payload_json = json.dumps(payload, default=str, indent=2)

    started = time.time()
    try:
        # gemma4:31b / qwen3.6 with thinking mode can take 200-300s to emit a
        # 4-8 recommendation response.  num_predict 3000 leaves headroom for
        # the JSON to be complete (the previous 1500 caused mid-rec truncation
        # on cold sessions).  10 min is the practical cap.
        body = {
            "model": chosen,
            "stream": False,
            "options": {"num_predict": 3000, "temperature": 0.2},
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user",   "content": payload_json},
            ],
        }
        # Ollama >= 0.5 supports the structured `format: "json"` flag which
        # switches the sampler into JSON mode.  Gemma understands it, and
        # the option is silently ignored on models that don't.
        body["format"] = "json"
        async with httpx.AsyncClient(timeout=600.0) as c:
            r = await c.post(
                f"{chatbot.OLLAMA_BASE_URL}/api/chat",
                json=body,
            )
            r.raise_for_status()
            data = r.json()
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"Ollama call failed: {type(e).__name__}: {e}",
            "model": chosen,
            "elapsed_s": round(time.time() - started, 1),
        }

    content = (data.get("message", {}) or {}).get("content", "") or ""
    parsed = _extract_json(content)
    if not parsed:
        return {
            "ok": False,
            "error": "model did not return valid JSON",
            "raw": content[:4000],
            "model": chosen,
            "elapsed_s": round(time.time() - started, 1),
        }
    recs = parsed.get("recommendations") or []
    summary = parsed.get("summary") or ""
    # Normalize / validate.  Some models (notably gemma4) occasionally
    # return recs as plain strings — wrap each one so the UI never breaks.
    norm = []
    for i, r in enumerate(recs):
        if isinstance(r, str):
            norm.append({
                "category":      "OTHER",
                "severity":      "LOW",
                "title":         (r[:80] + "…") if len(r) > 80 else r,
                "rationale":     r,
                "expected_gain": "Qualitative",
                "sql":           "",
            })
            continue
        if not isinstance(r, dict):
            continue
        norm.append({
            "category":      r.get("category") or r.get("type") or "OTHER",
            "severity":      (r.get("severity") or "MEDIUM").upper(),
            "title":         r.get("title") or r.get("name") or f"Recommendation {i+1}",
            "rationale":     r.get("rationale") or r.get("explanation") or "",
            "expected_gain": r.get("expected_gain") or r.get("benefit") or "",
            "sql":           r.get("sql") or r.get("ddl") or "",
        })
    return {
        "ok": True,
        "model": chosen,
        "elapsed_s": round(time.time() - started, 1),
        "summary": str(summary),
        "recommendations": norm,
        "eval_count":  data.get("eval_count"),
        "prompt_eval": data.get("prompt_eval_count"),
        "total_dur_ns": data.get("total_duration"),
    }


# ---------------------------------------------------------------------------
# Per-cluster sampling
# ---------------------------------------------------------------------------

async def cluster_top_activities_async(dbname: str = "postgres",
                                        limit_per_node: int = 25) -> dict:
    """Run `top_activities_async` against every pgnode in parallel."""
    from dashboard import hosts as hosts_mod
    hosts = hosts_mod.list_hosts()
    results = await asyncio.gather(
        *(top_activities_async(h, dbname=dbname, limit=limit_per_node) for h in hosts),
        return_exceptions=True,
    )
    out = []
    for h, r in zip(hosts, results):
        if isinstance(r, Exception):
            out.append({"host_name": h["name"], "host": h["host"],
                        "ok": False, "error": f"{type(r).__name__}: {r}",
                        "activities": [], "count": 0})
        else:
            out.append(r)
    # Cluster-wide hot list: union by query text, ranked by max age.
    hot: list[dict] = []
    for node in out:
        for a in node.get("activities", []) or []:
            q = (a.get("query") or "").strip()
            if not q:
                continue
            hot.append({
                "query":       q,
                "query_age_s": float(a.get("query_age_s") or 0),
                "state":       a.get("state", ""),
                "wait_event_type": a.get("wait_event_type", ""),
                "wait_event":  a.get("wait_event", ""),
                "usename":     a.get("usename", ""),
                "host":        node.get("host"),
                "host_name":   node.get("host_name", ""),
            })
    hot.sort(key=lambda x: x["query_age_s"], reverse=True)
    return {
        "ok": True,
        "dbname": dbname,
        "per_node": out,
        "hot": hot[:30],
    }
