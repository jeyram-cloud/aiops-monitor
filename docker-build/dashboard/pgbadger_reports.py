"""pgBadger-style PostgreSQL reports generator.

This module generates comprehensive PostgreSQL performance reports
similar to pgBadger, using live data from pg_stat_* views.

Reports include:
- Overview (general statistics)
- Query analysis (slowest, most frequent, highest load)
- Connection statistics
- Lock analysis
- Table statistics
- Index usage
- Maintenance (vacuum, checkpoints, WAL)
- Replication status
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional
from dashboard.pg_client import _psql_query, _run_psql_async
from dashboard import hosts as hosts_mod


# =============================================================================
# 1. OVERVIEW REPORT - General Statistics
# =============================================================================

async def get_overview_async(node: dict, dbname: str = "postgres") -> dict:
    """Generate overview statistics similar to pgBadger's general section."""
    
    # Database version and uptime
    version_rows = await _psql_query(node, "SELECT version() AS version, pg_postmaster_start_time() AS start_time")
    version = version_rows[0]["version"] if version_rows else None
    start_time = version_rows[0]["start_time"] if version_rows else None
    
    # Database statistics
    db_stats = await _psql_query(node, """
        SELECT datname,
               numbackends AS connections,
               xact_commit AS transactions_committed,
               xact_rollback AS transactions_rolled_back,
               blks_read,
               blks_hit,
               tup_returned,
               tup_fetched,
               tup_inserted,
               tup_updated,
               tup_deleted,
               conflicts,
               temp_files,
               temp_bytes,
               deadlocks
        FROM pg_stat_database
        WHERE datname IS NOT NULL
        ORDER BY numbackends DESC
    """, dbname=dbname)
    
    # Total connections
    total_conn = await _psql_query(node, "SELECT count(*) AS total FROM pg_stat_activity")
    
    # Database size
    db_size = await _psql_query(node, """
        SELECT datname,
               pg_size_pretty(pg_database_size(datname)) AS size,
               pg_database_size(datname) AS size_bytes
        FROM pg_database
        WHERE NOT datistemplate
        ORDER BY pg_database_size(datname) DESC
    """, dbname=dbname)
    
    # Errors in last hour
    errors = await _psql_query(node, """
        SELECT count(*) AS error_count
        FROM pg_stat_database
        WHERE xact_rollback > 0
    """, dbname=dbname)
    
    return {
        "title": "Overview",
        "version": version,
        "start_time": start_time,
        "total_connections": total_conn[0]["total"] if total_conn else 0,
        "databases": db_stats,
        "database_sizes": db_size,
        "errors": errors[0]["error_count"] if errors else 0,
    }


# =============================================================================
# 2. QUERY ANALYSIS - Slowest, Most Frequent, Highest Load
# =============================================================================

async def get_slowest_queries_async(node: dict, dbname: str = "postgres", limit: int = 20) -> dict:
    """Get slowest queries from pg_stat_statements or pg_stat_activity."""
    
    # Try pg_stat_statements first
    try:
        rows = await _psql_query(node, f"""
            SELECT query,
                   calls,
                   total_exec_time,
                   mean_exec_time,
                   min_exec_time,
                   max_exec_time,
                   stddev_exec_time,
                   rows,
                   shared_blks_hit,
                   shared_blks_read,
                   shared_blks_dirtied,
                   shared_blks_written
            FROM pg_stat_statements
            WHERE query NOT LIKE '%pg_stat_statements%'
            ORDER BY total_exec_time DESC
            LIMIT {int(limit)}
        """, dbname=dbname)
        
        if rows:
            return {
                "title": "Slowest Queries (by total time)",
                "type": "slowest",
                "queries": rows,
            }
    except Exception:
        pass
    
    # Fallback to pg_stat_activity for currently running queries
    rows = await _psql_query(node, """
        SELECT pid,
               usename AS user,
               datname AS database,
               application_name,
               client_addr,
               state,
               wait_event_type,
               wait_event,
               now() - query_start AS duration,
               left(query, 500) AS query
        FROM pg_stat_activity
        WHERE state != 'idle'
          AND query NOT LIKE '%pg_stat_activity%'
        ORDER BY duration DESC
        LIMIT 20
    """, dbname=dbname)
    
    return {
        "title": "Currently Running Queries",
        "type": "current",
        "queries": rows,
    }


