"""
pg_collector runner: extracts the named section from pg_collector.sql and
executes its statements against the requested pgnode, returning JSON-shaped
rows that the UI can render as a table.
"""

from __future__ import annotations
import asyncio
import json
import os
import re
import time
from typing import Optional

from .pg_client import execute_sql_async
from .hosts import with_defaults, PG_NODES
from .pg_collector_parser import load_sections, get_section
from . import chatbot_backend as chatbot

SQL_PATH = os.path.join(os.path.dirname(__file__), "sql", "pg_collector.sql")


def _inject_schema_filter(sql: str, schema: str) -> str:
    """Add a `nspname / schemaname = '<schema>'` predicate that scopes the
    query to the user's chosen schema.  Tries, in order, the predicates
    that pg_collector's various statements actually use:

    1. `pg_class c LEFT JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE …` — append `AND n.nspname = '<schema>'`
    2. `pg_class c join pg_namespace ns on ns.oid = c.relnamespace` —
       append `AND ns.nspname = '<schema>'` (alias varies: ns, n, nsp)
    3. `pg_class , pg_namespace where pg_class.relnamespace = pg_namespace.oid`
       — append `AND pg_namespace.nspname = '<schema>'`
    4. `from pg_stat_all_tables` / `pg_statio_all_tables` /
       `pg_statio_all_indexes` — append `AND schemaname = '<schema>'`
    5. `JOIN pg_namespace nn ON cc.relnamespace = nn.oid AND nn.nspname <>
       'information_schema'` — change the second predicate to
       `nn.nspname = '<schema>'`

    The first match wins.  We never apply more than one filter — once
    a query is scoped to a schema, the joins further down in the FROM
    clause don't need additional filters.
    """
    import re
    safe = schema.replace("'", "''")
    has_filter = "nspname =" in sql or "nspname= " in sql or "schemaname =" in sql
    # Try each pattern in turn.  We stop at the first one that matches
    # AND can be applied (i.e. the WHERE is editable).

    # --- Pattern 5: Bloat queries use this exact form ---
    # Match BOTH `nspname <> 'information_schema'` AND the
    # `nspname = rs.schemaname` predicate — we replace the whole
    # `AND nn.nspname <>/= '...'` portion with `AND nn.nspname = '<schema>'`.
    m = re.search(
        r"(JOIN\s+pg_namespace\s+nn\s+ON\s+cc\.relnamespace\s*=\s*nn\.oid"
        r"\s+(?:AND\s+nn\.nspname\s*=\s*rs\.schemaname\s+)?"
        r"AND\s+nn\.nspname\s*<>\s*'[^']*')",
        sql, re.IGNORECASE,
    )
    if m:
        original = m.group(1)
        replacement = (
            f"JOIN pg_namespace nn ON cc.relnamespace = nn.oid "
            f"AND nn.nspname = '{safe}'"
        )
        return sql.replace(original, replacement, 1)

    # --- Pattern 1 & 2: pg_class … pg_namespace joins with an alias ---
    # Match the JOIN, then the WHERE that immediately follows (stopping
    # at subquery boundaries, ORDER BY, LIMIT, etc.).
    join_patterns = [
        # LEFT JOIN pg_namespace n ON n.oid = c.relnamespace
        (r"(LEFT\s+JOIN\s+pg_namespace\s+n\s+ON\s+n\.oid\s*=\s*c\.relnamespace)"
         r"(\s+WHERE\s+[^;)]+?)(?=\s*(?:;|\)|LIMIT|ORDER|GROUP|UNION|$))",
         "n"),
        # LEFT JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        (r"(LEFT\s+JOIN\s+pg_catalog\.pg_namespace\s+n\s+ON\s+n\.oid\s*=\s*c\.relnamespace)"
         r"(\s+WHERE\s+[^;)]+?)(?=\s*(?:;|\)|LIMIT|ORDER|GROUP|UNION|$))",
         "n"),
        # JOIN pg_namespace ns on ns.oid = c.relnamespace
        (r"(JOIN pg_namespace\s+ns\s+on\s+ns\.oid\s*=\s*c\.relnamespace)"
         r"(\s+WHERE\s+[^;)]+?)(?=\s*(?:;|\)|LIMIT|ORDER|GROUP|UNION|$))",
         "ns"),
        # pg_class , pg_namespace where pg_class.relnamespace = pg_namespace.oid
        (r"(pg_class\s*,\s*pg_namespace\s+where\s+pg_class\.relnamespace\s*=\s*pg_namespace\.oid)"
         r"(\s+[^;)]+?)(?=\s*(?:;|\)|LIMIT|ORDER|GROUP|UNION|$))",
         "pg_namespace"),
    ]
    for pat, alias in join_patterns:
        pattern = re.compile(pat, re.IGNORECASE | re.DOTALL)
        m = pattern.search(sql)
        if m:
            join_clause = m.group(1)
            where_clause = m.group(2)
            # If the WHERE already filters by nspname with the same alias,
            # rewrite the existing filter rather than adding a new one.
            existing = re.search(
                rf"\b{re.escape(alias)}\.nspname\s*=\s*'[^']*'",
                where_clause, re.IGNORECASE,
            )
            if existing:
                new_where = re.sub(
                    rf"\b{re.escape(alias)}\.nspname\s*=\s*'[^']*'",
                    f"{alias}.nspname = '{safe}'",
                    where_clause, count=1,
                )
                return sql.replace(m.group(0), f"{join_clause}{new_where}", 1)
            stripped = where_clause.rstrip()
            return sql.replace(m.group(0), f"{join_clause}{stripped} AND {alias}.nspname = '{safe}'", 1)

    # --- Pattern 4: pg_stat_all_tables / pg_statio_all_*
    # We have to be careful: some queries already filter by
    # `schemaname not in (...)` — in that case we REPLACE the NOT-IN
    # with an equality.  Otherwise we append.
    stat_view = re.search(
        r"FROM\s+(pg_stat_all_tables|pg_statio_all_tables|pg_statio_all_indexes|pg_catalog\.pg_stat_all_tables|pg_catalog\.pg_statio_all_tables|pg_catalog\.pg_statio_all_indexes)\b",
        sql, re.IGNORECASE,
    )
    if stat_view:
        # First handle `where schemaname not in (…)` → replace with equality
        not_in = re.search(
            r"\bwhere\s+schemaname\s+not\s+in\s*\([^)]+\)",
            sql, re.IGNORECASE,
        )
        if not_in:
            new_clause = f"where schemaname = '{safe}'"
            return sql[:not_in.start()] + new_clause + sql[not_in.end():]
        # `and schemaname not in (…)` (in a multi-condition WHERE) — also rewrite
        not_in2 = re.search(
            r"\band\s+schemaname\s+not\s+in\s*\([^)]+\)",
            sql, re.IGNORECASE,
        )
        if not_in2:
            new_clause = f"and schemaname = '{safe}'"
            return sql[:not_in2.start()] + new_clause + sql[not_in2.end():]
        # Look for `where …` to extend
        where_match = re.search(r"\bwhere\b", sql, re.IGNORECASE)
        if where_match:
            # Find the end of this WHERE clause (next `;` or end)
            end_match = re.search(r";", sql[where_match.end():])
            end = where_match.end() + end_match.start() if end_match else len(sql)
            # Insert `AND schemaname = '<schema>'` at the end of the WHERE
            # (just before the terminator).  Strip a trailing
            # ORDER BY ... LIMIT ... first so the filter sits before it.
            tail = sql[where_match.end():end].rstrip()
            tail = re.sub(r"\s+(order\s+by|group\s+by|limit)\b.*$",
                          "", tail, flags=re.IGNORECASE | re.DOTALL)
            rebuilt = f"{tail} AND schemaname = '{safe}'"
            return sql[:where_match.end()] + rebuilt + sql[end:]
        # No WHERE at all: add one just before LIMIT / ORDER BY / `;`
        tail_match = re.search(r"(\s+(?:order\s+by|limit)\b|;)",
                               sql[stat_view.end():], re.IGNORECASE)
        if tail_match:
            insert_at = stat_view.end() + tail_match.start()
            return (sql[:insert_at]
                    + f" WHERE schemaname = '{safe}'"
                    + sql[insert_at:])
        # Nothing at all: append before `;`
        semi = sql.rfind(";")
        if semi >= 0:
            return sql[:semi] + f" WHERE schemaname = '{safe}'" + sql[semi:]
        return sql + f" WHERE schemaname = '{safe}'"
    # --- Pattern 6: information_schema.table_constraints / columns ---
    # The `PK_FK_using_numeric_or_integer_data_type` section uses a CTE
    # `column_data_type` over `information_schema.table_constraints` /
    # `key_column_usage`, then a final SELECT that joins
    # `information_schema.columns i, column_data_type c`.  The schema
    # column is `c.table_schema` (and `i.table_schema`).  We inject
    # `c.table_schema = '<schema>'` into the OUTER query (the CTE
    # `where` clause also accepts a `kcu.table_schema` filter, but
    # putting the filter in the CTE is cleaner and removes the
    # information_schema cross-join rows).
    if "information_schema.table_constraints" in sql.lower() \
            and "information_schema.key_column_usage" in sql.lower():
        # Strategy: add `kcu.table_schema = '<schema>'` to the CTE's
        # WHERE.  The CTE pulls from
        # `information_schema.table_constraints tco join … kcu` and the
        # `where` clause currently has
        # `tco.constraint_type in (…)`.  Append to it.
        cte_where = re.search(
            r"where\s+tco\.constraint_type\s+in\s*\([^)]+\)",
            sql, re.IGNORECASE,
        )
        if cte_where:
            end = cte_where.end()
            return (sql[:end]
                    + f" AND kcu.table_schema = '{safe}'"
                    + sql[end:])

    # --- Pattern 7: Schema_Info object list ---
    # The `Schema_Info` section has:
    #     select nsp.nspname as schema, … from pg_class cls
    #       join pg_namespace nsp on nsp.oid = cls.relnamespace
    # We need to inject a `nsp.nspname = '<schema>'` predicate into the
    # JOIN itself (no WHERE clause exists in this statement).
    if re.search(
        r"join\s+pg_namespace\s+nsp\s+on\s+nsp\.oid\s*=\s*cls\.relnamespace",
        sql, re.IGNORECASE,
    ):
        return re.sub(
            r"(join\s+pg_namespace\s+nsp\s+on\s+nsp\.oid\s*=\s*cls\.relnamespace)\b",
            rf"\1 AND nsp.nspname = '{safe}'",
            sql, count=1, flags=re.IGNORECASE,
        )

    # No recognised pattern — leave the SQL alone.
    return sql


