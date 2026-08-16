"""AI-assisted PostgreSQL performance analysis.

Each `analyse_*` coroutine returns a dict that is *both*:

  1. the raw result set the dashboard can render as a table, and
  2. the input to a small rule engine (`evaluate_rules`) that produces
     a list of plain-English recommendations ("Promote pgnode4", "Drop
     unused index X", "Investigate blocking query Y", etc.).

All data is gathered by running SQL over SSH on the currently-selected
pgnode (the leader when possible).  We never reach into pgx/psycopg2
directly because the dashboard host can't TCP-reach the Patroni
private network — we tunnel through SSH instead.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

from dashboard import hosts as hosts_mod
from dashboard.ssh_client import ssh_run
from dashboard.pg_client import _psql_query


# ---------------------------------------------------------------------------
# Node resolution
# ---------------------------------------------------------------------------

def _leader_node() -> dict:
    """Return the ssh-creds dict for the current Patroni leader.  Falls back
    to the first pgnode if the leader can't be discovered (e.g. cluster
    split-brain or DSN failure)."""
    import urllib.request
    import json as _json
    for vm in hosts_mod.PG_NODES:
        try:
            with urllib.request.urlopen(f"http://{vm['host']}:8008/cluster", timeout=2) as r:
                cluster = _json.loads(r.read().decode())
            for m in cluster.get("members", []):
                if m.get("role") == "leader" and m.get("state") == "running":
                    name = m.get("name")
                    if name:
                        n = hosts_mod.find_host(name) or vm
                        n["_resolved_role"] = "leader"
                        return n
        except Exception:
            continue
    fallback = hosts_mod.PG_NODES[0]
    fallback["_resolved_role"] = "fallback"
    return fallback


# ---------------------------------------------------------------------------
# 1) Top tables by total size
# ---------------------------------------------------------------------------

async def big_tables_async(node: dict, dbname: str = "postgres", limit: int = 50,
                            schema: str | None = None) -> dict:
    schema_clause = ""
    if schema:
        s_ident = schema.replace("'", "''")
        schema_clause = f"AND t.schemaname = '{s_ident}'"
    rows = await _psql_query(node, f"""
        SELECT t.schemaname,
               t.relname                                       AS table_name,
               pg_total_relation_size(t.relid)                AS total_bytes,
               pg_relation_size(t.relid)                      AS heap_bytes,
               pg_indexes_size(t.relid)                       AS index_bytes,
               pg_total_relation_size(t.relid)
                   - pg_relation_size(t.relid) - COALESCE(pg_indexes_size(t.relid),0) AS toast_bytes,
               pg_size_pretty(pg_total_relation_size(t.relid)) AS total_pretty,
               s.n_live_tup, s.n_dead_tup,
               s.seq_scan, s.idx_scan
        FROM pg_catalog.pg_statio_user_tables t
        LEFT JOIN pg_stat_all_tables s ON s.relid = t.relid
        WHERE 1=1 {schema_clause}
        ORDER BY pg_total_relation_size(t.relid) DESC
        LIMIT {int(limit)}
    """, dbname=dbname, timeout=20)
    return {"host": node["host"], "dbname": dbname, "tables": rows}


# ---------------------------------------------------------------------------
# 2) Tables not vacuumed/analyzed recently
# ---------------------------------------------------------------------------

async def stale_tables_async(node: dict, dbname: str = "postgres", limit: int = 50,
                              schema: str | None = None) -> dict:
    schema_clause = ""
    if schema:
        s_ident = schema.replace("'", "''")
        schema_clause = f"AND s.schemaname = '{s_ident}'"
    rows = await _psql_query(node, f"""
        SELECT schemaname, relname                                   AS table_name,
               pg_total_relation_size(relid)                         AS total_bytes,
               pg_size_pretty(pg_total_relation_size(relid))          AS total_pretty,
               last_vacuum,    last_autovacuum,
               last_analyze,   last_autoanalyze,
               GREATEST(
                   COALESCE(last_vacuum,    'epoch'::timestamptz),
                   COALESCE(last_autovacuum,'epoch'::timestamptz),
                   COALESCE(last_analyze,   'epoch'::timestamptz),
                   COALESCE(last_autoanalyze,'epoch'::timestamptz)
               ) AS last_touched,
               EXTRACT(EPOCH FROM (now() - GREATEST(
                   COALESCE(last_vacuum,    'epoch'::timestamptz),
                   COALESCE(last_autovacuum,'epoch'::timestamptz),
                   COALESCE(last_analyze,   'epoch'::timestamptz),
                   COALESCE(last_autoanalyze,'epoch'::timestamptz)
               )))::bigint AS idle_seconds,
               s.n_live_tup, s.n_dead_tup,
               s.seq_scan,  s.idx_scan,
               s.n_tup_ins, s.n_tup_upd, s.n_tup_del
        FROM pg_stat_all_tables s
        WHERE s.schemaname NOT IN ('pg_catalog','information_schema')
          AND s.relname NOT LIKE 'pg\\_%' ESCAPE '\\'
          {schema_clause}
        ORDER BY last_touched ASC
        LIMIT {int(limit)}
    """, dbname=dbname, timeout=20)
    return {"host": node["host"], "dbname": dbname, "tables": rows}


# ---------------------------------------------------------------------------
# 3) Index usage (with unused-index detection)
# ---------------------------------------------------------------------------

async def index_usage_async(node: dict, dbname: str = "postgres", limit: int = 100,
                            schema: str | None = None) -> dict:
    schema_clause = ""
    if schema:
        s_ident = schema.replace("'", "''")
        schema_clause = f"AND s.schemaname = '{s_ident}'"
    rows = await _psql_query(node, f"""
        SELECT s.schemaname,
               s.relname                       AS table_name,
               s.indexrelname                  AS index_name,
               s.idx_scan,
               s.idx_tup_read,
               s.idx_tup_fetch,
               pg_relation_size(s.indexrelid) AS index_bytes,
               pg_size_pretty(pg_relation_size(s.indexrelid)) AS index_pretty,
               am.amname                       AS index_type,
               i.indisunique,
               i.indisprimary,
               pg_get_indexdef(s.indexrelid)   AS index_def,
               t.n_live_tup,
               t.n_dead_tup
        FROM pg_stat_user_indexes s
        JOIN pg_index i       ON i.indexrelid = s.indexrelid
        JOIN pg_class c       ON c.oid = s.indexrelid
        JOIN pg_am am         ON am.oid = c.relam
        JOIN pg_stat_user_tables t ON t.relid = s.relid
        WHERE 1=1 {schema_clause}
        ORDER BY s.idx_scan ASC, s.idx_tup_read ASC
        LIMIT {int(limit)}
    """, dbname=dbname, timeout=20)
    return {"host": node["host"], "dbname": dbname, "indexes": rows}


# ---------------------------------------------------------------------------
# 4) Long-running queries (>5min)
# ---------------------------------------------------------------------------

async def long_running_async(node: dict, dbname: str = "postgres", threshold_s: int = 300,
                              schema: str | None = None) -> dict:
    schema_clause = ""
    if schema:
        s_ident = schema.replace("'", "''")
        # pg_stat_activity has no schemaname directly; filter via pg_locks +
        # pg_class join so we can scope long-running activity to a schema.
        schema_clause = f"""
          AND EXISTS (
            SELECT 1 FROM pg_locks l
            JOIN pg_class c ON c.oid = l.relation
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE l.pid = pg_stat_activity.pid
              AND n.nspname = '{s_ident}'
          )
        """
    rows = await _psql_query(node, f"""
        SELECT pid, usename, datname, application_name,
               client_addr::text AS client_addr,
               state, wait_event_type, wait_event,
               EXTRACT(EPOCH FROM (now() - query_start))::bigint  AS duration_s,
               EXTRACT(EPOCH FROM (now() - xact_start))::bigint   AS xact_age_s,
               query_start::text, xact_start::text,
               LEFT(query, 2000) AS query
        FROM pg_stat_activity
        WHERE backend_type = 'client backend'
          AND state = 'active'
          {schema_clause}
          AND now() - query_start > interval '{int(threshold_s)} seconds'
        ORDER BY query_start ASC
    """, dbname=dbname, timeout=15)
    return {"host": node["host"], "dbname": dbname, "threshold_s": threshold_s, "queries": rows}


# ---------------------------------------------------------------------------
# 5) Blocking sessions
# ---------------------------------------------------------------------------

async def blocking_async(node: dict, dbname: str = "postgres",
                          schema: str | None = None) -> dict:
    schema_clause = ""
    if schema:
        s_ident = schema.replace("'", "''")
        schema_clause = f"""
          AND EXISTS (
            SELECT 1 FROM pg_locks l2
            JOIN pg_class c ON c.oid = l2.relation
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE l2.pid = blocked.pid
              AND n.nspname = '{s_ident}'
          )
        """
    rows = await _psql_query(node, f"""
        WITH blockers AS (
          SELECT blocked.pid        AS blocked_pid,
                 blocked.usename    AS blocked_user,
                 blocked.query      AS blocked_query,
                 EXTRACT(EPOCH FROM (now() - blocked.query_start))::bigint AS blocked_duration_s,
                 blocking.pid       AS blocking_pid,
                 blocking.usename   AS blocking_user,
                 blocking.query     AS blocking_query,
                 EXTRACT(EPOCH FROM (now() - blocking.query_start))::bigint AS blocking_duration_s,
                 bl.locktype
          FROM pg_stat_activity blocked
          JOIN pg_locks bl ON bl.pid = blocked.pid
          JOIN pg_locks kl ON kl.locktype = bl.locktype
                           AND kl.database IS NOT DISTINCT FROM bl.database
                           AND kl.relation IS NOT DISTINCT FROM bl.relation
                           AND kl.page     IS NOT DISTINCT FROM bl.page
                           AND kl.tuple    IS NOT DISTINCT FROM bl.tuple
                           AND kl.transactionid IS NOT DISTINCT FROM bl.transactionid
                           AND kl.pid <> bl.pid
                           AND kl.granted
          JOIN pg_stat_activity blocking ON blocking.pid = kl.pid
          WHERE NOT bl.granted
            AND blocked.backend_type = 'client backend'
            {schema_clause}
        )
        SELECT * FROM blockers
        ORDER BY blocked_duration_s DESC
    """, dbname=dbname, timeout=20)
    return {"host": node["host"], "dbname": dbname, "blockers": rows}


# ---------------------------------------------------------------------------
# 6) Replica status (pg_stat_replication from the leader)
# ---------------------------------------------------------------------------

async def replica_status_async(node: dict, dbname: str = "postgres") -> dict:
    # Only meaningful when the source node is a leader.  We still try on
    # replicas; pg_stat_replication will simply be empty there.
    rows = await _psql_query(node, """
        SELECT pid, usename, application_name,
               client_addr::text                       AS client_addr,
               state, sync_state, sync_priority,
               sent_lsn::text  AS sent_lsn,
               write_lsn::text AS write_lsn,
               flush_lsn::text AS flush_lsn,
               replay_lsn::text AS replay_lsn,
               (sent_lsn  - write_lsn)::bigint         AS write_lag_bytes,
               (write_lsn - flush_lsn)::bigint         AS flush_lag_bytes,
               (flush_lsn - replay_lsn)::bigint        AS replay_lag_bytes,
               COALESCE(write_lag::text,  '')          AS write_lag,
               COALESCE(flush_lag::text,  '')          AS flush_lag,
               COALESCE(replay_lag::text, '')          AS replay_lag
        FROM pg_stat_replication
        ORDER BY client_addr
    """, dbname=dbname, timeout=15)
    in_recovery = await _psql_query(node,
        "SELECT pg_is_in_recovery() AS in_recovery, "
        "       (SELECT pg_postmaster_start_time())::text AS started", dbname=dbname, timeout=5)
    return {"host": node["host"], "dbname": dbname,
            "in_recovery": (in_recovery[0] if in_recovery else {}).get("in_recovery"),
            "replicas": rows}


# ---------------------------------------------------------------------------
# Rule engine
# ---------------------------------------------------------------------------

def _sev(level: str) -> int:
    return {"info": 0, "warn": 1, "high": 2, "critical": 3}.get(level, 0)


def evaluate_rules(payload: dict) -> list[dict]:
    """Run rule-based analysis on a payload that combines the 6 analyses.

    `payload` shape (only the keys we need; missing ones are skipped):

      {
        "tables":      [ {table_name, total_bytes, seq_scan, idx_scan, ...}, ... ],
        "stale":       [ {table_name, idle_seconds, n_dead_tup, ...}, ... ],
        "indexes":     [ {index_name, table_name, idx_scan, index_bytes, ...}, ... ],
        "long":        [ {pid, duration_s, ...}, ... ],
        "blocking":    [ {blocked_pid, blocking_pid, blocked_duration_s, ...}, ... ],
        "replicas":    [ {client_addr, replay_lag, replay_lag_bytes, ...}, ... ],
        "patroni":     { ... raw /cluster response ... }   (optional),
        "leader":      "pgnode1"                            (optional),
      }
    """
    recs: list[dict] = []

    # ---- Replica lag --------------------------------------------------
    for r in (payload.get("replicas") or []):
        lag_s = _parse_lag_seconds(r.get("replay_lag"))
        if lag_s is None:
            continue
        if lag_s >= 30:
            recs.append({
                "id": f"replica-lag-critical-{r.get('client_addr')}",
                "category": "replication",
                "severity": "critical",
                "title": f"Replica {r.get('client_addr')} is lagging {lag_s:.1f}s",
                "detail": ("Replica is more than 30 s behind the primary. "
                           "Apps reading from it will see stale data, and "
                           "failover may refuse to promote it."),
                "suggested_action": "Investigate network/disk on replica, or throttle heavy write load on the primary.",
            })
        elif lag_s >= 5:
            recs.append({
                "id": f"replica-lag-warn-{r.get('client_addr')}",
                "category": "replication",
                "severity": "warn",
                "title": f"Replica {r.get('client_addr')} lag is {lag_s:.1f}s",
                "detail": "Replication lag is above the 5 s soft threshold.",
                "suggested_action": "Check replica apply_worker / network throughput.",
            })
        elif lag_s >= 1:
            recs.append({
                "id": f"replica-lag-info-{r.get('client_addr')}",
                "category": "replication",
                "severity": "info",
                "title": f"Replica {r.get('client_addr')} lag is {lag_s*1000:.0f} ms",
                "detail": "Lag is small but worth watching if it trends up.",
                "suggested_action": "None — monitor only.",
            })

    # ---- Blocking sessions -------------------------------------------
    for b in (payload.get("blocking") or []):
        d = b.get("blocked_duration_s") or 0
        if d >= 60:
            recs.append({
                "id": f"blocking-critical-{b.get('blocked_pid')}",
                "category": "concurrency",
                "severity": "critical",
                "title": f"PID {b.get('blocked_pid')} blocked for {d}s by PID {b.get('blocking_pid')}",
                "detail": (f"Blocked query: {b.get('blocked_query','')[:160]}\n"
                           f"Blocking query: {b.get('blocking_query','')[:160]}"),
                "suggested_action": (
                    f"Consider `SELECT pg_cancel_backend({b.get('blocking_pid')})` "
                    f"or `pg_terminate_backend(...)` if the blocker is stuck."
                ),
            })
        else:
            recs.append({
                "id": f"blocking-warn-{b.get('blocked_pid')}",
                "category": "concurrency",
                "severity": "warn",
                "title": f"PID {b.get('blocked_pid')} is blocked by PID {b.get('blocking_pid')}",
                "detail": f"Blocked for {d}s.",
                "suggested_action": "Review transaction scope and add an index if the lock is on a hot row range.",
            })

    # ---- Long running queries ----------------------------------------
    for q in (payload.get("long") or []):
        dur = q.get("duration_s") or 0
        if dur >= 1800:  # 30 min
            recs.append({
                "id": f"long-q-critical-{q.get('pid')}",
                "category": "workload",
                "severity": "critical",
                "title": f"Query on PID {q.get('pid')} has been running for {dur//60} min",
                "detail": (q.get("query") or "")[:400],
                "suggested_action": f"Candidate for `SELECT pg_cancel_backend({q.get('pid')})` if it is no longer needed.",
            })
        elif dur >= 600:
            recs.append({
                "id": f"long-q-warn-{q.get('pid')}",
                "category": "workload",
                "severity": "warn",
                "title": f"Query on PID {q.get('pid')} has been running for {dur//60} min",
                "detail": (q.get("query") or "")[:400],
                "suggested_action": "Investigate.  Consider `EXPLAIN (ANALYZE, BUFFERS)` after cancellation.",
            })

    # ---- Unused indexes ----------------------------------------------
    UNUSED_INDEX_SIZE_MB = 50  # don't suggest dropping small indexes
    for idx in (payload.get("indexes") or []):
        scan = idx.get("idx_scan") or 0
        is_unique = idx.get("indisunique") or idx.get("indisprimary")
        size_b = idx.get("index_bytes") or 0
        if is_unique or scan > 0:
            continue
        if size_b < UNUSED_INDEX_SIZE_MB * 1024 * 1024:
            continue
        recs.append({
            "id": f"unused-idx-{idx.get('index_name')}",
            "category": "indexing",
            "severity": "warn",
            "title": f"Index `{idx.get('index_name')}` on {idx.get('table_name')} is unused and weighs {idx.get('index_pretty','')}",
            "detail": (f"idx_scan=0 since stats reset. Definition:\n"
                       f"{(idx.get('index_def') or '')[:200]}"),
            "suggested_action": (
                f"Validate in a maintenance window, then `DROP INDEX CONCURRENTLY "
                f"\"{idx.get('index_name')}\";` to reclaim {idx.get('index_pretty','')}."
            ),
        })

    # ---- Stale vacuum / analyze --------------------------------------
    for t in (payload.get("stale") or []):
        # Skip system tables (information_schema, pg_catalog, etc.)
        schema = t.get("schemaname", "")
        relname = t.get("table_name", "")
        if schema in ("pg_catalog", "information_schema") or relname.startswith("pg_"):
            continue
        idle = t.get("idle_seconds") or 0
        dead = t.get("n_dead_tup") or 0
        size_b = t.get("total_bytes") or 0
        if idle >= 7 * 86400 and dead > 100_000 and size_b > 100 * 1024 * 1024:
            recs.append({
                "id": f"stale-vac-{schema}-{relname}",
                "category": "maintenance",
                "severity": "warn",
                "title": f"Table {schema}.{relname} has not been vacuumed for {idle//86400} d ({dead} dead tuples)",
                "detail": "Risk of bloat / transaction ID wraparound.",
                "suggested_action": "Trigger autovacuum or schedule a manual `VACUUM (ANALYZE)`.",
            })
        if idle >= 30 * 86400:
            recs.append({
                "id": f"stale-analyze-{schema}-{relname}",
                "category": "maintenance",
                "severity": "info",
                "title": f"Table {schema}.{relname} has not been ANALYZE'd for {idle//86400} d",
                "detail": "Planner may be using stale statistics.",
                "suggested_action": "Run `ANALYZE` on this table.",
            })

    # ---- High seq-scan ratio on large table --------------------------
    for t in (payload.get("tables") or []):
        schema = t.get("schemaname", "")
        if schema in ("pg_catalog", "information_schema"):
            continue
        size_b = t.get("total_bytes") or 0
        seq = t.get("seq_scan") or 0
        idx = t.get("idx_scan") or 0
        if size_b < 50 * 1024 * 1024:  # < 50 MB, seq scans are fine
            continue
        if seq + idx < 1000:
            continue
        if idx == 0 and seq > 0:
            recs.append({
                "id": f"seqscan-{schema}-{t.get('table_name')}",
                "category": "indexing",
                "severity": "warn",
                "title": f"Table {schema}.{t.get('table_name')} ({t.get('total_pretty','')}) has only sequential scans",
                "detail": f"seq_scan={seq}, idx_scan=0.  This typically means a missing index on a heavily-filtered column.",
                "suggested_action": "Identify the most common WHERE/JOIN columns and add an index.  Use `auto_explain` to capture plans.",
            })
        elif seq > 5 * idx and seq > 1000:
            recs.append({
                "id": f"seqscan-dominant-{schema}-{t.get('table_name')}",
                "category": "indexing",
                "severity": "info",
                "title": f"Table {schema}.{t.get('table_name')} ({t.get('total_pretty','')}) is doing many more seq scans than index scans",
                "detail": f"seq_scan={seq}, idx_scan={idx}.",
                "suggested_action": "Review slow-query log for queries on this table and add or re-tune indexes.",
            })

    # ---- Patroni cluster health --------------------------------------
    patroni = payload.get("patroni") or {}
    members = patroni.get("members") or []
    paused = patroni.get("pause")
    leaders = [m for m in members if m.get("role") == "leader" and m.get("state") == "running"]
    if paused:
        recs.append({
            "id": "patroni-paused",
            "category": "patroni",
            "severity": "high",
            "title": "Patroni cluster is PAUSED — automatic failover is disabled",
            "detail": "If the leader dies the cluster will not elect a new one.",
            "suggested_action": "Run `patronictl -c /etc/patroni.yml resume` once the planned maintenance is done.",
        })
    if len(leaders) == 0 and members:
        recs.append({
            "id": "no-leader",
            "category": "patroni",
            "severity": "critical",
            "title": "No Patroni leader is in the 'running' state",
            "detail": "Writes through the HAProxy write VIP will fail.",
            "suggested_action": "Inspect each member with `patronictl -c /etc/patroni.yml list` and restart Patroni on stuck members.",
        })
    elif len(leaders) > 1:
        recs.append({
            "id": "split-brain",
            "category": "patroni",
            "severity": "critical",
            "title": f"{len(leaders)} Patroni leaders are reporting 'running' — possible split-brain",
            "detail": "Cluster is in an unsafe state.",
            "suggested_action": "Stop the extra leader immediately and check etcd/DCS quorum.",
        })

    # ---- Sort by severity (desc) then category -----------------------
    recs.sort(key=lambda r: (-_sev(r.get("severity", "info")), r.get("category", "")))
    return recs


def _parse_lag_seconds(s) -> Optional[float]:
    """Convert Postgres interval text to seconds.

    `replay_lag` is a string like '00:00:00.523' or '00:05:12' or None.
    """
    if not s:
        return None
    try:
        s = str(s).strip()
        if not s:
            return None
        if ":" in s:
            parts = s.split(":")
            if len(parts) == 3:
                h, m, sec = parts
                return int(h) * 3600 + int(m) * 60 + float(sec)
            if len(parts) == 2:
                m, sec = parts
                return int(m) * 60 + float(sec)
        return float(s)
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Summary fetch used by the dashboard — runs the 6 analyses in parallel and
# then runs the rule engine.
# ---------------------------------------------------------------------------

async def full_performance_report(dbname: str = "postgres",
                                    schema: str = "public") -> dict:
    leader = _leader_node()
    return await _gather_report(leader, dbname, schema)


async def full_performance_report_for(node: dict, dbname: str = "postgres",
                                      schema: str = "public") -> dict:
    """Same as `full_performance_report`, but uses the supplied node directly
    instead of discovering the leader.  The node is used as the data source;
    Patroni cluster info is still fetched from `:8008/cluster` on the same
    host so the rule engine gets accurate state."""
    return await _gather_report(node, dbname, schema)


async def _gather_report(node: dict, dbname: str, schema: str = "public") -> dict:
    schema_filter = (schema or "public").strip()
    no_filter = schema_filter.lower() in ("", "all", "*")

    tables_t, stale_t, idx_t, long_t, block_t, repl_t = await asyncio.gather(
        big_tables_async(node, dbname, schema=None if no_filter else schema_filter),
        stale_tables_async(node, dbname, schema=None if no_filter else schema_filter),
        index_usage_async(node, dbname, schema=None if no_filter else schema_filter),
        long_running_async(node, dbname, schema=None if no_filter else schema_filter),
        blocking_async(node, dbname, schema=None if no_filter else schema_filter),
        replica_status_async(node, dbname),
    )
    payload = {
        "host": node.get("host"),
        "leader": node.get("name") or node.get("host"),
        "dbname": dbname,
        "schema": schema_filter if not no_filter else "all",
        "tables":    tables_t.get("tables", []),
        "stale":     stale_t.get("tables", []),
        "indexes":   idx_t.get("indexes", []),
        "long":      long_t.get("queries", []),
        "blocking":  block_t.get("blockers", []),
        "replicas":  repl_t.get("replicas", []),
    }
    # Fetch Patroni /cluster for the rule engine (best-effort).
    import urllib.request, json as _json
    try:
        with urllib.request.urlopen(f"http://{node['host']}:8008/cluster", timeout=2) as r:
            payload["patroni"] = _json.loads(r.read().decode())
    except Exception as e:
        payload["patroni"] = {"error": f"{type(e).__name__}: {e}"}

    payload["recommendations"] = evaluate_rules(payload)
    payload["generated_at"] = int(time.time())
    return payload