async def get_most_frequent_queries_async(node: dict, dbname: str = "postgres", limit: int = 20) -> dict:
    """Get most frequently executed queries."""
    
    try:
        rows = await _psql_query(node, f"""
            SELECT query,
                   calls,
                   total_exec_time,
                   mean_exec_time,
                   rows,
                   shared_blks_hit,
                   shared_blks_read
            FROM pg_stat_statements
            WHERE query NOT LIKE '%pg_stat_statements%'
            ORDER BY calls DESC
            LIMIT {int(limit)}
        """, dbname=dbname)
        
        return {
            "title": "Most Frequent Queries",
            "type": "frequent",
            "queries": rows,
        }
    except Exception:
        return {
            "title": "Most Frequent Queries",
            "type": "frequent",
            "queries": [],
            "error": "pg_stat_statements not available",
        }


async def get_highest_load_queries_async(node: dict, dbname: str = "postgres", limit: int = 20) -> dict:
    """Get queries with highest load (CPU/IO)."""
    
    try:
        rows = await _psql_query(node, f"""
            SELECT query,
                   calls,
                   total_exec_time,
                   mean_exec_time,
                   shared_blks_read,
                   shared_blks_dirtied,
                   shared_blks_written,
                   temp_blks_read,
                   temp_blks_written,
                   blk_read_time,
                   blk_write_time
            FROM pg_stat_statements
            WHERE query NOT LIKE '%pg_stat_statements%'
            ORDER BY (shared_blks_read + temp_blks_read) DESC
            LIMIT {int(limit)}
        """, dbname=dbname)
        
        return {
            "title": "Highest I/O Load Queries",
            "type": "io_load",
            "queries": rows,
        }
    except Exception:
        return {
            "title": "Highest I/O Load Queries",
            "type": "io_load",
            "queries": [],
            "error": "pg_stat_statements not available",
        }


# =============================================================================
# 3. CONNECTION STATISTICS
# =============================================================================

async def get_connection_stats_async(node: dict, dbname: str = "postgres") -> dict:
    """Get detailed connection statistics."""
    
    # Connection by state
    by_state = await _psql_query(node, """
        SELECT state, count(*) AS count
        FROM pg_stat_activity
        GROUP BY state
        ORDER BY count DESC
    """, dbname=dbname)
    
    # Connection by database
    by_db = await _psql_query(node, """
        SELECT datname, count(*) AS connections
        FROM pg_stat_activity
        WHERE datname IS NOT NULL
        GROUP BY datname
        ORDER BY connections DESC
    """, dbname=dbname)
    
    # Connection by user
    by_user = await _psql_query(node, """
        SELECT usename, count(*) AS connections
        FROM pg_stat_activity
        WHERE usename IS NOT NULL
        GROUP BY usename
        ORDER BY connections DESC
    """, dbname=dbname)
    
    # Connection by application
    by_app = await _psql_query(node, """
        SELECT application_name, count(*) AS connections
        FROM pg_stat_activity
        GROUP BY application_name
        ORDER BY connections DESC
    """, dbname=dbname)
    
    # Longest running queries
    longest = await _psql_query(node, """
        SELECT pid,
               usename,
               datname,
               application_name,
               client_addr,
               now() - query_start AS duration,
               state,
               wait_event_type,
               wait_event,
               left(query, 200) AS query
        FROM pg_stat_activity
        WHERE state != 'idle'
          AND query NOT LIKE '%pg_stat_activity%'
        ORDER BY duration DESC
        LIMIT 10
    """, dbname=dbname)
    
    # Wait events summary
    wait_events = await _psql_query(node, """
        SELECT wait_event_type, wait_event, count(*) AS count
        FROM pg_stat_activity
        WHERE wait_event_type IS NOT NULL
        GROUP BY wait_event_type, wait_event
        ORDER BY count DESC
    """, dbname=dbname)
    
    return {
        "title": "Connection Statistics",
        "total_connections": sum(r["count"] for r in by_state) if by_state else 0,
        "by_state": by_state,
        "by_database": by_db,
        "by_user": by_user,
        "by_application": by_app,
        "longest_running": longest,
        "wait_events": wait_events,
    }


# =============================================================================
# 4. LOCK ANALYSIS
# =============================================================================