# Schemas that should never be rewritten, even when the user picks a
# non-public target schema.  Queries against pg_catalog / information_schema
# are part of the dashboard's own diagnostic surface and must keep
# running against the system catalogs.
_KEEP_AS_PUBLIC_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")


def _rewrite_public_refs(sql: str, schema: str) -> str:
    """Rewrite `public.<identifier>` references in `sql` to `<schema>.<identifier>`.

    The pg_collector source hardcodes `public.<table>` in most of its
    queries.  When the user filters by a non-public schema we have to
    rewrite those references so the query actually reads from the chosen
    schema.  This is best-effort: it covers the common case (table
    references in FROM/JOIN clauses) and leaves anything more exotic
    (e.g. `public.<table>` inside a string literal) alone.
    """
    import re
    safe = schema.replace("'", "''")
    pattern = re.compile(
        r"\bpublic\.("
        r"\"[^\"]+\""      # "double-quoted ident"
        r"|`[^`]+`"        # `backtick ident` (mysql-style, rare in pg)
        r"|[A-Za-z_][A-Za-z0-9_]*"  # bare ident
        r")"
    )

    def _sub(m: re.Match) -> str:
        ident = m.group(1)
        return f"{safe}.{ident}"

    out_lines = []
    for line in sql.splitlines():
        segments: list[str] = []
        i = 0
        in_string = False
        buf: list[str] = []
        while i < len(line):
            ch = line[i]
            if in_string:
                buf.append(ch)
                if ch == "'":
                    if i + 1 < len(line) and line[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    in_string = False
                i += 1
                continue
            if ch == "'":
                segments.append("".join(buf))
                buf = []
                in_string = True
                buf.append(ch)
                i += 1
                continue
            buf.append(ch)
            i += 1
        segments.append("".join(buf))
        rebuilt: list[str] = []
        for idx, seg in enumerate(segments):
            if idx % 2 == 1:
                rebuilt.append(seg)
            else:
                rebuilt.append(pattern.sub(_sub, seg))
        out_lines.append("".join(rebuilt))
    return "\n".join(out_lines)


def _node(host: str) -> dict:
    """Build a node dict compatible with pg_client helpers.

    Prefer the vagrant per-VM key when the host can be matched against
    PG_NODES (by host or alias); fall back to the global default if the
    host is an IP we don't recognise (e.g. an external coordinator)."""
    token = (host or "").strip().lower()
    for n in PG_NODES:
        if token and token in (n["name"].lower(), n["alias"].lower(), n["host"].lower()):
            return with_defaults(n)
    return with_defaults({"host": host})


async def list_sections() -> list[dict]:
    """Return all extractable sections."""
    return [{
        "id": s.id,
        "label": s.label,
        "n_statements": len(s.statements),
    } for s in load_sections(SQL_PATH)]


async def run_section(host: str, anchor: str, dbname: str = "postgres",
                      statement_index: int = 0, schema: Optional[str] = None) -> dict:
    """Run the Nth statement of a section on `host` / `dbname`.

    When `schema` is set we wrap the statement in `SET search_path TO …`
    so queries that reference unqualified `public.<table>` (the pg_collector
    default) resolve to the user's chosen schema instead.
    """
    sec = get_section(SQL_PATH, anchor)
    if not sec:
        return {"ok": False, "error": f"unknown section: {anchor}"}
    stmts = sec["statements"]
    if not stmts:
        return {"ok": False, "error": f"no executable statements in {anchor}"}
    if statement_index < 0 or statement_index >= len(stmts):
        return {"ok": False, "error": f"statement_index out of range (0..{len(stmts)-1})"}
    node = _node(host)
    sql = stmts[statement_index]
    if schema:
        safe = schema.replace("'", "''")
        # Prepend `set_config('search_path', '<schema>')` to the statement
        # so any unqualified table names in the pg_collector query
        # resolve to the user's chosen schema.  Using `set_config(..., true)`
        # keeps the change transaction-scoped (we never leak the GUC
        # into other dashboard queries).  The multi-stmt path in
        # `execute_sql_async` runs both statements in one psql session
        # and then parses the LAST result set.
        sql = (
            f"SELECT set_config('search_path', '{safe}, public', true);\n"
            f"{sql}"
        )
        # Most pg_collector statements join `pg_class` with `pg_namespace`
        # but DON'T filter by nspname.  When a schema filter is active,
        # append a `n.nspname = '<schema>'` predicate to the inner-most
        # `pg_namespace` join so the result set only shows tables from
        # the chosen schema.  This is more reliable than rewriting
        # `public.<table>` references (the source uses `n.nspname AS
        # table_schema` rather than hardcoded `public.` prefixes).
        sql = _inject_schema_filter(sql, safe)
    try:
        res = await execute_sql_async(node, sql, dbname=dbname, max_rows=500)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "host": host, "dbname": dbname, "error": str(e),
                "section": sec["id"], "label": sec["label"]}
    return {
        "ok": True,
        "host": res.get("host", host),
        "dbname": res.get("dbname", dbname),
        "section": sec["id"],
        "label": sec["label"],
        "statement_index": statement_index,
        "n_statements": len(stmts),
        "columns": res.get("columns", []),
        "rows": res.get("rows", []),
        "row_count": res.get("row_count", 0),
        "truncated": res.get("truncated", False),
        "command_tag": res.get("command_tag"),
        "stderr": res.get("stderr", ""),
    }


# ----------------------------------------------------------------------
# AI Analyze — run every section in parallel and ask Ollama for a
# single consolidated risk report.  We pre-summarise each section to
# keep the prompt small (just the standout numeric values), then ask
# the model to categorise everything as critical / warning / ok and to
# suggest improvements.  The model is asked to return STRICT JSON so the
# UI can render cards without parsing free-form text.
# ----------------------------------------------------------------------

# Hard ceiling on how much text we feed to the LLM for one report.
# gemma4:31b has a 32k token window; we cap at ~40k characters to
# leave room for the response and the system prompt.
_PROMPT_BUDGET = 40_000


def _summarise_section(sec_id: str, label: str, statement_results: list[dict]) -> dict:
    """Reduce a section's full result set to a compact, model-friendly summary.

    We only send column names, total row count, and a few standout rows
    (small tables: all rows; large tables: head 5 + tail 2).  Raw rows
    often run into thousands of cells; sending them all would overflow
    even a 32k model.  This is enough for the model to spot obvious
    anomalies (large numbers, NULL counts, error text in `note`/`error`).
    """
    summary_rows: list[dict] = []
    total_rows = 0
    truncated_any = False
    errors: list[str] = []
    columns_all: list[str] = []
    for s in statement_results:
        if not s.get("ok"):
            err = s.get("error") or "unknown"
            errors.append(err[:200])
            continue
        cols = s.get("columns") or []
        columns_all = cols
        rs = s.get("rows") or []
        total_rows += len(rs)
        if s.get("truncated"):
            truncated_any = True
        if not rs:
            summary_rows.append({"note": f"statement {s.get('statement_index', 0)+1}: 0 rows"})
            continue
        # Send up to 8 standout rows for this statement.  Prefer rows
        # with `error` / `note` / `warning` columns if they look
        # suspicious (anything containing 'err', 'warn', 'fail', 'invalid',
        # 'dead', 'stuck' in the column name).
        flag_cols = [c for c in cols if re.search(
            r"err|warn|fail|invalid|dead|stuck|orphan|missing|invalid", c, re.I)]
        standout = []
        if flag_cols:
            for r in rs:
                for c in flag_cols:
                    v = r.get(c)
                    if v and re.search(r"err|warn|fail|invalid|dead|stuck|orphan", str(v), re.I):
                        standout.append({k: v for k, v in r.items() if v not in (None, "", 0, "0")})
                        if len(standout) >= 4:
                            break
                if len(standout) >= 4:
                    break
        if not standout:
            standout = [{k: r.get(k) for k in cols if r.get(k) not in (None, "", 0, "0")}
                        for r in rs[:5]]
        for r in standout:
            r2 = {k: v for k, v in r.items() if v is not None and v != ""}
            # Truncate any string cell to 240 chars to keep prompt small.
            r2 = {k: (str(v)[:240] + "…") if isinstance(v, str) and len(v) > 240 else v
                  for k, v in r2.items()}
            summary_rows.append(r2)
    return {
        "section": sec_id,
        "label": label,
        "rows": total_rows,
        "truncated": truncated_any,
        "columns": columns_all,
        "sample": summary_rows[:12],
        "errors": errors,
    }