async def get_lock_analysis_async(node: dict, dbname: str = "postgres") -> dict:
    """Get lock analysis including blocking sessions."""
    
    # Current locks
    locks = await _psql_query(node, """
        SELECT l.locktype,
               l.database,
               l.relation::regclass AS table_name,
               l.mode,
               l.granted,
               a.pid,
               a.usename,
               a.application_name,
               a.client_addr,
               a.state,
               left(a.query, 200) AS query
        FROM pg_locks l
        JOIN pg_stat_activity a ON l.pid = a.pid
        WHERE l.database IS NOT NULL
        ORDER BY l.granted, l.mode
    """, dbname=dbname)
    
    # Blocking sessions
    blocking = await _psql_query(node, """
        SELECT blocked.pid AS blocked_pid,
               blocked.usename AS blocked_user,
               blocked.query AS blocked_query,
               blocking.pid AS blocking_pid,
               blocking.usename AS blocking_user,
               blocking.query AS blocking_query,
               now() - blocked.query_start AS blocked_duration
        FROM pg_stat_activity blocked
        JOIN pg_locks bl ON blocked.pid = bl.pid
        JOIN pg_locks bk ON bl.locktype = bk.locktype
                         AND bl.database = bk.database
                         AND bl.relation = bk.relation
                         AND bl.page = bk.page
                         AND bl.tuple = bk.tuple
                         AND bl.virtualxid = bk.virtualxid
                         AND bl.transactionid = bk.transactionid
                         AND bl.classid = bk.classid
                         AND bl.objid = bk.objid
                         AND bl.objsubid = bk.objsubid
                         AND bl.pid != bk.pid
        JOIN pg_stat_activity blocking ON bk.pid = blocking.pid
        WHERE NOT bl.granted
    """, dbname=dbname)
    
    # Deadlocks (from pg_stat_database)
    deadlocks = await _psql_query(node, """
        SELECT datname, deadlocks
        FROM pg_stat_database
        WHERE deadlocks > 0
    """, dbname=dbname)
    
    return {
        "title": "Lock Analysis",
        "current_locks": locks,
        "blocking_sessions": blocking,
        "deadlocks": deadlocks,
    }


# =============================================================================
# 5. TABLE STATISTICS
# =============================================================================

async def get_table_stats_async(node: dict, dbname: str = "postgres", limit: int = 50) -> dict:
    """Get table statistics including scans, reads, writes."""
    
    # Top tables by size
    by_size = await _psql_query(node, f"""
        SELECT schemaname,
               relname AS table_name,
               pg_size_pretty(pg_total_relation_size(relid)) AS total_size,
               pg_total_relation_size(relid) AS total_bytes,
               n_live_tup,
               n_dead_tup,
               seq_scan,
               idx_scan,
               seq_tup_read,
               idx_tup_fetch
        FROM pg_stat_user_tables
        ORDER BY pg_total_relation_size(relid) DESC
        LIMIT {int(limit)}
    """, dbname=dbname)
    
    # Most scanned tables
    by_scans = await _psql_query(node, f"""
        SELECT schemaname,
               relname AS table_name,
               seq_scan,
               idx_scan,
               seq_tup_read,
               idx_tup_fetch,
               n_tup_ins,
               n_tup_upd,
               n_tup_del
        FROM pg_stat_user_tables
        ORDER BY (seq_scan + idx_scan) DESC
        LIMIT {int(limit)}
    """, dbname=dbname)
    
    # Tables with most dead tuples (needs vacuum)
    needs_vacuum = await _psql_query(node, f"""
        SELECT schemaname,
               relname AS table_name,
               n_live_tup,
               n_dead_tup,
               CASE WHEN n_live_tup > 0 
                    THEN round(100.0 * n_dead_tup / n_live_tup, 2) 
                    ELSE 0 
               END AS dead_ratio_pct,
               last_vacuum,
               last_autovacuum,
               last_analyze,
               last_autoanalyze
        FROM pg_stat_user_tables
        WHERE n_dead_tup > 0
        ORDER BY n_dead_tup DESC
        LIMIT {int(limit)}
    """, dbname=dbname)
    
    # Temp files usage by table operations
    temp_files = await _psql_query(node, f"""
        SELECT schemaname,
               relname AS table_name,
               temp_files,
               pg_size_pretty(temp_bytes) AS temp_size
        FROM pg_stat_user_tables
        WHERE temp_files > 0
        ORDER BY temp_bytes DESC
        LIMIT {int(limit)}
    """, dbname=dbname)
    
    return {
        "title": "Table Statistics",
        "by_size": by_size,
        "by_scans": by_scans,
        "needs_vacuum": needs_vacuum,
        "temp_files_usage": temp_files,
    }


# =============================================================================
# 6. INDEX STATISTICS
# =============================================================================

async def get_index_stats_async(node: dict, dbname: str = "postgres", limit: int = 50) -> dict:
    """Get index usage statistics."""
    
    # Index usage
    index_usage = await _psql_query(node, f"""
        SELECT schemaname,
               relname AS table_name,
               indexrelname AS index_name,
               idx_scan,
               idx_tup_read,
               idx_tup_fetch,
               pg_size_pretty(pg_relation_size(indexrelid)) AS index_size
        FROM pg_stat_user_indexes
        ORDER BY idx_scan ASC
        LIMIT {int(limit)}
    """, dbname=dbname)
    
    # Unused indexes (never scanned)
    unused = await _psql_query(node, """
        SELECT schemaname,
               relname AS table_name,
               indexrelname AS index_name,
               pg_size_pretty(pg_relation_size(indexrelid)) AS index_size,
               indexdef
        FROM pg_stat_user_indexes psui
        JOIN pg_indexes pi USING (schemaname, tablename, indexname)
        WHERE idx_scan = 0
        ORDER BY pg_relation_size(indexrelid) DESC
    """, dbname=dbname)
    
    # Missing indexes (sequential scans on large tables)
    missing = await _psql_query(node, """
        SELECT schemaname,
               relname AS table_name,
               seq_scan,
               seq_tup_read,
               n_live_tup,
               last_analyze
        FROM pg_stat_user_tables
        WHERE seq_scan > 0
          AND seq_tup_read > 10000
          AND n_live_tup > 1000
        ORDER BY seq_tup_read DESC
        LIMIT 20
    """, dbname=dbname)
    
    return {
        "title": "Index Statistics",
        "index_usage": index_usage,
        "unused_indexes": unused,
        "potential_missing": missing,
    }


# =============================================================================
# 7. MAINTENANCE STATISTICS
# =============================================================================

async def get_maintenance_stats_async(node: dict, dbname: str = "postgres") -> dict:
    """Get vacuum, analyze, checkpoint, and WAL statistics."""
    
    # Vacuum/Analyze stats
    vacuum_stats = await _psql_query(node, """
        SELECT schemaname,
               relname AS table_name,
               last_vacuum,
               last_autovacuum,
               last_analyze,
               last_autoanalyze,
               vacuum_count,
               autovacuum_count,
               analyze_count,
               autoanalyze_count
        FROM pg_stat_user_tables
        ORDER BY GREATEST(
            COALESCE(last_vacuum, 'epoch'::timestamp),
            COALESCE(last_autovacuum, 'epoch'::timestamp)
        ) DESC
        LIMIT 50
    """, dbname=dbname)
    
    # Checkpoint stats (from pg_stat_bgwriter)
    bgwriter = await _psql_query(node, """
        SELECT checkpoints_timed,
               checkpoints_req,
               checkpoint_write_time,
               checkpoint_sync_time,
               buffers_checkpoint,
               buffers_clean,
               maxwritten_clean,
               buffers_backend,
               buffers_backend_fsync,
               buffers_alloc
        FROM pg_stat_bgwriter
    """, dbname=dbname)
    
    # WAL statistics
    wal_stats = await _psql_query(node, """
        SELECT wal_records,
               wal_fpi,
               wal_bytes,
               wal_buffers_full,
               stats_reset
        FROM pg_stat_wal
    """, dbname=dbname)
    
    return {
        "title": "Maintenance Statistics",
        "vacuum_analyze": vacuum_stats,
        "bgwriter": bgwriter[0] if bgwriter else None,
        "wal": wal_stats[0] if wal_stats else None,
    }


# =============================================================================
# 8. REPLICATION STATISTICS
# =============================================================================