async def _run_one_section(host: str, anchor: str, label: str,
                           dbname: str, schema: Optional[str],
                           max_stmt: int = 4) -> dict:
    """Run a section's first `max_stmt` statements on the target host.

    Statements beyond the cap are skipped to keep the analysis run
    bounded.  The Transaction_ID_TXID section has 28 statements — we
    run the first 4 because they're the most informative (per-database
    wraparound health) and the rest are typically empty when the
    cluster is healthy.
    """
    sec = get_section(SQL_PATH, anchor)
    if not sec:
        return {"section": anchor, "label": label, "ok": False, "error": "section not found",
                "row_count": 0, "truncated": False, "rows": [], "columns": []}
    stmts = sec["statements"][:max_stmt]
    out: list[dict] = []
    for idx, sql in enumerate(stmts):
        run_sql = sql
        if schema:
            safe = schema.replace("'", "''")
            run_sql = (
                f"SELECT set_config('search_path', '{safe}, public', true);\n"
                f"{run_sql}"
            )
            run_sql = _inject_schema_filter(run_sql, safe)
        try:
            res = await execute_sql_async(_node(host), run_sql, dbname=dbname, max_rows=500)
            out.append({
                "ok": True, "statement_index": idx,
                "columns": res.get("columns", []),
                "rows": res.get("rows", []),
                "row_count": res.get("row_count", 0),
                "truncated": res.get("truncated", False),
                "command_tag": res.get("command_tag"),
                "stderr": (res.get("stderr") or "")[:200],
            })
        except Exception as e:  # noqa: BLE001
            out.append({
                "ok": False, "statement_index": idx,
                "error": f"{type(e).__name__}: {e}"[:240],
                "rows": [], "columns": [], "row_count": 0,
                "truncated": False,
            })
    total = sum(s.get("row_count", 0) for s in out if s.get("ok"))
    return {
        "section": anchor, "label": label, "ok": True,
        "statements": out, "row_count": total,
    }


async def analyze_all_sections(
    host: str, dbname: str = "postgres", schema: Optional[str] = None,
    model: Optional[str] = None,
) -> dict:
    """Run every pg_collector section and produce an AI risk report."""
    started = time.time()
    sections = load_sections(SQL_PATH)
    if not sections:
        return {"ok": False, "error": "no sections parsed from pg_collector.sql"}

    # Run all sections in parallel — but throttle so we don't open
    # 40 simultaneous SSH sessions to the same host (paramiko gets
    # unhappy with concurrent banner reads).  A semaphore of 3 is the
    # sweet spot for the vagrant sshd on this machine: 6 triggered
    # "Connection reset by peer" banner errors during testing.
    sem = asyncio.Semaphore(3)

    async def _throttled(sec_id, sec_label):
        async with sem:
            return await _run_one_section(host, sec_id, sec_label, dbname, schema, max_stmt=4)

    tasks = [_throttled(s.id, s.label) for s in sections]
    raw = await asyncio.gather(*tasks, return_exceptions=True)

    section_results: list[dict] = []
    section_summaries: list[dict] = []
    failed = 0
    for sec, res in zip(sections, raw):
        if isinstance(res, Exception):
            failed += 1
            section_results.append({
                "id": sec.id, "label": sec.label, "ok": False,
                "row_count": 0, "error": str(res)[:200],
            })
            continue
        ok = bool(res.get("ok"))
        if not ok:
            failed += 1
        section_results.append({
            "id": sec.id, "label": sec.label, "ok": ok,
            "row_count": res.get("row_count", 0),
            "error": (res.get("error") or "") if not ok else "",
        })
        section_summaries.append(_summarise_section(sec.id, sec.label, res.get("statements") or []))

    # Build a *slim* payload for the LLM.  Local testing showed that
    # llama3:latest stops after one word ("This", "Here") when the
    # prompt is > 20k characters, and gemma4:31b takes 5+ minutes on
    # 27k characters.  Keeping the payload under ~16k makes llama3
    # return proper JSON in 10-30s on this hardware.
    slim: list[dict] = []
    for s in section_summaries:
        s2 = {
            "section": s.get("section"),
            "label": s.get("label"),
            "rows": s.get("rows", 0),
            "truncated": s.get("truncated", False),
            "errors": (s.get("errors") or [])[:1],
        }
        sample = []
        for r in (s.get("sample") or [])[:3]:
            sample.append({k: (str(v)[:120] if isinstance(v, str) else v)
                           for k, v in r.items() if v is not None and v != ""})
        s2["sample"] = sample
        slim.append(s2)
    payload = {
        "host": host,
        "dbname": dbname,
        "schema": schema or "(all schemas)",
        "section_summaries": slim,
    }
    payload_json = json.dumps(payload, default=str)
    if len(payload_json) > _PROMPT_BUDGET:
        # Fallback: drop the per-section sample rows entirely.  Row
        # counts and error strings are still sent, which is enough
        # for the model to flag obvious problems.
        payload["section_summaries"] = [
            {k: v for k, v in s.items() if k in ("section", "label", "rows", "truncated", "errors")}
            for s in slim
        ]
        payload_json = json.dumps(payload, default=str)

    system_prompt = (
        "You are a senior PostgreSQL DBA. You will be given a JSON dump of "
        "summary statistics from the AWS Labs pg_collector script (database "
        "sizes, table sizes, bloat, vacuum stats, replication, sessions, "
        "indexes, configuration, etc.) for a single Postgres host. Your job "
        "is to produce a STRICT JSON object with this exact shape and "
        "NOTHING else (no prose, no markdown, no code fences):\n\n"
        "{\n"
        '  "summary": "<2-4 sentence executive summary of overall health>",\n'
        '  "findings": [\n'
        '    {\n'
        '      "level": "crit" | "warn" | "ok",\n'
        '      "title": "<short headline>",\n'
        '      "detail": "<1-2 sentence explanation citing the data>",\n'
        '      "section": "<pg_collector section name this came from>"\n'
        "    }\n"
        "  ],\n"
        '  "suggestions": [\n'
        '    {\n'
        '      "title": "<what to do>",\n'
        '      "detail": "<why and how>",\n'
        '      "command": "<safe SQL or config change, or empty>"\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        "Rules:\n"
        "- Categorise: crit = data loss / outage risk (wraparound, replication "
        "down, invalid indexes, locks, missing replicas).  warn = performance "
        "or hygiene (bloat > 30%, unused indexes, slow vacuum, large tables "
        "with no recent analyze, high connection count, suspicious settings). "
        "ok = things that look healthy and worth confirming.\n"
        "- Sort findings: crit first, then warn, then ok.\n"
        "- Maximum 25 findings total; maximum 10 suggestions.\n"
        "- Be specific: cite numbers, table names, host, schema.\n"
        "- For suggestions prefer safe, reversible changes (vacuum, analyze, "
        "reindex, parameter tuning, adding an index).  Never recommend "
        "destructive actions.\n"
        "- If everything looks fine, return a short summary and a few ok-level "
        "findings — do not invent problems.\n"
        "- Output ONLY the JSON object, with no commentary."
    )

    chosen_model = model or chatbot.DEFAULT_MODEL
    try:
        import httpx
        async with httpx.AsyncClient(timeout=300.0) as c:
            r = await c.post(
                f"{chatbot.OLLAMA_BASE_URL}/api/chat",
                json={
                    "model": chosen_model,
                    "stream": False,
                    "options": {"num_predict": 4096, "temperature": 0.2},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": payload_json},
                    ],
                },
            )
            r.raise_for_status()
            data = r.json()
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"Ollama call failed: {type(e).__name__}: {e}",
            "host": host, "dbname": dbname, "schema": schema or "",
            "sections_total": len(sections),
            "sections_ok": len(sections) - failed, "sections_failed": failed,
            "sections": section_results,
            "elapsed_s": round(time.time() - started, 1),
            "model": chosen_model,
        }

    content = (data.get("message", {}) or {}).get("content", "").strip()
    parsed = _extract_json(content)
    if parsed is None:
        return {
            "ok": False,
            "error": "model did not return valid JSON",
            "raw": content[:4000],
            "host": host, "dbname": dbname, "schema": schema or "",
            "sections_total": len(sections),
            "sections_ok": len(sections) - failed, "sections_failed": failed,
            "sections": section_results,
            "elapsed_s": round(time.time() - started, 1),
            "model": chosen_model,
        }

    findings = parsed.get("findings") or []
    suggestions = parsed.get("suggestions") or []
    summary = parsed.get("summary") or ""
    if not isinstance(findings, list):    findings = []
    if not isinstance(suggestions, list): suggestions = []

    return {
        "ok": True,
        "host": host, "dbname": dbname, "schema": schema or "",
        "model": chosen_model,
        "elapsed_s": round(time.time() - started, 1),
        "sections_total": len(sections),
        "sections_ok": len(sections) - failed, "sections_failed": failed,
        "sections": section_results,
        "summary": str(summary),
        "findings": findings,
        "suggestions": suggestions,
    }


def _extract_json(text: str):
    """Pull the first JSON object out of `text`, even if it's wrapped in
    ```json … ``` fences.  Returns the parsed value or None."""
    if not text:
        return None
    s = text.strip()
    # Strip leading/trailing ``` fences
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
        s = re.sub(r"\s*```\s*$", "", s)
    # Try direct parse
    try:
        return json.loads(s)
    except Exception:
        pass
    # Find the outermost {...} block
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None