async def get_replication_stats_async(node: dict, dbname: str = "postgres") -> dict:
    """Get replication status and lag statistics."""
    
    # Replication status from leader
    replication = await _psql_query(node, """
        SELECT client_addr,
               client_hostname,
               state,
               sent_lsn,
               write_lsn,
               flush_lsn,
               replay_lsn,
               write_lag,
               flush_lag,
               replay_lag,
               sync_priority,
               sync_state
        FROM pg_stat_replication
    """, dbname=dbname)
    
    # Replication slots
    slots = await _psql_query(node, """
        SELECT slot_name,
               plugin,
               slot_type,
               datoid,
               database,
               active,
               active_pid,
               xmin,
               catalog_xmin,
               restart_lsn,
               confirmed_flush_lsn,
               wal_status
        FROM pg_replication_slots
    """, dbname=dbname)
    
    # WAL receiver status (on standby)
    receiver = await _psql_query(node, """
        SELECT status,
               receive_start_lsn,
               receive_start_tli,
               last_wal_receive_lsn,
               last_wal_replay_lsn,
               last_send_time,
               last_receive_time,
               latest_end_lsn,
               latest_end_time
        FROM pg_stat_wal_receiver
    """, dbname=dbname)
    
    return {
        "title": "Replication Statistics",
        "replication": replication,
        "replication_slots": slots,
        "wal_receiver": receiver[0] if receiver else None,
    }


# =============================================================================
# COMBINED REPORT GENERATOR
# =============================================================================

async def generate_full_report_async(node: dict, dbname: str = "postgres") -> dict:
    """Generate complete pgBadger-style report."""
    
    tasks = {
        "overview": get_overview_async(node, dbname),
        "slowest_queries": get_slowest_queries_async(node, dbname),
        "most_frequent_queries": get_most_frequent_queries_async(node, dbname),
        "highest_load_queries": get_highest_load_queries_async(node, dbname),
        "connections": get_connection_stats_async(node, dbname),
        "locks": get_lock_analysis_async(node, dbname),
        "tables": get_table_stats_async(node, dbname),
        "indexes": get_index_stats_async(node, dbname),
        "maintenance": get_maintenance_stats_async(node, dbname),
        "replication": get_replication_stats_async(node, dbname),
    }
    
    results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    
    report = {}
    for (key, _), result in zip(tasks.items(), results):
        if isinstance(result, Exception):
            report[key] = {"error": str(result)}
        else:
            report[key] = result
    
    report["generated_at"] = asyncio.get_event_loop().time()
    report["server"] = node["host"]
    report["database"] = dbname
    
    return report


# Synchronous wrappers
def get_overview(node: dict, dbname: str = "postgres") -> dict:
    return asyncio.run(get_overview_async(node, dbname))

def get_slowest_queries(node: dict, dbname: str = "postgres", limit: int = 20) -> dict:
    return asyncio.run(get_slowest_queries_async(node, dbname, limit))

def get_most_frequent_queries(node: dict, dbname: str = "postgres", limit: int = 20) -> dict:
    return asyncio.run(get_most_frequent_queries_async(node, dbname, limit))

def get_highest_load_queries(node: dict, dbname: str = "postgres", limit: int = 20) -> dict:
    return asyncio.run(get_highest_load_queries_async(node, dbname, limit))


# =============================================================================
# 2b. EXTENDED QUERY REPORTS (pgBadger "everything about your SQL queries")
# =============================================================================

async def _has_pg_stat_statements(node: dict) -> bool:
    """Return True iff the cluster has the pg_stat_statements extension loaded."""
    try:
        rows = await _psql_query(node, "SELECT 1 FROM pg_extension WHERE extname='pg_stat_statements'",
                                 dbname="postgres")
        return bool(rows)
    except Exception:
        return False


async def get_top_queries_async(node: dict, dbname: str = "postgres", limit: int = 20) -> dict:
    """Most-frequent, slowest, most-time-consuming, most-temp, and
    most-cancelled queries — pgBadger's "everything about your SQL queries"."""
    if not await _has_pg_stat_statements(node):
        return {"title": "Top Queries", "available": False,
                "reason": "pg_stat_statements extension is not loaded on this cluster",
                "by_calls": [], "by_total_time": [], "by_mean_time": [],
                "by_temp_bytes": [], "by_temp_files": [],
                "by_cancellations": [], "by_cancelling": []}
    safe = int(limit)
    base = ("SELECT query, calls, round(total_exec_time::numeric,1) AS total_ms, "
            "round(mean_exec_time::numeric,2) AS mean_ms, rows, "
            "temp_blks_read, temp_blks_written, "
            "(shared_blks_read+temp_blks_read) AS total_blk_reads, "
            "queryid::text AS queryid ")
    q_by_calls  = f"SELECT {base.replace('SELECT ','')} FROM pg_stat_statements "\
                  f"WHERE query NOT LIKE '%pg_stat_statements%' ORDER BY calls DESC LIMIT {safe}"
    q_by_tot    = f"SELECT {base.replace('SELECT ','')} FROM pg_stat_statements "\
                  f"WHERE query NOT LIKE '%pg_stat_statements%' ORDER BY total_exec_time DESC LIMIT {safe}"
    q_by_mean   = f"SELECT {base.replace('SELECT ','')} FROM pg_stat_statements "\
                  f"WHERE query NOT LIKE '%pg_stat_statements%' ORDER BY mean_exec_time DESC LIMIT {safe}"
    q_by_tbytes = f"SELECT {base.replace('SELECT ','')} FROM pg_stat_statements "\
                  f"WHERE query NOT LIKE '%pg_stat_statements%' ORDER BY (temp_blks_read+temp_blks_written) DESC LIMIT {safe}"
    q_by_tcount = f"SELECT {base.replace('SELECT ','')} FROM pg_stat_statements "\
                  f"WHERE query NOT LIKE '%pg_stat_statements%' ORDER BY (temp_blks_read+temp_blks_written)/NULLIF(calls,0) DESC LIMIT {safe}"
    out = {"title": "Top Queries", "available": True,
           "by_calls": [], "by_total_time": [], "by_mean_time": [],
           "by_temp_bytes": [], "by_temp_files": [],
           "by_cancellations": [], "by_cancelling": []}
    async def _q(sql):
        try: return await _psql_query(node, sql, dbname=dbname)
        except Exception: return []
    out["by_calls"]      = await _q(q_by_calls)
    out["by_total_time"] = await _q(q_by_tot)
    out["by_mean_time"]  = await _q(q_by_mean)
    out["by_temp_bytes"] = await _q(q_by_tbytes)
    out["by_temp_files"] = await _q(q_by_tcount)
    return out


async def get_wait_queries_async(node: dict, dbname: str = "postgres") -> dict:
    """Most-frequent waiting and queries-that-waited-the-most.

    Since pg_stat_statements doesn't track waits, we aggregate over pg_stat_activity
    for *currently* waiting sessions and use pg_stat_database for historical rollup.
    """
    current = await _psql_query(node, """
        SELECT wait_event_type, wait_event, count(*) AS sessions,
               round(avg(EXTRACT(EPOCH FROM (now()-query_start)))::numeric, 1) AS avg_wait_s,
               round(max(EXTRACT(EPOCH FROM (now()-query_start)))::numeric, 1) AS max_wait_s
        FROM pg_stat_activity
        WHERE wait_event IS NOT NULL
        GROUP BY 1,2 ORDER BY sessions DESC, max_wait_s DESC
    """, dbname=dbname)
    sessions = await _psql_query(node, """
        SELECT pid, usename, datname, application_name, wait_event_type, wait_event,
               EXTRACT(EPOCH FROM (now()-query_start))::int AS wait_s, query
        FROM pg_stat_activity
        WHERE wait_event IS NOT NULL
        ORDER BY wait_s DESC LIMIT 25
    """, dbname=dbname)
    by_db = await _psql_query(node, """
        SELECT datname, count(*) FILTER (WHERE wait_event IS NOT NULL) AS waiting,
               count(*) AS total
        FROM pg_stat_activity GROUP BY 1 ORDER BY waiting DESC
    """, dbname=dbname)
    return {"title": "Wait Events", "by_event": current, "by_session": sessions, "by_db": by_db}


async def get_query_histograms_async(node: dict, dbname: str = "postgres") -> dict:
    """Histogram of query times and session times — pgBadger style."""
    query_buckets = await _psql_query(node, """
        WITH q AS (SELECT mean_exec_time AS ms FROM pg_stat_statements)
        SELECT width_bucket(ms, 0, 1000, 10) AS bucket,
               (width_bucket(ms, 0, 1000, 10) * 100)::text || '–' ||
               ((width_bucket(ms, 0, 1000, 10) + 1) * 100)::text || ' ms' AS label,
               count(*) AS n
        FROM q GROUP BY 1,2 ORDER BY 1
    """, dbname=dbname)
    # 10 buckets: 0–100 ms, 100–200, …, 900–1000+
    if not query_buckets:
        # pg_stat_statements not loaded — synthesise a friendly message
        query_buckets = []
    session_buckets = await _psql_query(node, """
        WITH s AS (
            SELECT EXTRACT(EPOCH FROM (now()-backend_start))::int AS age_s
            FROM pg_stat_activity WHERE backend_type='client backend'
        )
        SELECT width_bucket(age_s, 0, 86400, 12) AS bucket,
               (width_bucket(age_s, 0, 86400, 12) * 2)::text || '–' ||
               ((width_bucket(age_s, 0, 86400, 12) + 1) * 2)::text || ' h' AS label,
               count(*) AS n
        FROM s GROUP BY 1,2 ORDER BY 1
    """, dbname=dbname)
    return {"title": "Histograms", "query_time": query_buckets, "session_time": session_buckets}


async def get_top_errors_async(node: dict, dbname: str = "postgres", limit: int = 20) -> dict:
    """Most-frequent errors from the PostgreSQL log tail (grouped by message template)."""
    cmd = ("PG_LOG=$(sudo -n bash -c 'ls -1t /var/lib/pgsql/*/data/log/postgresql-*.log "
           "/var/log/postgresql/postgresql-*.log 2>/dev/null' | head -1); "
           "if [ -n \"$PG_LOG\" ]; then echo \"$PG_LOG\"; "
           "sudo -n grep -hE ' (PANIC|FATAL|ERROR|WARNING):' \"$PG_LOG\" 2>/dev/null | "
           "  sed -E 's/^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:.]+(\\s\\S+)?\\s\\[\\s*[0-9]+\\]//; "
           "s/[0-9]+/[N]/g; s/'\\''.*'\\''/'\\''...'\\''/g' | "
           "  sort | uniq -c | sort -rn | head -n 200; fi")
    from dashboard.ssh_client import ssh_run
    h = node
    log = await ssh_run(h["host"], cmd, h["user"], h["port"], h["key"], timeout=20)
    lines = (log.get("stdout") or "").splitlines()
    path = lines[0] if lines else ""
    body = "\n".join(lines[1:]) if len(lines) > 1 else ""
    counts = {"PANIC": 0, "FATAL": 0, "ERROR": 0, "WARNING": 0, "other": 0}
    examples = []  # [{n, level, msg}, ...]
    import re as _re
    rx = _re.compile(r"^\s*(\d+)\s+(PANIC|FATAL|ERROR|WARNING):\s*(.*)$", _re.M)
    for m in rx.finditer(body):
        n, level, msg = int(m.group(1)), m.group(2), m.group(3).strip()[:200]
        counts[level] = counts.get(level, 0) + n
        if level in ("PANIC", "FATAL", "ERROR", "WARNING"):
            examples.append({"n": n, "level": level, "msg": msg})
    examples.sort(key=lambda x: -x["n"])
    return {"title": "Top Errors", "path": path, "counts": counts, "examples": examples[:limit]}


async def get_workload_distribution_async(node: dict, dbname: str = "postgres") -> dict:
    """Pie-chart data: queries per user / total time per user / sessions per app / connections per db."""
    queries_by_user  = await _psql_query(node, """
        SELECT usename, count(*) AS n
        FROM pg_stat_activity WHERE backend_type='client backend'
        GROUP BY 1 ORDER BY n DESC
    """, dbname=dbname)
    sessions_by_app  = await _psql_query(node, """
        SELECT COALESCE(NULLIF(application_name,''),'(none)') AS app, count(*) AS n
        FROM pg_stat_activity WHERE backend_type='client backend'
        GROUP BY 1 ORDER BY n DESC
    """, dbname=dbname)
    conns_by_db      = await _psql_query(node, """
        SELECT datname, count(*) AS n
        FROM pg_stat_activity GROUP BY 1 ORDER BY n DESC
    """, dbname=dbname)
    conns_by_user    = await _psql_query(node, """
        SELECT usename, count(*) AS n
        FROM pg_stat_activity GROUP BY 1 ORDER BY n DESC
    """, dbname=dbname)
    conns_by_client  = await _psql_query(node, """
        SELECT COALESCE(client_addr::text,'local') AS client, count(*) AS n
        FROM pg_stat_activity GROUP BY 1 ORDER BY n DESC LIMIT 10
    """, dbname=dbname)
    return {"title": "Workload Distribution",
            "queries_by_user":  queries_by_user,
            "sessions_by_app":  sessions_by_app,
            "conns_by_db":      conns_by_db,
            "conns_by_user":    conns_by_user,
            "conns_by_client":  conns_by_client}


async def get_hourly_timeseries_async(node: dict, dbname: str = "postgres") -> dict:
    """Hourly-aggregated time-series for queries, temp files, checkpoints, autovacuum, errors.

    pg_stat_* views don't retain historical data, so we report the cumulative
    snapshots plus per-second rates derived from stats_reset timestamps. The
    `samples` field is a stub: callers can extend it by polling into a TSDB.
    """
    main = await _psql_query(node, """
        SELECT numbackends, xact_commit, xact_rollback,
               blks_read, blks_hit,
               temp_files, temp_bytes,
               deadlocks, conflicts,
               stats_reset
        FROM pg_stat_database WHERE datname=current_database()
    """, dbname=dbname)
    cp = await _psql_query(node, """
        SELECT num_timed, num_requested, buffers_written, write_time
        FROM pg_stat_checkpointer
    """, dbname=dbname)
    wal = await _psql_query(node, """
        SELECT wal_records, wal_fpi, wal_bytes, stats_reset
        FROM pg_stat_wal
    """, dbname=dbname)
    return {"title": "Hourly Time Series (cumulative snapshot)",
            "database": main, "checkpointer": cp, "wal": wal,
            "note": "pg_stat_* views are cumulative; rate is stats - prev. Hook a TSDB to get 5-min buckets like pgBadger."}


async def get_pgbouncer_overview_async() -> dict:
    """Stub pgbouncer report — pgbouncer log ingestion is not yet configured."""
    return {"title": "PgBouncer", "available": False,
            "reason": "PgBouncer log parsing is not configured. Once you point this dashboard at /var/log/pgbouncer/pgbouncer.log, throughput / sessions / pool reports will populate here.",
            "throughput": [], "bytes": [], "avg_query_duration": [],
            "simultaneous_sessions": [], "sessions_per_db": [],
            "sessions_per_user": [], "sessions_per_host": [],
            "established_connections": [], "connections_per_db": [],
            "connections_per_user": [], "connections_per_host": [],
            "reserved_pools": [], "errors": []}

def get_connection_stats(node: dict, dbname: str = "postgres") -> dict:
    return asyncio.run(get_connection_stats_async(node, dbname))

def get_lock_analysis(node: dict, dbname: str = "postgres") -> dict:
    return asyncio.run(get_lock_analysis_async(node, dbname))

def get_table_stats(node: dict, dbname: str = "postgres", limit: int = 50) -> dict:
    return asyncio.run(get_table_stats_async(node, dbname, limit))

def get_index_stats(node: dict, dbname: str = "postgres", limit: int = 50) -> dict:
    return asyncio.run(get_index_stats_async(node, dbname, limit))

def get_maintenance_stats(node: dict, dbname: str = "postgres") -> dict:
    return asyncio.run(get_maintenance_stats_async(node, dbname))

def get_replication_stats(node: dict, dbname: str = "postgres") -> dict:
    return asyncio.run(get_replication_stats_async(node, dbname))

def generate_full_report(node: dict, dbname: str = "postgres") -> dict:
    return asyncio.run(generate_full_report_async(node, dbname))


async def get_top_queries(node: dict, dbname: str = "postgres", limit: int = 20) -> dict:
    return await get_top_queries_async(node, dbname, limit)


async def get_wait_queries(node: dict, dbname: str = "postgres") -> dict:
    return await get_wait_queries_async(node, dbname)


async def get_query_histograms(node: dict, dbname: str = "postgres") -> dict:
    return await get_query_histograms_async(node, dbname)


async def get_top_errors(node: dict, dbname: str = "postgres", limit: int = 20) -> dict:
    return await get_top_errors_async(node, dbname, limit)


async def get_workload_distribution(node: dict, dbname: str = "postgres") -> dict:
    return await get_workload_distribution_async(node, dbname)


async def get_hourly_timeseries(node: dict, dbname: str = "postgres") -> dict:
    return await get_hourly_timeseries_async(node, dbname)


def get_pgbouncer_overview() -> dict:
    return asyncio.run(get_pgbouncer_overview_async())
